"""Evaluation-owned grouping, immutable evidence and development reports."""

import json
from uuid import NAMESPACE_URL, uuid5

from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.annotation_service import require
from pvi_core.evaluation.retrieval import evaluate
from pvi_core.kernel.types import PVIError, now, uid


class EvaluationWorkbench:
    @staticmethod
    def candidate_data(raw):
        try:
            rows = json.loads(raw)
            if not isinstance(rows, list) or not 1 <= len(rows) <= 4:
                raise ValueError("candidate count")
            if any(
                not isinstance(row, dict)
                or any(
                    not isinstance(row.get(k), str) or not row[k]
                    for k in ("candidate_id", "encoder_fingerprint", "manifest_checksum", "search_version")
                )
                for row in rows
            ):
                raise ValueError("candidate schema")
            if len({row["candidate_id"] for row in rows}) != len(rows):
                raise ValueError("duplicate candidate")
            return rows
        except (ValueError, TypeError) as exc:
            raise PVIError("RANKINGS_INVALID", "候选清单格式无效", 409) from exc

    @staticmethod
    def checked_json(raw, checksum, code):
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or digest(data) != checksum:
                raise ValueError("checksum/schema")
            return data
        except (ValueError, TypeError) as exc:
            raise PVIError(code, "评测工件格式或校验和无效", 409) from exc

    def __init__(self, annotations, store, assets, jobs, compute=True):
        self.a, self.repo, self.store, self.assets, self.jobs = (
            annotations,
            annotations.repo,
            store,
            assets,
            jobs,
        )
        self.compute = compute

    def project(self, tx, pid, write=False):
        p = self.a.editable(tx, pid) if write else self.a.base(tx, pid)
        require(p["purpose"] == "DEVELOPMENT", "NOT_FOUND", "项目不存在", 404)
        return p

    def compute_ready(self):
        self.a.available()
        require(self.compute, "CAPABILITY_DISABLED", "开发评测计算已停用", 503)

    def initialize(self, tx, pid, candidates=True):
        self.a.base(tx, pid)
        state = self.repo.rows(tx, "cluster_state", project_id=pid)
        pool = self.a.pool(tx, pid)
        if not state:
            version = str(uuid5(NAMESPACE_URL, pid + "/initial-clusters"))
            self.repo.insert(
                tx,
                "cluster_versions",
                {
                    "cluster_version": version,
                    "project_id": pid,
                    "previous_version": None,
                    "created_at": now(),
                },
            )
            for member in pool:
                self.repo.insert(
                    tx,
                    "cluster_members",
                    {
                        "cluster_version": version,
                        "asset_id": member["asset_id"],
                        "group_id": str(uuid5(NAMESPACE_URL, pid + "/" + member["asset_id"])),
                    },
                )
            self.repo.insert(tx, "cluster_state", {"project_id": pid, "cluster_version": version})
        if not candidates:
            return
        state = self.a.one(tx, "cluster_state", project_id=pid)
        if state["candidate_ready"]:
            return
        metadata = self.assets.annotation_availability(tx, [m["asset_id"] for m in pool])
        ids = sorted(metadata)
        for i, aid in enumerate(ids):
            for bid in ids[i + 1 :]:
                left, right = metadata[aid]["dhash"], metadata[bid]["dhash"]
                if not left or not right:
                    continue
                distance = (int(left, 16) ^ int(right, 16)).bit_count()
                if distance <= 8:
                    self.repo.insert(
                        tx,
                        "pair_reviews",
                        {
                            "pair_id": str(uuid5(NAMESPACE_URL, pid + "/" + aid + "/" + bid)),
                            "project_id": pid,
                            "asset_low": aid,
                            "asset_high": bid,
                            "distance": distance,
                        },
                    )
        self.repo.update(tx, "cluster_state", {"project_id": pid}, {"candidate_ready": 1})
        self.bump_cluster(tx, pid)

    def bump_cluster(self, tx, pid):
        p = self.a.base(tx, pid)
        self.repo.update(tx, "projects", {"project_id": pid}, {"cluster_revision": p["cluster_revision"] + 1})
        self.repo.update(
            tx, "cluster_state", {"project_id": pid}, {"confirmed_revision": None, "confirmation_hash": None}
        )
        self.a.bump(tx, pid)

    def cluster_map(self, tx, pid):
        state = self.a.one(tx, "cluster_state", project_id=pid)
        return state, {
            r["asset_id"]: r["group_id"]
            for r in self.repo.rows(tx, "cluster_members", cluster_version=state["cluster_version"])
        }

    def grouping(self, tx, pid):
        p = self.project(tx, pid)
        state, members = self.cluster_map(tx, pid)
        pool = sorted(self.a.pool(tx, pid), key=lambda m: m["ordinal"])
        info = self.assets.annotation_availability(tx, list(members))
        groups = {}
        for member in pool:
            aid = member["asset_id"]
            record = info.get(aid, {})
            groups.setdefault(members[aid], []).append(
                {
                    **member,
                    "available": bool(
                        record.get("readable")
                        and not record.get("hidden", True)
                        and record.get("sha256") == member["asset_sha256"]
                    ),
                    "width": record.get("width"),
                    "height": record.get("height"),
                }
            )
        pairs = self.repo.rows(tx, "pair_reviews", project_id=pid)
        conflicts = [
            r
            for r in pairs
            if (r["decision"] == "DIFFERENT" and members[r["asset_low"]] == members[r["asset_high"]])
            or (r["decision"] == "SAME" and members[r["asset_low"]] != members[r["asset_high"]])
        ]
        stats = {
            "assets_total": len(pool),
            "assets_reviewed": sum(bool(a["asset_reviewed"]) for a in pool),
            "pairs_total": len(pairs),
            "pairs_pending": sum(r["decision"] is None for r in pairs),
            "pairs_unsure": sum(r["decision"] == "UNSURE" for r in pairs),
            "conflicts": len(conflicts),
            "unavailable": sum(not a["available"] for group in groups.values() for a in group),
        }
        return {
            "items": [{"group_id": gid, "members": values} for gid, values in groups.items()],
            "cluster_revision": p["cluster_revision"],
            "cluster_version": state["cluster_version"],
            "candidate_ready": bool(state["candidate_ready"]),
            "candidate_version": state["candidate_version"],
            "confirmed": state["confirmed_revision"] == p["cluster_revision"],
            "stats": stats,
            "blocking_issue_count": len(self.blockers(tx, pid)),
        }

    def candidates(self, tx, pid, state=None):
        self.project(tx, pid)
        _, members = self.cluster_map(tx, pid)
        rows = sorted(
            self.repo.rows(tx, "pair_reviews", project_id=pid), key=lambda r: (r["distance"], r["pair_id"])
        )
        if state:
            rows = [r for r in rows if (r["decision"] or "PENDING") == state]
        return [
            {**r, "left_group": members[r["asset_low"]], "right_group": members[r["asset_high"]]}
            for r in rows
        ]

    def cluster_history(self, tx, pid):
        self.project(tx, pid)
        current = self.a.one(tx, "cluster_state", project_id=pid)["cluster_version"]
        pool = {a["asset_id"]: a["ordinal"] for a in self.a.pool(tx, pid)}
        changes = self.store.audit_history(tx, pid, ["annotation.clusters.revise"])
        result = []
        for row in sorted(
            self.repo.rows(tx, "cluster_versions", project_id=pid),
            key=lambda r: (r["created_at"], r["cluster_version"]),
            reverse=True,
        ):
            groups = {}
            for m in self.repo.rows(tx, "cluster_members", cluster_version=row["cluster_version"]):
                groups.setdefault(m["group_id"], []).append(
                    {"asset_id": m["asset_id"], "ordinal": pool[m["asset_id"]]}
                )
            operation = next(
                (
                    c["data"]["operation"]
                    for c in changes
                    if c["data"].get("cluster_version") == row["cluster_version"]
                ),
                "INITIAL",
            )
            result.append(
                {
                    **row,
                    "current": row["cluster_version"] == current,
                    "operation": operation,
                    "groups": [
                        {"group_id": gid, "members": sorted(values, key=lambda v: v["ordinal"])}
                        for gid, values in groups.items()
                    ],
                }
            )
        return result

    def queue_candidates(self, tx, pid, retry_of=None):
        self.project(tx, pid, True)
        require(
            not self.a.one(tx, "cluster_state", project_id=pid)["candidate_ready"],
            "CANDIDATES_ALREADY_READY",
            "候选已准备，无需重建",
        )
        return self.jobs.submit_evaluation(
            tx, "evaluation.annotation.candidates", {"project_id": pid}, retry_of
        )

    def review_asset(self, tx, pid, aid, data):
        self.project(tx, pid, True)
        asset = self.a.one(tx, "project_assets", project_id=pid, asset_id=aid)
        require(asset["review_revision"] == data["expected_review_revision"], "ANNOTATION_REVISION_CONFLICT")
        if data["reviewed"]:
            require(
                data.get("_verified_preview")
                == {"asset_id": aid, "sha256": asset["asset_sha256"], "kind": "THUMBNAIL"},
                "PREVIEW_NOT_AVAILABLE",
                "请先重新加载有效预览",
            )
            info = self.assets.annotation_availability(tx, [aid])[aid]
            require(info["readable"] and not info["hidden"], "ASSET_NOT_AVAILABLE")
        self.repo.update(
            tx,
            "project_assets",
            {"project_id": pid, "asset_id": aid},
            {"asset_reviewed": int(data["reviewed"]), "review_revision": asset["review_revision"] + 1},
        )
        self.bump_cluster(tx, pid)
        self.store.audit(
            tx, "annotation.asset.review", aid, {"project_id": pid, "reviewed": data["reviewed"]}
        )
        return self.grouping(tx, pid)

    def review_pair(self, tx, pid, pair_id, data):
        self.project(tx, pid, True)
        pair = self.a.one(tx, "pair_reviews", project_id=pid, pair_id=pair_id)
        require(pair["revision"] == data["expected_pair_revision"], "ANNOTATION_REVISION_CONFLICT")
        if data["decision"] != "UNSURE":
            expected = [
                {
                    "asset_id": aid,
                    "sha256": self.a.one(tx, "project_assets", project_id=pid, asset_id=aid)["asset_sha256"],
                    "kind": "THUMBNAIL",
                }
                for aid in (pair["asset_low"], pair["asset_high"])
            ]
            require(
                data.get("_verified_preview") == expected,
                "PREVIEW_NOT_AVAILABLE",
                "请加载两张有效预览后再判断",
            )
            info = self.assets.annotation_availability(tx, [v["asset_id"] for v in expected])
            require(
                all(info[v["asset_id"]]["readable"] and not info[v["asset_id"]]["hidden"] for v in expected),
                "ASSET_NOT_AVAILABLE",
            )
        self.repo.update(
            tx,
            "pair_reviews",
            {"pair_id": pair_id},
            {"decision": data["decision"], "revision": pair["revision"] + 1},
        )
        self.bump_cluster(tx, pid)
        self.store.audit(
            tx, "annotation.pair.review", pair_id, {"project_id": pid, "decision": data["decision"]}
        )
        return self.a.one(tx, "pair_reviews", pair_id=pair_id)

    def verify_member_preview(self, pid, aid, data):
        with self.store.read() as tx:
            self.project(tx, pid, True)
            asset = self.a.one(tx, "project_assets", project_id=pid, asset_id=aid)
            require(
                asset["review_revision"] == data["expected_review_revision"], "ANNOTATION_REVISION_CONFLICT"
            )
        return self.assets.verify_annotation_preview(aid, "THUMBNAIL") if data["reviewed"] else None

    def verify_pair_previews(self, pid, pair_id, data):
        with self.store.read() as tx:
            self.project(tx, pid, True)
            pair = self.a.one(tx, "pair_reviews", project_id=pid, pair_id=pair_id)
            require(pair["revision"] == data["expected_pair_revision"], "ANNOTATION_REVISION_CONFLICT")
        if data["decision"] == "UNSURE":
            return None
        return [
            self.assets.verify_annotation_preview(aid, "THUMBNAIL")
            for aid in (pair["asset_low"], pair["asset_high"])
        ]

    def revise_clusters(self, tx, pid, data):
        p = self.project(tx, pid, True)
        require(p["cluster_revision"] == data["expected_cluster_revision"], "ANNOTATION_REVISION_CONFLICT")
        state, mapping = self.cluster_map(tx, pid)
        previous_mapping = dict(mapping)
        groups = set(mapping.values())
        operation = data["operation"]
        if operation == "MERGE":
            ids = data.get("group_ids") or []
            require(
                len(ids) >= 2 and len(set(ids)) == len(ids) and set(ids) <= groups,
                "CLUSTER_CONFLICT",
                "请选择两个或更多不同的完整组",
            )
            target = uid()
            mapping = {a: target if g in ids else g for a, g in mapping.items()}
        elif operation == "SPLIT":
            source = data.get("group_id")
            parts = data.get("partitions") or []
            original = {a for a, g in mapping.items() if g == source}
            flat = [a for part in parts for a in part]
            require(
                source in groups
                and len(parts) >= 2
                and all(parts)
                and len(flat) == len(set(flat))
                and set(flat) == original,
                "CLUSTER_CONFLICT",
                "拆分必须完整且不重复地分配组内所有图片",
            )
            for part in parts:
                gid = uid()
                for aid in part:
                    mapping[aid] = gid
        else:
            ids = data.get("asset_ids") or []
            target = data.get("target_group_id")
            require(
                ids and len(ids) == len(set(ids)) and set(ids) <= set(mapping) and target in groups,
                "CLUSTER_CONFLICT",
                "移动成员或目标组无效",
            )
            for aid in ids:
                mapping[aid] = target
        for pair in self.repo.rows(tx, "pair_reviews", project_id=pid):
            require(
                pair["decision"] != "DIFFERENT"
                or mapping[pair["asset_low"]] != mapping[pair["asset_high"]]
                or previous_mapping[pair["asset_low"]] == previous_mapping[pair["asset_high"]],
                "CLUSTER_CONFLICT",
                "操作新增了已确认不同图的同组冲突，请先复核相关候选",
            )
        version = uid()
        self.repo.insert(
            tx,
            "cluster_versions",
            {
                "cluster_version": version,
                "project_id": pid,
                "previous_version": state["cluster_version"],
                "created_at": now(),
            },
        )
        for aid, gid in mapping.items():
            self.repo.insert(
                tx, "cluster_members", {"cluster_version": version, "asset_id": aid, "group_id": gid}
            )
        self.repo.update(tx, "cluster_state", {"project_id": pid}, {"cluster_version": version})
        self.bump_cluster(tx, pid)
        self.store.audit(
            tx,
            "annotation.clusters.revise",
            pid,
            {
                "operation": operation,
                "cluster_version": version,
                "previous_version": state["cluster_version"],
            },
        )
        return self.grouping(tx, pid)

    def confirm(self, tx, pid, data):
        p = self.project(tx, pid, True)
        require(p["cluster_revision"] == data["expected_cluster_revision"], "ANNOTATION_REVISION_CONFLICT")
        grouping = self.grouping(tx, pid)
        stats = grouping["stats"]
        require(
            grouping["candidate_ready"]
            and stats["assets_reviewed"] == stats["assets_total"]
            and not any(stats[k] for k in ("pairs_pending", "pairs_unsure", "conflicts", "unavailable")),
            "CLUSTER_INCOMPLETE",
            "请完成全部图片检查、候选判断并处理分组冲突",
        )
        self.bump_cluster(tx, pid)
        revision = p["cluster_revision"] + 1
        proof = digest(
            {"members": grouping["items"], "pairs": self.candidates(tx, pid), "revision": revision}
        )
        self.repo.update(
            tx,
            "cluster_state",
            {"project_id": pid},
            {"confirmed_revision": revision, "confirmation_hash": proof},
        )
        self.store.audit(
            tx, "annotation.clusters.confirm", pid, {"revision": revision, "confirmation_hash": proof}
        )
        return self.grouping(tx, pid)

    def blockers(self, tx, pid):
        active = {q["query_version"] for q in self.a.queries(tx, pid) if q["review_status"] == "ACCEPTED"}
        semantic = {"QUERY_AMBIGUOUS", "TRANSLATION_MISMATCH", "QUERY_NOT_USEFUL"}
        result = []
        for issue in self.repo.rows(tx, "issues", project_id=pid):
            if issue["type"] in semantic and (not issue["query_version"] or issue["query_version"] in active):
                if issue["state"] == "OPEN" or issue["query_resolution"] != "CONFIRM_ORIGINAL":
                    result.append(issue["issue_id"])
            elif issue["type"] == "IMAGE_PROBLEM" and issue["state"] == "OPEN":
                result.append(issue["issue_id"])
        return result

    def verify_pool(self, pid, check=None):
        with self.store.read() as tx:
            p = self.project(tx, pid)
            pool = self.a.pool(tx, pid)
            catalog = self.store.revision(tx)
        for asset in pool:
            if check:
                check()
            proof = self.assets.verify_annotation_preview(asset["asset_id"], "ORIGINAL")
            require(proof["sha256"] == asset["asset_sha256"], "ASSET_NOT_AVAILABLE")
        return {"project_id": pid, "pool_hash": p["pool_hash"], "catalog_revision": catalog}

    def snapshot_create(self, tx, pid, data):
        p = self.project(tx, pid, True)
        require(p["state"] in {"ACTIVE", "COMPLETED"}, "PROJECT_STATE_CONFLICT", "请先确认项目方案")
        require(
            p["annotation_revision"] == data["expected_annotation_revision"]
            and p["cluster_revision"] == data["expected_cluster_revision"],
            "ANNOTATION_REVISION_CONFLICT",
        )
        require(
            data.get("_verified_pool")
            == {"project_id": pid, "pool_hash": p["pool_hash"], "catalog_revision": self.store.revision(tx)},
            "SNAPSHOT_CHANGED",
            "素材或范围在冻结期间改变，请重新检查",
        )
        grouping = self.grouping(tx, pid)
        require(grouping["confirmed"], "CLUSTER_INCOMPLETE", "近重复复核尚未确认")
        require(not self.blockers(tx, pid), "ANNOTATION_ISSUES_OPEN", "存在未确认语义或未处理图片问题")
        queries = [q for q in self.a.queries(tx, pid) if q["review_status"] == "ACCEPTED"]
        rows = [r for r in self.a.rows(tx, pid) if r["review_status"] == "ACCEPTED"]
        require(
            queries
            and rows
            and all(r["state"] == "GRADED" and r["availability"] == "AVAILABLE" for r in rows),
            "ANNOTATION_INCOMPLETE",
            "固定池必须全部评分；跳过与不可用项不能减少分母",
        )
        grades = {q["query_version"]: {} for q in queries}
        events = {q["query_version"]: {} for q in queries}
        cutoff = 0
        for row in rows:
            event = self.a.one(tx, "events", event_id=row["current_effective_event_id"])
            grades[row["query_version"]][row["asset_id"]] = row["grade"]
            events[row["query_version"]][row["asset_id"]] = event["event_id"]
            cutoff = max(cutoff, event["event_seq"])
        cutoff = self.store.event_cutoff(tx)
        sid = uid()
        stamp = now()
        manifest = {
            "format_version": 1,
            "snapshot_id": sid,
            "project_id": pid,
            "purpose": "DEVELOPMENT",
            "pool_hash": p["pool_hash"],
            "query_set_hash": self.a.project(tx, pid)["query_set_hash"],
            "protocol_version": p["protocol_version"],
            "build_id": "0.1.0-annotation-b1",
            "source_revision": p["annotation_revision"],
            "cluster_revision": p["cluster_revision"],
            "cluster_version": grouping["cluster_version"],
            "candidate_version": grouping["candidate_version"],
            "confirmation_hash": self.a.one(tx, "cluster_state", project_id=pid)["confirmation_hash"],
            "assets": self.a.pool(tx, pid),
            "queries": queries,
            "qrels": grades,
            "label_events": events,
            "label_cutoff_event_seq": cutoff,
            "groups": grouping["items"],
            "created_at": stamp,
        }
        self.repo.insert(
            tx,
            "snapshots",
            {
                "snapshot_id": sid,
                "project_id": pid,
                "purpose": "DEVELOPMENT",
                "source_revision": p["annotation_revision"],
                "cluster_revision": p["cluster_revision"],
                "label_cutoff_event_seq": cutoff,
                "data_json": json.dumps(manifest),
                "checksum": digest(manifest),
                "created_at": stamp,
            },
        )
        return self.snapshot(tx, pid, sid)

    def snapshot_preflight(self, pid, data):
        with self.store.read() as tx:
            p = self.project(tx, pid, True)
            require(p["state"] in {"ACTIVE", "COMPLETED"}, "PROJECT_STATE_CONFLICT", "请先确认项目方案")
            require(
                p["annotation_revision"] == data["expected_annotation_revision"]
                and p["cluster_revision"] == data["expected_cluster_revision"],
                "ANNOTATION_REVISION_CONFLICT",
            )
            require(self.grouping(tx, pid)["confirmed"], "CLUSTER_INCOMPLETE", "分组复核尚未确认")
            require(not self.blockers(tx, pid), "ANNOTATION_ISSUES_OPEN", "存在未确认语义或未处理图片问题")
            rows = [r for r in self.a.rows(tx, pid) if r["review_status"] == "ACCEPTED"]
            require(
                rows and all(r["state"] == "GRADED" and r["availability"] == "AVAILABLE" for r in rows),
                "ANNOTATION_INCOMPLETE",
                "请完成固定池全部评分",
            )
        return self.verify_pool(pid)

    def snapshot_data(self, tx, pid, sid):
        self.project(tx, pid)
        row = self.a.one(tx, "snapshots", project_id=pid, snapshot_id=sid)
        data = self.checked_json(row["data_json"], row["checksum"], "SNAPSHOT_INVALID")
        require(
            data.get("format_version") == 1
            and digest(data) == row["checksum"]
            and data["purpose"] == "DEVELOPMENT"
            and data["project_id"] == pid
            and data["snapshot_id"] == sid,
            "SNAPSHOT_INVALID",
            "快照校验失败",
        )
        return row, data

    def snapshot(self, tx, pid, sid):
        row, data = self.snapshot_data(tx, pid, sid)
        p = self.a.base(tx, pid)
        info = self.assets.annotation_availability(tx, [a["asset_id"] for a in data["assets"]])
        valid = p["annotation_revision"] == row["source_revision"] and all(
            info.get(a["asset_id"], {}).get("readable")
            and not info[a["asset_id"]]["hidden"]
            and info[a["asset_id"]]["sha256"] == a["asset_sha256"]
            for a in data["assets"]
        )
        return {k: v for k, v in row.items() if k != "data_json"} | {
            "asset_count": len(data["assets"]),
            "query_count": len(data["queries"]),
            "validity": "CURRENT" if valid else "STALE",
            "release_gate": "NOT_RUN",
            "purpose": "DEVELOPMENT_ONLY",
        }

    def snapshots(self, tx, pid):
        self.project(tx, pid)
        values = []
        for row in sorted(
            self.repo.rows(tx, "snapshots", project_id=pid), key=lambda r: r["created_at"], reverse=True
        ):
            try:
                values.append(self.snapshot(tx, pid, row["snapshot_id"]))
            except PVIError as exc:
                values.append(
                    {
                        "snapshot_id": row["snapshot_id"],
                        "created_at": row["created_at"],
                        "checksum": row["checksum"],
                        "validity": "INVALID",
                        "asset_count": None,
                        "query_count": None,
                        "error": {"code": exc.code},
                        "release_gate": "NOT_RUN",
                    }
                )
        return values

    def require_snapshot(self, tx, pid, sid):
        self.project(tx, pid, True)
        self.compute_ready()
        require(
            self.snapshot(tx, pid, sid)["validity"] == "CURRENT",
            "SNAPSHOT_STALE",
            "标注或素材已变，请创建新快照",
        )
        return self.snapshot_data(tx, pid, sid)[1]

    def register_rank(self, tx, pid, sid, candidates, job_id, run_id):
        self.require_snapshot(tx, pid, sid)
        self.repo.insert(
            tx,
            "ranking_runs",
            {
                "run_id": run_id,
                "project_id": pid,
                "snapshot_id": sid,
                "candidates_json": json.dumps(candidates),
                "job_id": job_id,
                "created_at": now(),
            },
        )
        return self.run_view(tx, pid, run_id)

    def run_data(self, tx, pid, rid):
        self.project(tx, pid)
        row = self.a.one(tx, "ranking_runs", project_id=pid, run_id=rid)
        candidates = self.candidate_data(row["candidates_json"])
        result = (
            self.checked_json(row["result_json"], row["checksum"], "RANKINGS_INVALID")
            if row["result_json"] is not None
            else None
        )
        if result is not None:
            snapshot, manifest = self.snapshot_data(tx, pid, row["snapshot_id"])
            require(
                result.get("format_version") == 1
                and result.get("candidates") == candidates
                and result.get("snapshot_checksum") == snapshot["checksum"]
                and isinstance(result.get("rankings"), dict)
                and set(result["rankings"]) == {c["candidate_id"] for c in candidates},
                "RANKINGS_INVALID",
                "排名工件与冻结候选或快照绑定不一致",
            )
            for ranked in result["rankings"].values():
                qrels = manifest["qrels"]
                require(
                    isinstance(ranked, dict)
                    and set(ranked) == set(qrels)
                    and all(
                        isinstance(ranked[q], list)
                        and all(isinstance(a, str) for a in ranked[q])
                        and len(ranked[q]) == len(qrels[q])
                        and set(ranked[q]) == set(qrels[q])
                        for q in qrels
                    ),
                    "RANKINGS_INVALID",
                    "排名必须完整覆盖固定查询与图片池",
                )
        return row, result

    def ranking_input(self, tx, pid, rid):
        row, _ = self.run_data(tx, pid, rid)
        snapshot, manifest = self.snapshot_data(tx, pid, row["snapshot_id"])
        return {
            "snapshot_checksum": snapshot["checksum"],
            "manifest": manifest,
            "candidates": self.candidate_data(row["candidates_json"]),
        }

    def task_object(self, tx, pid, kind, identity):
        self.project(tx, pid)
        table, key = (
            ("ranking_runs", "run_id") if kind == "workflows.annotation.rank" else ("reports", "report_id")
        )
        return self.a.one(tx, table, project_id=pid, **{key: identity})

    def retry_input(self, tx, previous):
        self.compute_ready()
        payload = previous["payload"]
        pid = payload["project_id"]
        key = "run_id" if previous["kind"] == "workflows.annotation.rank" else "report_id"
        obj = self.task_object(tx, pid, previous["kind"], payload[key])
        require(
            obj["job_id"] == previous["job_id"] and not obj["result_json"],
            "JOB_NOT_RETRYABLE",
            "结果已发布或已有后续重试",
        )
        self.require_snapshot(tx, pid, obj["snapshot_id"])
        return key, payload[key]

    def rebind_task(self, tx, kind, identity, job_id):
        table, key = (
            ("ranking_runs", "run_id") if kind == "workflows.annotation.rank" else ("reports", "report_id")
        )
        self.repo.update(tx, table, {key: identity}, {"job_id": job_id})

    def publish_result(self, tx, pid, kind, identity, job_id, result):
        row = self.task_object(tx, pid, kind, identity)
        require(row["job_id"] == job_id, "LEASE_LOST", "任务已被新重试取代")
        checksum = digest(result)
        if row["result_json"]:
            require(row["checksum"] == checksum, "RESULT_CONFLICT", "已发布结果不能覆写")
            return
        table, key = (
            ("ranking_runs", "run_id") if kind == "workflows.annotation.rank" else ("reports", "report_id")
        )
        self.repo.update(
            tx, table, {key: identity}, {"result_json": json.dumps(result), "checksum": checksum}
        )

    def runs(self, tx, pid):
        self.project(tx, pid)
        values = []
        for row in sorted(
            self.repo.rows(tx, "ranking_runs", project_id=pid), key=lambda r: r["created_at"], reverse=True
        ):
            try:
                values.append(self.run_view(tx, pid, row["run_id"]))
            except PVIError as exc:
                values.append(
                    {
                        "run_id": row["run_id"],
                        "snapshot_id": row["snapshot_id"],
                        "job_id": row["job_id"],
                        "state": "UNAVAILABLE",
                        "validity": "INVALID",
                        "candidate_ids": [],
                        "error": {"code": exc.code},
                    }
                )
        return values

    def reports(self, tx, pid):
        self.project(tx, pid)
        values = []
        for row in sorted(
            self.repo.rows(tx, "reports", project_id=pid), key=lambda r: r["created_at"], reverse=True
        ):
            try:
                values.append(self.report(tx, pid, row["report_id"]))
            except PVIError as exc:
                values.append(
                    {
                        "report_id": row["report_id"],
                        "snapshot_id": row["snapshot_id"],
                        "job_id": row["job_id"],
                        "state": "UNAVAILABLE",
                        "validity": "INVALID",
                        "result": None,
                        "error": {"code": exc.code},
                        "release_gate": "NOT_RUN",
                    }
                )
        return values

    def report_available(self, tx, pid):
        if not self.compute or self.a.base(tx, pid)["state"] not in {"ACTIVE", "COMPLETED"}:
            return False
        for row in self.repo.rows(tx, "ranking_runs", project_id=pid):
            if not row["result_json"]:
                continue
            try:
                self.run_data(tx, pid, row["run_id"])
                if (
                    self.jobs.get(tx, row["job_id"])["state"] == "SUCCEEDED"
                    and self.snapshot(tx, pid, row["snapshot_id"])["validity"] == "CURRENT"
                ):
                    return True
            except PVIError:
                continue
        return False

    def run_view(self, tx, pid, rid):
        row, result = self.run_data(tx, pid, rid)
        job = self.jobs.get(tx, row["job_id"])
        return {
            "run_id": rid,
            "snapshot_id": row["snapshot_id"],
            "job_id": row["job_id"],
            "state": job["state"],
            "error": job["error"],
            "created_at": row["created_at"],
            "checksum": row["checksum"],
            "candidate_ids": [c["candidate_id"] for c in self.candidate_data(row["candidates_json"])],
            "validity": self.snapshot(tx, pid, row["snapshot_id"])["validity"],
        }

    def queue_report(self, tx, pid, data):
        sid = data["snapshot_id"]
        self.require_snapshot(tx, pid, sid)
        candidates = set(data["registered_candidate_ids"])
        runs = sorted(
            self.repo.rows(tx, "ranking_runs", project_id=pid, snapshot_id=sid),
            key=lambda r: r["created_at"],
            reverse=True,
        )
        selected = None
        for run in runs:
            if data.get("ranking_run_id") and data["ranking_run_id"] != run["run_id"]:
                continue
            try:
                candidate_ids = {c["candidate_id"] for c in self.candidate_data(run["candidates_json"])}
                if (
                    candidate_ids == candidates
                    and run["result_json"]
                    and self.jobs.get(tx, run["job_id"])["state"] == "SUCCEEDED"
                ):
                    self.run_data(tx, pid, run["run_id"])
                    selected = run
                    break
            except PVIError:
                if data.get("ranking_run_id"):
                    raise
        require(selected is not None, "RANKINGS_NOT_READY", "请先完成同一快照、同一候选集合的排名任务")
        report_id = uid()
        job = self.jobs.submit_evaluation(
            tx, "evaluation.annotation.report", {"project_id": pid, "report_id": report_id}
        )
        self.repo.insert(
            tx,
            "reports",
            {
                "report_id": report_id,
                "project_id": pid,
                "snapshot_id": sid,
                "run_id": selected["run_id"],
                "job_id": job["job_id"],
                "created_at": now(),
            },
        )
        return self.report(tx, pid, report_id)

    def calculate_report(self, tx, pid, report_id):
        row = self.a.one(tx, "reports", project_id=pid, report_id=report_id)
        snap, manifest = self.snapshot_data(tx, pid, row["snapshot_id"])
        run, rankings = self.run_data(tx, pid, row["run_id"])
        require(
            rankings is not None and rankings["snapshot_checksum"] == snap["checksum"], "RANKINGS_INVALID"
        )
        models = {}
        for cid, ranked in rankings["rankings"].items():
            qrels = manifest["qrels"]
            require(
                set(ranked) == set(qrels)
                and all(len(ranked[q]) == len(qrels[q]) and set(ranked[q]) == set(qrels[q]) for q in qrels),
                "RANKINGS_INVALID",
                "排名必须完整覆盖固定池",
            )
            groups = {}
            for field in ("language", "category"):
                groups[field] = {
                    value: evaluate(
                        ranked,
                        {
                            q["query_version"]: qrels[q["query_version"]]
                            for q in manifest["queries"]
                            if q[field] == value
                        },
                    )
                    for value in sorted({q[field] for q in manifest["queries"]})
                }
            models[cid] = {"overall": evaluate(ranked, qrels), "groups": groups}
        return {
            "format_version": 1,
            "purpose": "DEVELOPMENT_ONLY",
            "release_gate": "NOT_RUN",
            "snapshot_id": row["snapshot_id"],
            "snapshot_checksum": snap["checksum"],
            "ranking_checksum": run["checksum"],
            "label_cutoff_event_seq": manifest["label_cutoff_event_seq"],
            "candidate_manifests": rankings["candidates"],
            "warnings": rankings.get("warnings", {}),
            "models": models,
            "protocol_version": manifest["protocol_version"],
            "queries": [
                {k: q[k] for k in ("query_version", "text", "language", "category")}
                for q in manifest["queries"]
            ],
        }

    def report(self, tx, pid, rid):
        self.project(tx, pid)
        row = self.a.one(tx, "reports", project_id=pid, report_id=rid)
        job = self.jobs.get(tx, row["job_id"])
        result = (
            self.checked_json(row["result_json"], row["checksum"], "REPORT_INVALID")
            if row["result_json"] is not None
            else None
        )
        if result is not None:
            require(
                result.get("format_version", 1) == 1 and digest(result) == row["checksum"],
                "REPORT_INVALID",
                "报告校验失败",
            )
            run, rankings = self.run_data(tx, pid, row["run_id"])
            snapshot, _ = self.snapshot_data(tx, pid, row["snapshot_id"])
            require(
                run["snapshot_id"] == row["snapshot_id"]
                and run["checksum"] == result["ranking_checksum"]
                and snapshot["checksum"] == result["snapshot_checksum"]
                and rankings is not None
                and rankings["snapshot_checksum"] == snapshot["checksum"],
                "REPORT_INVALID",
                "报告上游证据不完整或绑定不一致",
            )
        return {k: v for k, v in row.items() if k != "result_json"} | {
            "state": job["state"],
            "error": job["error"],
            "validity": self.snapshot(tx, pid, row["snapshot_id"])["validity"],
            "result": result,
            "purpose": "DEVELOPMENT_ONLY",
            "release_gate": "NOT_RUN",
        }
