"""Administrator staging of a local source; daily registration stays in the UI.

Existing bundles with rankings are historical exposure, including split=test.
No labels/rankings are imported and no TEST reservation is made here.
"""

import argparse
import json
import os
from pathlib import Path

from filelock import FileLock

from pvi_core.bootstrap.container import build
from pvi_core.evaluation.annotation import digest
from pvi_core.evaluation.annotation_service import require
from pvi_core.platform.config import load_settings
from services.api.annotations import QueryData


def query_data(query):
    return QueryData(
        text=query["text"],
        language=query["language"],
        category=query.get("category", "OTHER"),
        intent_id=str(query["intent_id"]),
    ).model_dump()


def record_bundle_history(c, bundle):
    qrels = bundle.get("qrels", {})
    reviewed = bundle.get("query_reviewed", [])
    require(isinstance(qrels, dict) and isinstance(reviewed, list), "INVALID_HISTORY_BUNDLE")
    observed = {str(qid) for qid, labels in qrels.items() if labels != {}} | {str(qid) for qid in reviewed}
    known = {str(q["query_id"]) for q in bundle["queries"] if "query_id" in q}
    # Unknown attribution is exposure uncertainty, not evidence of freshness.
    unknown = bool(observed - known)
    queries = [
        query_data(q)
        for q in bundle["queries"]
        if "rankings" in bundle
        or unknown
        or str(q.get("query_id")) in observed
        or q.get("split", "development") != "test"
        or q.get("exposed") is True
    ]
    with c.store.write() as tx:
        c.sealed_access.g.record_historical(tx, queries, "historical-bundle:" + digest(bundle))


def stage(c, bundle, source_project_id, name):
    queries = [query_data(q) for q in bundle["queries"] if q.get("split") == "test"]
    require(bool(queries), "EMPTY_TEST_SOURCE")
    with c.store.read() as tx:
        c.sealed_access.g.check_development_history(tx, queries)
        grouping = c.evaluation.grouping(tx, source_project_id)
        require(grouping["confirmed"], "CLUSTER_INCOMPLETE")
        require(
            {a["asset_id"] for a in bundle["assets"]}
            == {a["asset_id"] for a in c.annotations.pool(tx, source_project_id)},
            "INVALID_POOL",
        )
    source = {
        "name": name,
        "source_project_id": source_project_id,
        "queries": queries,
        "history_reviewed": True,
        "bundle_checksum": digest(bundle),
    }
    return {**source, "version": digest(source)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--history-bundle", type=Path, action="append", default=[])
    parser.add_argument("--source-project", required=True)
    parser.add_argument("--source-id", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--history-reviewed", action="store_true", required=True)
    args = parser.parse_args()
    settings = load_settings(args.config)
    with (
        FileLock(str(settings.data_dir / "app.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "worker.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "model-gpu.lock"), timeout=0),
    ):
        c = build(settings)
        try:
            bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
            for path in args.history_bundle:
                record_bundle_history(c, json.loads(path.read_text(encoding="utf-8")))
            record_bundle_history(c, bundle)
            source = stage(c, bundle, args.source_project, args.name)
            path = settings.data_dir / "config" / "retrieval-sources.json"
            sources = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            require(args.source_id not in sources or sources[args.source_id] == source, "SOURCE_CHANGED")
            sources[args.source_id] = source
            temporary = path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(sources, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            print(
                json.dumps(
                    {
                        "source_id": args.source_id,
                        "query_count": len(source["queries"]),
                        "status": "STAGED_RESTART_APP",
                        "reservations_created": 0,
                    }
                )
            )
        finally:
            c.store.engine.dispose()


if __name__ == "__main__":
    main()
