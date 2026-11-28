"""Strict offline M0 annotation interchange; no guessed judgments."""

import hashlib
import json


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def validate_submission(package, submission):
    if submission.get("package_id") != package["package_id"]:
        raise ValueError("Annotation package mismatch")
    assets = {a["asset_id"] for a in package["assets"]}
    queries = {q["query_id"] for q in package["queries"]}
    qrels = submission.get("qrels", {})
    reviewed = submission.get("query_reviewed", [])
    if not set(qrels) <= queries or not set(reviewed) <= queries:
        raise ValueError("Unknown query")
    judged = skipped = 0
    for qid, rows in qrels.items():
        if not isinstance(rows, dict) or not set(rows) <= assets:
            raise ValueError("Unknown asset")
        for value in rows.values():
            if value == "SKIP":
                skipped += 1
            elif type(value) is int and value in {0, 1, 2}:
                judged += 1
            else:
                raise ValueError("Grades must be 0/1/2 or SKIP")
        if rows and qid not in reviewed:
            raise ValueError("Query must be reviewed before judging")
    clusters = submission.get("clusters", {})
    if set(clusters) != assets or any(not isinstance(v, str) or not v.strip() for v in clusters.values()):
        raise ValueError("Every asset needs a nonempty cluster ID")
    total = len(assets) * len(queries)
    return {
        "judged": judged,
        "skipped": skipped,
        "unjudged": total - judged - skipped,
        "queries_reviewed": len(set(reviewed)),
        "total_queries": len(queries),
        "clusters_reviewed": submission.get("clusters_reviewed") is True,
        "relevance_complete": judged == total and set(reviewed) == queries,
        "release_gate": "NOT_RUN",
        "note": "No metrics computed; unjudged/SKIP never treated as 0",
    }


def evaluate_development(package, submission, bundle):
    from pvi_core.evaluation.retrieval import evaluate

    if package["split"] != "development":
        raise ValueError("Sealed test evaluation requires a locked plan; this command is development-only")
    status = validate_submission(package, submission)
    if not status["relevance_complete"] or not status["clusters_reviewed"]:
        raise ValueError("Complete pool judgments and cluster review before evaluating")
    if bundle["dataset_version"] != package["dataset_version"]:
        raise ValueError("Dataset version mismatch")
    if {a["asset_id"] for a in bundle["assets"]} != {a["asset_id"] for a in package["assets"]}:
        raise ValueError("Ranking pool mismatch")
    queries = {q["query_id"]: q["text"] for q in bundle["queries"]}
    if any(queries.get(q["query_id"]) != q["text"] for q in package["queries"]):
        raise ValueError("Query text mismatch; regenerate rankings")
    return {
        "purpose": "DEVELOPMENT_ONLY",
        "release_gate": "NOT_RUN",
        "package_id": package["package_id"],
        "submission_hash": digest(submission),
        "bundle_hash": digest(bundle),
        "models": {
            name: evaluate(rankings, submission["qrels"]) for name, rankings in bundle["rankings"].items()
        },
    }
