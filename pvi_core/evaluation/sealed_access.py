"""Controlled registration and plan-scoped read-only TEST workspace (C02)."""

import json

from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.annotation_service import require
from pvi_core.kernel.types import PVIError, now, uid


class SealedAccess:
    def __init__(self, plans, workbench, governance, sources=None):
        self.p, self.w, self.g = plans, workbench, governance
        self.a, self.repo, self.sources = plans.annotations, plans.repo, sources or {}

    def source(self, sid, version):
        self.p.available()
        source = self.sources.get(sid)
        require(isinstance(source, dict), "SOURCE_CHANGED", "登记来源已变化")
        require(
            all(
                isinstance(source.get(k), str) and source[k] for k in ("version", "name", "source_project_id")
            )
            and isinstance(source.get("queries"), list)
            and 0 < len(source["queries"]) <= 200
            and all(
                isinstance(q, dict)
                and all(
                    isinstance(q.get(k), str) and q[k] for k in ("text", "intent_id", "language", "category")
                )
                for q in source["queries"]
            ),
            "SOURCE_NOT_REVIEWED",
            "来源条目格式无效，需要管理员修复",
        )
        require(source["version"] == version, "SOURCE_CHANGED", "登记来源已变化")
        payload = {k: v for k, v in source.items() if k != "version"}
        require(
            digest(payload) == version and source.get("history_reviewed") is True,
            "SOURCE_NOT_REVIEWED",
            "需要先完成来源与历史用途核验",
        )
        return source

    def source_views(self, tx):
        self.p.available()
        result = []
        for sid, source in self.sources.items():
            summary = {
                "source_id": sid,
                "source_version": "",
                "name": sid,
                "query_count": 0,
                "available": False,
                "reason_code": "SOURCE_NOT_REVIEWED",
            }
            try:
                self.source(sid, source.get("version") if isinstance(source, dict) else None)
                summary.update(
                    source_version=source["version"], name=source["name"], query_count=len(source["queries"])
                )
                grouping = self.w.grouping(tx, source["source_project_id"])
                require(grouping["confirmed"] and not grouping["stats"]["unavailable"], "CLUSTER_INCOMPLETE")
                self.g.check_development_history(tx, source["queries"])
                summary.update(available=True, reason_code=None)
            except PVIError as exc:
                summary["reason_code"] = exc.code
            result.append(summary)
        return result

    def register_preflight(self, data):
        source = self.source(data["source_id"], data["source_version"])
        return self.w.verify_pool(source["source_project_id"])

    def register(self, tx, data):
        source = self.source(data["source_id"], data["source_version"])
        pid = source["source_project_id"]
        p = self.w.project(tx, pid, True)
        grouping = self.w.grouping(tx, pid)
        require(grouping["confirmed"] and not grouping["stats"]["unavailable"], "CLUSTER_INCOMPLETE")
        require(
            data.get("_verified_pool")
            == {
                "project_id": pid,
                "pool_hash": p["pool_hash"],
                "catalog_revision": self.a.store.revision(tx),
            },
            "SNAPSHOT_CHANGED",
        )
        self.g.check_development_history(tx, source["queries"])
        provenance = {
            "source_id": data["source_id"],
            "source_version": data["source_version"],
            "source_project_id": pid,
            "cluster_version": grouping["cluster_version"],
            "cluster_revision": grouping["cluster_revision"],
            "pool_hash": p["pool_hash"],
            "groups": grouping["items"],
            "history_reviewed": True,
        }
        assets = [{"asset_id": a["asset_id"], "sha256": a["asset_sha256"]} for a in self.a.pool(tx, pid)]
        return self.p.register_batch(tx, assets, source["queries"], provenance)

    def controlled(self, tx, plan_id):
        row, _ = self.p.data(tx, plan_id)
        batch, manifest = self.p.batch_data(tx, row["batch_id"])
        require(
            batch.get("provenance_json") is not None,
            "TEST_ANNOTATION_NOT_IMPLEMENTED",
            "旧批次缺少受控来源与分组核验",
            503,
        )
        provenance = manifest.get("provenance")
        require(
            provenance is not None and json.loads(batch["provenance_json"]) == provenance,
            "TEST_BATCH_INVALID",
        )
        return row, manifest, provenance

    def open_preflight(self, plan_id, data):
        with self.a.store.read() as tx:
            row, _, provenance = self.controlled(tx, plan_id)
            require(row["state"] in {"LOCKED", "RUNNING", "COMPLETED", "FAILED"}, "PLAN_NOT_LOCKED")
            require(row["revision"] == data["expected_revision"], "PLAN_REVISION_CONFLICT")
        return self.w.verify_pool(provenance["source_project_id"])

    def open(self, tx, plan_id, data):
        row, manifest, provenance = self.controlled(tx, plan_id)
        require(row["state"] in {"LOCKED", "RUNNING", "COMPLETED", "FAILED"}, "PLAN_NOT_LOCKED")
        require(row["revision"] == data["expected_revision"], "PLAN_REVISION_CONFLICT")
        require(data["confirm_reservation"] is True, "RESERVATION_CONFIRMATION_REQUIRED")
        previous = self.repo.rows(tx, "project_links", plan_id=plan_id)
        if previous:
            self.authorized(tx, plan_id)
            return {"plan_id": plan_id, "project_id": previous[0]["project_id"], "purpose": "TEST"}
        require(row["state"] == "LOCKED", "PLAN_NOT_LOCKED")
        self.g.check_development_history(tx, manifest["queries"])
        source_pid = provenance["source_project_id"]
        grouping = self.w.grouping(tx, source_pid)
        require(
            grouping["confirmed"] and grouping["cluster_revision"] == provenance["cluster_revision"],
            "TEST_SOURCE_CHANGED",
            "来源分组已改变，请建立新测试批",
        )
        require(
            data.get("_verified_pool")
            == {
                "project_id": source_pid,
                "pool_hash": provenance["pool_hash"],
                "catalog_revision": self.a.store.revision(tx),
            },
            "SNAPSHOT_CHANGED",
        )
        self.p.reserve(tx, plan_id)
        pid, stamp = uid(), now()
        self.a.repo.insert(
            tx,
            "projects",
            {
                "project_id": pid,
                "name": "封存测试工作区",
                "purpose": "TEST",
                "state": "SEALED_READY",
                "source_json": json.dumps({"plan_id": plan_id}),
                "source_catalog_revision": self.a.store.revision(tx),
                "pool_hash": digest(manifest["assets"]),
                "query_set_hash": digest(manifest["queries"]),
                "protocol_version": "full-pool-0-1-2-v1",
                "created_at": stamp,
                "updated_at": stamp,
            },
        )
        for n, asset in enumerate(manifest["assets"]):
            self.a.repo.insert(
                tx,
                "project_assets",
                {
                    "project_id": pid,
                    "asset_id": asset["asset_id"],
                    "asset_sha256": asset["sha256"],
                    "ordinal": n,
                },
            )
        for n, query in enumerate(manifest["queries"]):
            qid = uid()
            self.a.repo.insert(
                tx,
                "queries",
                {
                    **query,
                    "query_version": qid,
                    "logical_query_id": uid(),
                    "project_id": pid,
                    "ordinal": n,
                    "review_status": "ACCEPTED",
                },
            )
            for i, asset in enumerate(manifest["assets"]):
                self.a.repo.insert(
                    tx,
                    "items",
                    {
                        "item_id": uid(),
                        "project_id": pid,
                        "query_version": qid,
                        "asset_id": asset["asset_id"],
                        "ordinal": i,
                    },
                )
        self.repo.insert(tx, "project_links", {"plan_id": plan_id, "project_id": pid, "created_at": stamp})
        self.a.store.audit(tx, "retrieval.project.open", pid, {"plan_id": plan_id})
        return {"plan_id": plan_id, "project_id": pid, "purpose": "TEST"}

    def authorized(self, tx, plan_id):
        row, manifest, provenance = self.controlled(tx, plan_id)
        links = self.repo.rows(tx, "project_links", plan_id=plan_id)
        uses = self.repo.rows(tx, "batch_uses", plan_id=plan_id, batch_id=row["batch_id"])
        require(
            row["state"] in {"LOCKED", "RUNNING", "COMPLETED", "FAILED"} and links and uses,
            "NOT_FOUND",
            "封存工作区尚未授权",
            404,
        )
        for key in manifest["material_keys"]:
            require(self.repo.rows(tx, "material_uses", material_key=key, plan_id=plan_id), "PLAN_INVALID")
        self.g.check_development_history(tx, manifest["queries"])
        grouping = self.w.grouping(tx, provenance["source_project_id"])
        require(
            grouping["confirmed"] and grouping["cluster_revision"] == provenance["cluster_revision"],
            "TEST_SOURCE_CHANGED",
        )
        p = self.a.one(tx, "projects", project_id=links[0]["project_id"])
        require(p["purpose"] == "TEST", "PLAN_INVALID")
        queries = sorted(
            self.a.repo.rows(tx, "queries", project_id=p["project_id"]), key=lambda q: q["ordinal"]
        )
        pool = sorted(self.a.pool(tx, p["project_id"]), key=lambda a: a["ordinal"])
        require(
            p["query_set_hash"] == digest(manifest["queries"])
            and [{k: q[k] for k in ("text", "intent_id", "language", "category")} for q in queries]
            == manifest["queries"]
            and [{"asset_id": a["asset_id"], "sha256": a["asset_sha256"]} for a in pool]
            == manifest["assets"],
            "PLAN_INVALID",
            "封存项目与计划清单不一致",
        )
        return p

    def view(self, tx, plan_id):
        p = self.authorized(tx, plan_id)
        return {
            "project_id": p["project_id"],
            "plan_id": plan_id,
            "purpose": "TEST",
            "state": p["state"],
            "queries": self.a.repo.rows(tx, "queries", project_id=p["project_id"]),
            "asset_count": len(self.a.pool(tx, p["project_id"])),
            "grading_available": False,
            "execution_available": False,
            "release_gate": "NOT_RUN",
        }

    def items(self, tx, plan_id, query_id, cursor=None, limit=12):
        p = self.authorized(tx, plan_id)
        self.a.one(tx, "queries", project_id=p["project_id"], query_version=query_id)
        rows = self.a.repo.rows(tx, "items", project_id=p["project_id"], query_version=query_id)
        rows.sort(key=lambda r: r["ordinal"])
        metadata = self.a.assets.annotation_availability(tx, [r["asset_id"] for r in rows])
        for r in rows:
            info = metadata.get(r["asset_id"], {})
            r["available"] = bool(info.get("readable") and not info.get("hidden", True))
        return self.a.page(rows, cursor, limit, [plan_id, query_id, self.a.store.revision(tx)])
