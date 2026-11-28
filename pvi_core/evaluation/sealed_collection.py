"""Per-request plan scope reuses annotation events without relaxing DEVELOPMENT access."""

import json

from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.annotation_service import Annotations, require
from pvi_core.evaluation.workbench import EvaluationWorkbench
from pvi_core.kernel.types import PVIError, now, uid


class PlanAnnotations(Annotations):
    def __init__(self, sealed, plan_id):
        owner = sealed.a
        super().__init__(owner.store, owner.repo, owner.assets, owner.jobs, owner.enabled)
        self.sealed, self.plan_id, self.plans_repo = sealed, plan_id, sealed.repo

    def context(self, tx):
        return self.sealed.authorized(tx, self.plan_id)

    def base(self, tx, pid):
        self.available()
        p = self.context(tx)
        require(p["project_id"] == pid, "NOT_FOUND", "记录不存在", 404)
        return p

    def editable(self, tx, pid, states=None):
        p = self.base(tx, pid)
        require(p["state"] in {"SEALED_READY", "COMPLETED"})
        return p

    def stopped(self, tx):
        return bool(self.plans_repo.rows(tx, "collection_state", plan_id=self.plan_id))

    def confirmations(self, tx):
        return {
            r["query_version"]: r for r in self.plans_repo.rows(tx, "query_reviews", plan_id=self.plan_id)
        }

    def queries(self, tx, pid):
        rows = super().queries(tx, pid)
        reviews = self.confirmations(tx)
        for q in rows:
            r = reviews.get(q["query_version"], {})
            q.update(confirmation_revision=r.get("revision", 0), human_confirmed=bool(r.get("confirmed")))
            q["review_status"] = "ACCEPTED" if q["human_confirmed"] else "PENDING"
        return rows

    def rows(self, tx, pid):
        self.base(tx, pid)
        rows = super().rows(tx, pid)
        confirmed = self.confirmations(tx)
        for r in rows:
            r["review_status"] = (
                "ACCEPTED" if confirmed.get(r["query_version"], {}).get("confirmed") else "PENDING"
            )
        return rows

    def project(self, tx, pid):
        result = super().project(tx, pid)
        # Human confirmation is not a revision of the locked query definition.
        result["query_set_hash"] = self.base(tx, pid)["query_set_hash"]
        rows = self.rows(tx, pid)
        total = len(self.pool(tx, pid)) * len(self.queries(tx, pid))
        missing = max(0, total - len(rows))
        result["progress"] = {
            "total": total,
            "graded": sum(r["state"] == "GRADED" for r in rows),
            "skipped": sum(r["state"] == "SKIPPED" for r in rows),
            "unjudged": sum(r["state"] == "UNJUDGED" for r in rows) + missing,
            "blocked": sum(r["availability"] != "AVAILABLE" or r["review_status"] != "ACCEPTED" for r in rows)
            + missing,
        }
        result.update(
            plan_id=self.plan_id, stopped=self.stopped(tx), execution_available=False, release_gate="NOT_RUN"
        )
        result["available_actions"]["annotate"] = {
            "allowed": not result["stopped"],
            "reason_code": "PLAN_REQUIRES_NEW_MATERIAL" if result["stopped"] else None,
        }
        return result

    def recompute(self, tx, pid):
        p = self.project(tx, pid)
        progress = p["progress"]
        state = (
            "COMPLETED"
            if progress["total"] and progress["graded"] == progress["total"] and not progress["blocked"]
            else "SEALED_READY"
        )
        if state != p["state"]:
            self.repo.update(tx, "projects", {"project_id": pid}, {"state": state})
            self.bump(tx, pid, True)

    def stop(self, tx, pid):
        if not self.stopped(tx):
            self.plans_repo.insert(
                tx, "collection_state", {"plan_id": self.plan_id, "stopped": 1, "created_at": now()}
            )
            self.store.audit(tx, "retrieval.collection.stop", pid, {"plan_id": self.plan_id})

    def confirm_query(self, tx, pid, qid, data):
        self.editable(tx, pid)
        require(not self.stopped(tx), "PLAN_REQUIRES_NEW_MATERIAL", "计划语义已失效，必须另备新材料")
        self.one(tx, "queries", project_id=pid, query_version=qid)
        old = self.confirmations(tx).get(qid)
        revision = old["revision"] if old else 0
        require(revision == data["expected_confirmation_revision"], "ANNOTATION_REVISION_CONFLICT")
        values = {
            "confirmed": int(data["decision"] == "CONFIRM"),
            "revision": revision + 1,
            "updated_at": now(),
        }
        if old:
            self.plans_repo.update(tx, "query_reviews", {"query_version": qid}, values)
        else:
            self.plans_repo.insert(
                tx, "query_reviews", {**values, "query_version": qid, "plan_id": self.plan_id}
            )
        if data["decision"] == "REQUIRES_NEW_VERSION":
            self.stop(tx, pid)
        self.bump(tx, pid)
        self.recompute(tx, pid)
        self.store.audit(tx, "retrieval.query.confirm", qid, {"plan_id": self.plan_id, **data})
        return next(q for q in self.queries(tx, pid) if q["query_version"] == qid)

    def judge(self, tx, pid, iid, data, kind=None, target=None):
        self.base(tx, pid)
        require(not self.stopped(tx), "PLAN_REQUIRES_NEW_MATERIAL", "计划语义已失效，不能继续评分")
        return super().judge(tx, pid, iid, data, kind, target)

    def items(self, tx, pid, query_version=None, state=None, cursor=None, limit=50):
        self.base(tx, pid)
        if query_version:
            self.one(tx, "queries", project_id=pid, query_version=query_version)
        return super().items(tx, pid, query_version, state, cursor, limit)

    def issue_action(self, tx, pid, iid, data, comment=False):
        result = super().issue_action(tx, pid, iid, data, comment)
        if (
            not comment
            and data["action"] != "REOPEN"
            and data.get("query_resolution") == "REQUIRES_NEW_VERSION"
        ):
            self.stop(tx, pid)
        return result

    def blockers(self, tx, pid):
        return [
            r["issue_id"]
            for r in self.issues(tx, pid)
            if (
                r["type"] in {"QUERY_AMBIGUOUS", "TRANSLATION_MISMATCH", "QUERY_NOT_USEFUL"}
                and (r["state"] == "OPEN" or r["query_resolution"] != "CONFIRM_ORIGINAL")
            )
            or (r["type"] == "IMAGE_PROBLEM" and r["state"] == "OPEN")
        ]

    def freeze_ready(self, tx, pid, revision):
        p = self.base(tx, pid)
        require(p["annotation_revision"] == revision, "ANNOTATION_REVISION_CONFLICT")
        require(not self.stopped(tx), "PLAN_REQUIRES_NEW_MATERIAL")
        require(not self.blockers(tx, pid), "ANNOTATION_ISSUES_OPEN")
        rows = self.rows(tx, pid)
        require(
            rows
            and len(rows) == len(self.pool(tx, pid)) * len(self.queries(tx, pid))
            and all(
                r["state"] == "GRADED"
                and r["review_status"] == "ACCEPTED"
                and r["availability"] == "AVAILABLE"
                for r in rows
            ),
            "ANNOTATION_INCOMPLETE",
        )
        return p, rows

    def freeze_preflight(self, data):
        with self.store.read() as tx:
            pid = self.context(tx)["project_id"]
            p, _ = self.freeze_ready(tx, pid, data["expected_annotation_revision"])
            pool, catalog = self.pool(tx, pid), self.store.revision(tx)
        for a in pool:
            proof = self.assets.verify_annotation_preview(a["asset_id"], "ORIGINAL")
            require(proof["sha256"] == a["asset_sha256"], "ASSET_NOT_AVAILABLE")
        return {"project_id": pid, "pool_hash": p["pool_hash"], "catalog_revision": catalog}

    def freeze(self, tx, pid, data):
        p, rows = self.freeze_ready(tx, pid, data["expected_annotation_revision"])
        require(
            data.get("_verified_pool")
            == {"project_id": pid, "pool_hash": p["pool_hash"], "catalog_revision": self.store.revision(tx)},
            "SNAPSHOT_CHANGED",
        )
        plan, plan_manifest = self.sealed.p.data(tx, self.plan_id)
        batch, manifest = self.sealed.p.batch_data(tx, plan["batch_id"])
        qrels, events = {}, {}
        for row in rows:
            qrels.setdefault(row["query_version"], {})[row["asset_id"]] = row["grade"]
            events.setdefault(row["query_version"], {})[row["asset_id"]] = row["current_effective_event_id"]
        sid, stamp, cutoff = uid(), now(), self.store.event_cutoff(tx)
        frozen = {
            "format_version": 1,
            "snapshot_id": sid,
            "purpose": "TEST",
            "project_id": pid,
            "plan_id": self.plan_id,
            "plan_checksum": plan["checksum"],
            "batch_checksum": batch["checksum"],
            "plan_manifest": plan_manifest,
            "batch_manifest": manifest,
            "source_revision": p["annotation_revision"],
            "pool_hash": p["pool_hash"],
            "query_set_hash": p["query_set_hash"],
            "queries": self.queries(tx, pid),
            "assets": self.pool(tx, pid),
            "qrels": qrels,
            "label_events": events,
            "label_cutoff_event_seq": cutoff,
            "build_id": "0.1.0-annotation-c03-collection",
            "created_at": stamp,
        }
        self.repo.insert(
            tx,
            "snapshots",
            {
                "snapshot_id": sid,
                "project_id": pid,
                "purpose": "TEST",
                "source_revision": p["annotation_revision"],
                "cluster_revision": manifest["provenance"]["cluster_revision"],
                "label_cutoff_event_seq": cutoff,
                "data_json": json.dumps(frozen),
                "checksum": digest(frozen),
                "created_at": stamp,
            },
        )
        self.store.audit(
            tx, "retrieval.snapshot.create", sid, {"plan_id": self.plan_id, "checksum": digest(frozen)}
        )
        return self.snapshot(tx, pid, sid)

    def snapshot(self, tx, pid, sid):
        p = self.base(tx, pid)
        row = self.one(tx, "snapshots", project_id=pid, snapshot_id=sid, purpose="TEST")
        data = EvaluationWorkbench.checked_json(row["data_json"], row["checksum"], "SNAPSHOT_INVALID")
        plan, plan_manifest = self.sealed.p.data(tx, self.plan_id)
        require(
            data.get("plan_id") == self.plan_id
            and data.get("plan_checksum") == plan["checksum"]
            and data.get("purpose") == "TEST"
            and data.get("snapshot_id") == sid,
            "SNAPSHOT_INVALID",
        )
        require(
            data.get("format_version") == 1
            and data.get("project_id") == pid
            and data.get("source_revision") == row["source_revision"]
            and data.get("label_cutoff_event_seq") == row["label_cutoff_event_seq"]
            and data.get("created_at") == row["created_at"]
            and data.get("batch_checksum") == plan_manifest["batch_checksum"]
            and digest(data.get("plan_manifest")) == plan["checksum"]
            and digest(data.get("batch_manifest")) == plan_manifest["batch_checksum"]
            and row["cluster_revision"] == data["batch_manifest"]["provenance"]["cluster_revision"]
            and data.get("pool_hash") == p["pool_hash"]
            and data.get("query_set_hash") == p["query_set_hash"],
            "SNAPSHOT_INVALID",
            "快照元数据与不可变清单不一致",
        )
        valid = p["annotation_revision"] == row["source_revision"] and not self.stopped(tx)
        rows = self.rows(tx, pid)
        valid = valid and len(rows) == len(self.pool(tx, pid)) * len(self.queries(tx, pid))
        valid = valid and all(r["availability"] == "AVAILABLE" for r in rows)
        return {k: v for k, v in row.items() if k != "data_json"} | {
            "validity": "CURRENT" if valid else "STALE",
            "plan_id": self.plan_id,
            "release_gate": "NOT_RUN",
            "execution_available": self.sealed.p.execution_enabled and valid,
        }

    def snapshots(self, tx, pid):
        self.base(tx, pid)
        values = []
        for row in self.repo.rows(tx, "snapshots", project_id=pid, purpose="TEST"):
            try:
                values.append(self.snapshot(tx, pid, row["snapshot_id"]))
            except PVIError as exc:
                values.append(
                    {"snapshot_id": row["snapshot_id"], "validity": "INVALID", "error": {"code": exc.code}}
                )
        return values
