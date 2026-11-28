"""Merge only complete, same-source final capacity evidence; never infer passes."""

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

CASES = ("L1", "L2", "L3", "M1", "M2", "M3")
ROUTES = ("list_first", "list_next", "detail", "members_first", "members_next", "move", "accept", "cancel")
REPO = Path(__file__).resolve().parents[1]


def summarize(directory):
    rows, sources = [], []
    shared_fingerprints = None
    for case in CASES:
        path = directory / f"M1-B2-3-Scale-Final-{case}.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["phase"] == "final" and report["harness_valid"] and report["source_unchanged"]
        assert (
            report["passed"]
            and not report.get("preflight_only")
            and report.get("eligible_for_final_matrix", True)
        )
        assert len(report["cases"]) == 1 and set(report["matrix"]) == {case}
        record = report["cases"][0]
        assert record["case"] == case and record["status"] == "PASS"
        for process in (record["seed_process"], record["measurement_process"]):
            assert process["exit_code"] == 0 and process["stop_reason"] is None
            assert process["rss_sampled_peak_mib"] <= report["policy"]["rss_limit_mib"]
        result = record["measurement"]
        assert result["status"] == "PASS" and result["asset_user_unchanged"]
        assert result["original_reads"] == result["test_consumptions"] == 0
        assert result["restore_order_and_revision_verified"]
        assert result["list_page_cardinality_cursor_disjoint_union_verified"]
        assert set(result["routes"]) == set(ROUTES)
        configuration = record["seed"]["configuration"]
        checked_routes = {}
        for route in ROUTES:
            measurement = result["routes"][route]
            if route == "list_next" and configuration["albums"] <= 5:
                assert measurement["status"] == "NOT_APPLICABLE" and measurement["samples"] == 0
                checked_routes[route] = {"status": "NOT_APPLICABLE"}
                continue
            budget = 2000 if route in {"move", "accept", "cancel"} else 3000
            raw = measurement["raw_ms"]
            assert (
                measurement["status"] == "PASS"
                and measurement["samples"] == measurement["requested_samples"] == len(raw) == 100
            )
            assert measurement["p95_is_full_sample"] and not measurement["preflight_only"]
            assert sorted(raw)[94] == measurement["p95_ms"] <= budget
            assert measurement["budget_ms"] == budget
            checked_routes[route] = {
                "status": "PASS",
                "samples": 100,
                "p95_ms": measurement["p95_ms"],
                "budget_ms": budget,
            }
        for phase in ("backup", "restore"):
            assert result[phase]["samples"] == 1
            assert 0 <= result[phase]["elapsed_ms"] <= result[phase]["diagnostic_budget_ms"] == 120000
        if shared_fingerprints is None:
            shared_fingerprints = report["source_fingerprints"]
        assert shared_fingerprints == report["source_fingerprints"]
        sources.append(
            {
                "path": path.relative_to(REPO).as_posix(),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )
        rows.append(
            {
                "case": case,
                "configuration": configuration,
                "actual_seed_counts": record["seed"]["actual_seed_counts"],
                "seed_event_rows_sha256": record["seed"]["seed_event_rows_sha256"],
                "routes": checked_routes,
                "cold_read": result["cold_read"],
                "backup": result["backup"],
                "restore": result["restore"],
                "rss_sampled_tree_peak_mib": record["measurement_process"]["rss_sampled_peak_mib"],
                "rss_interpreter_end_after_gc_mib": result["rss_end_after_gc_mib"],
                "measurement_seconds": record["measurement_process"]["elapsed_seconds"],
                "status": "PASS",
            }
        )
    for relative, digest in shared_fingerprints.items():
        assert hashlib.sha256((REPO / relative).read_bytes()).hexdigest() == digest, relative
    return {
        "format_version": 1,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "passed": True,
        "synthetic_only": True,
        "scope": "manual-album metadata only; no original IO, image/model/GPU/browser or whole-product capacity claim",
        "memory_scope": "peak is sampled owned process-tree RSS sum; end is interpreter RSS after dispose/gc, not peak or a leak estimate",
        "cases": rows,
        "source_reports": sources,
        "source_fingerprints": shared_fingerprints,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, default=REPO / "docs/reports")
    parser.add_argument("--output", type=Path, default=REPO / "docs/reports/M1-B2-3-Scale-Final.json")
    args = parser.parse_args()
    result = summarize(args.directory.resolve())
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"passed": result["passed"], "cases": len(result["cases"]), "output": str(args.output)}))
