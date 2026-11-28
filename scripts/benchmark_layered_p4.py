"""Independent P4 metadata evidence; never rewrites historical B3c reports."""

import hashlib
import json
import platform
import subprocess
import time
from pathlib import Path

from benchmark_browse_b3c import measure

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs/reports/Layered-P4-Metadata-Performance.json"
COUNTS = (0, 1, 21, 100, 201, 1000, 10000)


def main():
    paths = (
        "scripts/benchmark_layered_p4.py",
        "scripts/benchmark_browse_b3c.py",
        "tests/test_manual_album_capacity.py",
        "pvi_core/workflows/navigation.py",
        "pvi_core/assets/adapters/browse.py",
        "pvi_core/collections/manual_service.py",
        "pvi_core/workflows/collections.py",
        "pvi_core/workflows/tag_projection.py",
        "pvi_core/assets/application/renditions.py",
        "pvi_core/assets/adapters/renditions.py",
        "services/api/navigation.py",
        "docs/plans/Layered_Browsing_P0_P4_Executable_Spec.md",
        "docs/reports/Layered-P4-Benchmark-Plan.json",
    )
    report = {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "source_sha256": {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in paths},
        "started_at_unix": time.time(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "counts": list(COUNTS),
        "samples_per_route": 100,
        "expected_total_samples": len(COUNTS) * 3 * 2 * 100,
        "budget_ms": 3000,
        "scope": (
            "ASGI navigation OPEN metadata, catalog/manual/smart, idle and separate-store actual scan worker. "
            "0 assets measures expected 409 rejection, all other counts expect 200 and exact count. "
            "No original decode, browser, GPU or same-store invalidation-capacity claim. "
            "Small busy windows require recorded scan overlap, not completion inside every short window."
        ),
        "cases": [],
        "validation": {"status": "RUNNING"},
    }

    def save():
        OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    save()
    try:
        for count in COUNTS:
            result = measure(count)
            for route in result["routes"]:
                route["measurement_kind"] = "empty_rejection" if count == 0 else "successful_navigation"
                route["gate_passed"] = (
                    route["passed"]
                    and len(route["samples_ms"]) == 100
                    and not route["background_errors"]
                    and (route["load"] == "idle" or route["background_overlap"])
                )
            report["cases"].append(result)
            save()
            print(count, [(r["load"], r["origin"], round(r["p95_ms"], 2), r["gate_passed"]) for r in result["routes"]], flush=True)
    except Exception as exc:
        report["validation"] = {"status": "INCOMPLETE", "error_type": type(exc).__name__, "error": str(exc)}
        save()
        raise
    changed = [p for p, sha in report["source_sha256"].items() if hashlib.sha256((ROOT / p).read_bytes()).hexdigest() != sha]
    passed = not changed and all(r["gate_passed"] for c in report["cases"] for r in c["routes"])
    report["finished_at_unix"] = time.time()
    report["validation"] = {
        "status": "PASS_METADATA_SCOPE" if passed else "FAIL_METADATA_GATE",
        "source_unchanged": not changed,
        "changed_sources": changed,
        "sample_count": sum(len(r["samples_ms"]) for c in report["cases"] for r in c["routes"]),
        "product_capabilities_enabled": False,
    }
    save()
    if not passed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
