"""Immutable retrieval plans. No public TEST content or execution in C01."""

import json
import unicodedata

from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.annotation_service import require
from pvi_core.evaluation.workbench import EvaluationWorkbench
from pvi_core.kernel.types import now, uid

PROTOCOL = {
    "version": "m1-sealed-retrieval-v1",
    "k": 10,
    "seed": 42,
    "min_assets": 200,
    "max_assets": 500,
    "min_queries": 10,
    "min_macro_ndcg": 0.60,
    "min_macro_attainable_recall_ratio": 0.50,
    "relevant_grade": 1,
    "gain": "2^grade-1",
    "no_relevant_queries": "separate",
}


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


class RetrievalPlans:
    def __init__(self, repo, annotations, compute=True, execution_enabled=False):
        self.repo, self.annotations, self.compute = repo, annotations, compute
        self.execution_enabled = execution_enabled
        self.governance = None

    def available(self):
        self.annotations.available()
        require(self.compute, "CAPABILITY_DISABLED", "封存计算已停用", 503)

    def one(self, tx, table, **filters):
        self.available()
        rows = self.repo.rows(tx, table, **filters)
        require(bool(rows), "NOT_FOUND", "记录不存在", 404)
        return rows[0]

    def batch_data(self, tx, bid):
        row = self.one(tx, "batches", batch_id=bid)
        return row, EvaluationWorkbench.checked_json(
            row["manifest_json"], row["checksum"], "TEST_BATCH_INVALID"
        )

    def register_batch(self, tx, assets, queries, provenance=None):
        """Trusted owner port only; C02 must validate history before calling it."""
        self.available()
        require(0 < len(assets) <= 500 and 0 < len(queries) <= 200, "INVALID_TEST_BATCH")
        require(
            all(
                isinstance(a, dict)
                and set(a) == {"asset_id", "sha256"}
                and all(isinstance(v, str) and v for v in a.values())
                for a in assets
            )
            and len({a["asset_id"] for a in assets}) == len(assets)
            and len({a["sha256"] for a in assets}) == len(assets),
            "INVALID_TEST_BATCH",
        )
        require(
            all(
                isinstance(q, dict)
                and set(q) == {"text", "intent_id", "language", "category"}
                and all(isinstance(v, str) and normalized(v) for v in q.values())
                and len(q["text"]) <= 500
                and q["language"] in {"zh", "en"}
                and q["category"] in {"COLOR", "SCENE", "COMPOSITION", "CHARACTER", "OTHER"}
                for q in queries
            ),
            "INVALID_TEST_BATCH",
        )
        require(len({normalized(q["text"]) for q in queries}) == len(queries), "INVALID_TEST_BATCH")
        if self.governance:
            self.governance.check_development_history(tx, queries)
            self.governance.record(tx, queries, "TEST", "registered-test-batch")
        keys = sorted(
            {
                digest({kind: normalized(q[field])})
                for q in queries
                for kind, field in (("query_text", "text"), ("intent", "intent_id"))
            }
        )
        manifest = {
            "format_version": 1,
            "assets": sorted(assets, key=lambda a: a["asset_id"]),
            "queries": sorted(queries, key=lambda q: (q["intent_id"], q["language"], q["text"])),
            "material_keys": keys,
        }
        if provenance is not None:
            manifest["provenance"] = provenance
        checksum = digest(manifest)
        existing = self.repo.rows(tx, "batches", checksum=checksum)
        if existing:
            return self.batch_view(tx, existing[0]["batch_id"])
        bid = uid()
        self.repo.insert(
            tx,
            "batches",
            {
                "batch_id": bid,
                "manifest_json": json.dumps(manifest),
                "checksum": checksum,
                "asset_count": len(assets),
                "query_count": len(queries),
                "created_at": now(),
                "provenance_json": json.dumps(provenance) if provenance is not None else None,
            },
        )
        self.annotations.store.audit(tx, "retrieval.batch.register", bid, {"checksum": checksum})
        return self.batch_view(tx, bid)

    def batch_view(self, tx, bid):
        row, _ = self.batch_data(tx, bid)
        return {k: row[k] for k in ("batch_id", "checksum", "asset_count", "query_count", "created_at")} | {
            "reserved": bool(self.repo.rows(tx, "batch_uses", batch_id=bid)),
            "content_available": False,
            "controlled": row.get("provenance_json") is not None,
        }

    def batches(self, tx):
        self.available()
        return [self.batch_view(tx, b["batch_id"]) for b in self.repo.rows(tx, "batches")]

    def create(self, tx, bid, candidates):
        self.available()
        require(
            len(candidates) == 2 and candidates[0]["candidate_id"] != candidates[1]["candidate_id"],
            "INVALID_CANDIDATES",
            "候选与基线必须不同",
        )
        EvaluationWorkbench.candidate_data(json.dumps(candidates))
        require(all(c["available"] for c in candidates), "ENCODER_NOT_READY")
        batch, _ = self.batch_data(tx, bid)
        manifest = {
            "format_version": 1,
            "task_type": "RETRIEVAL",
            "batch_id": bid,
            "batch_checksum": batch["checksum"],
            "candidate": candidates[0],
            "baseline": candidates[1],
            "protocol": dict(PROTOCOL),
            "build_id": "0.1.0-annotation-c1",
        }
        pid = uid()
        self.repo.insert(
            tx,
            "plans",
            {
                "plan_id": pid,
                "batch_id": bid,
                "state": "DRAFT",
                "revision": 1,
                "manifest_json": json.dumps(manifest),
                "checksum": digest(manifest),
                "created_at": now(),
            },
        )
        self.annotations.store.audit(tx, "retrieval.plan.create", pid, {"checksum": digest(manifest)})
        return self.view(tx, pid)

    def data(self, tx, pid):
        row = self.one(tx, "plans", plan_id=pid)
        manifest = EvaluationWorkbench.checked_json(row["manifest_json"], row["checksum"], "PLAN_INVALID")
        batch, _ = self.batch_data(tx, row["batch_id"])
        require(
            manifest.get("batch_id") == row["batch_id"]
            and manifest.get("batch_checksum") == batch["checksum"],
            "PLAN_INVALID",
        )
        return row, manifest

    def execution_records(self, tx, pid):
        """Audit ancestry is authoritative; wall-clock time is display metadata."""
        self.available()
        rows = self.repo.rows(tx, "execution_runs", plan_id=pid)
        successors = {}
        for row in rows:
            parent = row["previous_execution_id"]
            require(parent not in successors, "EXECUTION_CHAIN_INVALID")
            successors[parent] = row
        ordered, parent = [], None
        while parent in successors:
            row = successors.pop(parent)
            ordered.append(row)
            parent = row["execution_id"]
        require(len(ordered) == len(rows), "EXECUTION_CHAIN_INVALID")
        return ordered

    def view(self, tx, pid):
        row, manifest = self.data(tx, pid)
        state = row["state"]
        runs = self.execution_records(tx, pid)
        if runs:
            latest = runs[-1]
            job_state = self.annotations.jobs.get(tx, latest["job_id"])["state"]
            state = (
                "COMPLETED"
                if job_state == "SUCCEEDED"
                else "FAILED"
                if job_state in {"FAILED", "CANCELLED"}
                else "RUNNING"
            )
        return {k: v for k, v in row.items() if k != "manifest_json"} | {
            "state": state,
            "task_type": "RETRIEVAL",
            "candidate": manifest["candidate"],
            "baseline": manifest["baseline"],
            "protocol": manifest["protocol"],
            "reserved": bool(self.repo.rows(tx, "batch_uses", plan_id=pid)),
            "annotation_available": self.batch_data(tx, row["batch_id"])[0].get("provenance_json") is not None
            and row["state"] == "LOCKED",
            "execution_available": self.execution_enabled,
            "project_id": next(
                (r["project_id"] for r in self.repo.rows(tx, "project_links", plan_id=pid)), None
            ),
            "release_gate": "NOT_RUN",
        }

    def plans(self, tx):
        self.available()
        return [self.view(tx, p["plan_id"]) for p in self.repo.rows(tx, "plans")]

    def lock(self, tx, pid, expected_revision, candidates):
        row, manifest = self.data(tx, pid)
        require(row["state"] == "DRAFT" and row["revision"] == expected_revision, "PLAN_REVISION_CONFLICT")
        for frozen, current in zip((manifest["candidate"], manifest["baseline"]), candidates, strict=True):
            require(
                current["available"]
                and all(
                    frozen[k] == current[k]
                    for k in ("candidate_id", "encoder_fingerprint", "manifest_checksum", "search_version")
                ),
                "ENCODER_MISMATCH",
            )
        self.repo.update(
            tx,
            "plans",
            {"plan_id": pid},
            {"state": "LOCKED", "revision": row["revision"] + 1, "locked_at": now()},
        )
        self.annotations.store.audit(tx, "retrieval.plan.lock", pid, {"checksum": row["checksum"]})
        return self.view(tx, pid)

    def reserve(self, tx, pid):
        """C02 calls this in the same transaction as TEST project creation."""
        row, _ = self.data(tx, pid)
        require(row["state"] == "LOCKED", "PLAN_NOT_LOCKED")
        batch, manifest = self.batch_data(tx, row["batch_id"])
        if self.repo.rows(tx, "batch_uses", plan_id=pid):
            return self.view(tx, pid)
        require(not self.repo.rows(tx, "batch_uses", batch_id=row["batch_id"]), "TEST_BATCH_ALREADY_ASSIGNED")
        for key in manifest["material_keys"]:
            require(
                not self.repo.rows(tx, "material_uses", material_key=key), "TEST_MATERIAL_ALREADY_ASSIGNED"
            )
        stamp = now()
        self.repo.insert(
            tx, "batch_uses", {"batch_id": batch["batch_id"], "plan_id": pid, "created_at": stamp}
        )
        for key in manifest["material_keys"]:
            self.repo.insert(tx, "material_uses", {"material_key": key, "plan_id": pid, "created_at": stamp})
        self.annotations.store.audit(tx, "retrieval.plan.reserve", pid, {"batch_id": row["batch_id"]})
        return self.view(tx, pid)
