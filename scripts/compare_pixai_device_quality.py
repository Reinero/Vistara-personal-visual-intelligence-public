"""Compare PixAI v3 artifacts and projected labels against the frozen N1 v1 limits."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np

from pvi_core.kernel.execution_recipes import validate_recipe
from pvi_core.kernel.model_inputs import validate_evidence
from pvi_core.kernel.tag_types import checked, checksum
from pvi_core.taxonomy.governance import TagGovernance
from pvi_core.vision.tagging import content_identity, file_hash
from scripts.benchmark_b3d_service import BUDGET, resources
from scripts.probe_pixai_device_quality import LEGACY_POST_COLLECTION_ERROR, N1_GPU_LIMIT_MIB
from scripts.tagger_probe_support import atomic_report, check


def load_run(directory, policy):
    report_path = directory / "quality-run.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    independently_measured = resources(directory, "pixai", gpu_limit_mib=N1_GPU_LIMIT_MIB)
    # Earlier collectors inherited the B3d peak cap. Allow re-evaluation only
    # when complete evidence exists and this excess is independently observed.
    legacy_resource_check = (
        report.get("error") == LEGACY_POST_COLLECTION_ERROR
        and independently_measured["gpu_peak_mib"] > BUDGET["gpu_mib"]
    )
    check(
        (report["status"] == "COLLECTED" or legacy_resource_check) and report["policy"] == policy,
        "Run did not complete",
    )
    cleanup = json.loads((directory / "cleanup.json").read_text(encoding="utf-8"))
    profile = report["profile"]
    fp = profile["fingerprint"]
    execution = report["prediction"]["device_execution"]
    current = execution["current"]
    check(
        report["prediction"]["state"] == "SUCCEEDED"
        and execution["policy"] == policy
        and not current["fallback_reason"]
        and report["publication"]["verified_reference_count"] == 24
        and independently_measured["pass"]
        and report["background_gpu_mib"] <= 2048
        and cleanup["state"] == "STOPPED"
        and cleanup["sampler_exit"] == 0
        and len(report["inference_seconds"]) == 24
        and max(report["inference_seconds"]) <= 30
        and report["prediction_and_publication_seconds"] <= 720,
        "Run did not meet the frozen device, publication or resource gate",
    )
    report.update(collection_status=report["status"], resources=independently_measured)
    expected = ("cpu", "float32") if policy == "CPU_ONLY" else ("cuda:0", "bfloat16")
    database = directory / "data/db/pvi.sqlite3"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        check(not db.execute("PRAGMA foreign_key_check").fetchall(), "Foreign key integrity failed")
        manifest = checked(
            *db.execute(
                "SELECT manifest_json,checksum FROM tagger_manifests WHERE fingerprint=?", (fp,)
            ).fetchone()
        )
        vocabulary = checked(
            *db.execute(
                "SELECT data_json,checksum FROM tag_vocabularies WHERE version=?",
                (profile["vocabulary_version"],),
            ).fetchone()
        )
        check(
            checksum(content_identity(manifest)) == fp
            and vocabulary["label_manifest_hash"] == manifest["labels"]["sha256"]
        )
        outputs = {}
        recipes = {}
        for asset, pid, digest, device in report["references"]:
            ref, stamp, rid = db.execute(
                "SELECT output_ref,created_at,execution_recipe_id FROM tag_prediction_artifacts "
                "WHERE asset_id=? AND prediction_id=? AND checksum=? AND fingerprint=?",
                (asset, pid, digest, fp),
            ).fetchone()
            path = (directory / "data" / ref).resolve()
            check(path.is_relative_to(directory / "data/tag-predictions") and file_hash(path) == digest)
            output = checked(path.read_text(encoding="utf-8"), digest)
            check(output["format_version"] == 3 and output["execution_recipe_id"] == rid)
            check(
                output["fingerprint"] == fp and output["label_manifest_hash"] == manifest["labels"]["sha256"]
            )
            if rid not in recipes:
                recipe_json = db.execute(
                    "SELECT recipe_json FROM tag_execution_recipes WHERE execution_recipe_id=?", (rid,)
                ).fetchone()[0]
                recipes[rid] = checked(recipe_json, rid)
            recipe = recipes[rid]
            check(
                validate_recipe(recipe, fp) == rid == current["active_recipe_id"]
                and (recipe["device"], recipe["dtype"]) == expected
                and device == expected[0]
                and recipe["placement"] == policy,
                "Actual output recipe does not match the explicit device plan",
            )
            sha = output["asset_sha256"]
            check(sha not in outputs and len(output["scores"]) == manifest["output_dimension"])
            validate_evidence(output["input_provenance"], sha, fp, manifest)
            outputs[sha] = (output, {"prediction_id": pid, "created_at": stamp}, digest)
    check(len(recipes) == 1 and len(outputs) == 24, "Unexpected recipe or coverage")
    for name, sample in report["samples"].items():
        check(file_hash(directory / "samples" / name) == sample["sha256"], "Fixture SHA mismatch")
    check(set(outputs) == {row["sha256"] for row in report["samples"].values()})
    return report, manifest, vocabulary, outputs, recipes


def statistics(errors):
    p50, p90, p95, p99 = np.quantile(errors, (0.50, 0.90, 0.95, 0.99), method="linear")
    return dict(
        mean=float(errors.mean()),
        max=float(errors.max()),
        p50=float(p50),
        p90=float(p90),
        p95=float(p95),
        p99=float(p99),
        count=int(errors.size),
    )


def projected(manifest, profile, vocab, policy, records):
    frozen = {
        "profile": profile | {"policy": policy, "checksum": checksum(policy)},
        "model": manifest,
        "vocabulary": vocab,
        "assets": [{"asset_id": sha} for sha in records],
        "concepts": [],
        "corrections": [],
        "prediction_revision": 0,
    }
    return TagGovernance.compile(
        frozen, {sha: (row, raw["scores"]) for sha, (raw, row, _) in records.items()}
    )["assets"]


def compare_labels(manifest, profile, vocab, policy, cpu, gpu):
    labels = {label["label_id"]: (index, label) for index, label in enumerate(manifest["label_data"])}
    cpu_rows, gpu_rows = (projected(manifest, profile, vocab, policy, run) for run in (cpu, gpu))
    grouped_labels = set().union(*policy["mutual_exclusions"])
    images = {}
    total_union = total_intersection = 0
    unexplained = 0
    for sha, cpu_row in cpu_rows.items():
        gpu_row = gpu_rows[sha]
        cpu_ids, gpu_ids = ({r["label_id"] for r in row["predicted"]} for row in (cpu_row, gpu_row))
        scores = [run[sha][0]["scores"] for run in (cpu, gpu)]
        intersection, union = len(cpu_ids & gpu_ids), len(cpu_ids | gpu_ids)
        row = images[sha] = {
            "intersection": intersection,
            "union": union,
            "jaccard": intersection / union if union else 1.0,
            "cpu_conflicts": cpu_row["conflict_raw"],
            "gpu_conflicts": gpu_row["conflict_raw"],
            "flips": [],
        }
        for name, values, selected in zip(("cpu", "gpu"), scores, (cpu_ids, gpu_ids), strict=True):
            row[f"{name}_excluded"] = sorted(
                lid
                for lid in grouped_labels - selected
                if labels[lid][1]["category"] in policy["enabled_categories"]
                and values[labels[lid][0]] >= policy["thresholds"][labels[lid][1]["category"]]
            )
        total_union += union
        total_intersection += intersection
        for lid in sorted(cpu_ids ^ gpu_ids):
            i, label = labels[lid]
            threshold = policy["thresholds"][label["category"]]
            cpu_score, gpu_score = (values[i] for values in scores)
            distances = [cpu_score - threshold, gpu_score - threshold]
            crosses = (cpu_score >= threshold) != (gpu_score >= threshold)
            near = crosses and max(map(abs, distances)) <= 0.025
            guards = []
            if not crosses:
                for group in policy["mutual_exclusions"]:
                    if lid not in group:
                        continue
                    eligible = []
                    for values in scores:
                        active = [
                            member
                            for member in group
                            if values[labels[member][0]]
                            >= policy["thresholds"][labels[member][1]["category"]]
                        ]
                        eligible.append(
                            sorted(active, key=lambda member: (-values[labels[member][0]], member))
                        )
                    for member in set(eligible[0][:2]) ^ set(eligible[1][:2]):
                        j, other = labels[member]
                        cutoff = policy["thresholds"][other["category"]]
                        if (scores[0][j] >= cutoff) != (scores[1][j] >= cutoff) and max(
                            abs(values[j] - cutoff) for values in scores
                        ) <= 0.025:
                            guards.append({"near_threshold_competitor": member})
                    for values, active in zip(scores, eligible, strict=True):
                        if len(active) > 1:
                            first, second = active[:2]
                            gap = values[labels[first][0]] - values[labels[second][0]]
                            if abs(gap - policy["margin"]) <= 0.025:
                                guards.append({"first": first, "second": second, "margin_gap": gap})
            unexplained += not (near or guards)
            row["flips"].append(
                {
                    "label_id": lid,
                    "label": label["name"],
                    "category": label["category"],
                    "cpu_selected": lid in cpu_ids,
                    "gpu_selected": lid in gpu_ids,
                    "threshold": threshold,
                    "cpu_score": cpu_score,
                    "gpu_score": gpu_score,
                    "signed_threshold_distances": distances,
                    "near_threshold": near,
                    "exclusion_evidence": guards,
                }
            )
    jaccard = total_intersection / total_union if total_union else 1.0
    return {
        "policy_sha256": checksum(policy),
        "jaccard": jaccard,
        "union": total_union,
        "unexplained_flips": unexplained,
        "images": images,
        "pass": jaccard >= 0.90
        and all(row["jaccard"] >= 0.80 for row in images.values())
        and not unexplained,
    }


def compare(cpu_dir, gpu_dir, criteria):
    cr, cm, cv, cpu, cp = load_run(cpu_dir, "CPU_ONLY")
    gr, gm, gv, gpu, gp = load_run(gpu_dir, "GPU_ONLY")
    check(cr["criteria_sha256"] == gr["criteria_sha256"] == file_hash(criteria))
    check(cm == gm and cv == gv and cr["manifest_sha256"] == gr["manifest_sha256"])
    check(cr["samples"] == gr["samples"] and set(cpu) == set(gpu) and not (cp.keys() & gp.keys()))
    check(cm["output_dimension"] == 30877)
    profile = cr["profile"]
    policy = profile["policy"]
    check(policy == gr["profile"]["policy"] and profile["checksum"] == gr["profile"]["checksum"])
    check(policy["thresholds"] == cm["default_thresholds"] and not policy["mutual_exclusions"])
    check(policy["margin"] == 0.05 and not cv["mappings"])
    names = {row["sha256"]: name for name, row in cr["samples"].items()}
    order = sorted(cpu, key=names.__getitem__)
    for sha in order:
        check(cpu[sha][0]["input_provenance"] == gpu[sha][0]["input_provenance"], "P5 evidence differs")
    differences = np.abs(
        np.array([cpu[sha][0]["scores"] for sha in order])
        - np.array([gpu[sha][0]["scores"] for sha in order])
    )
    check(np.all(np.isfinite(differences)))
    labels = cm["label_data"]
    overall = statistics(differences)
    per_image = {sha: statistics(row) for sha, row in zip(order, differences, strict=True)}
    per_category = {
        category: statistics(differences[:, [label["category"] == category for label in labels]])
        for category in sorted(policy["thresholds"])
    }
    ratings = [label["label_id"] for label in labels if label["category"] == "rating"]
    check(len(ratings) > 1, "Expected multiple rating labels")
    exclusive = policy | {"mutual_exclusions": [ratings]}
    profile_results = {
        name: compare_labels(cm, profile, cv, selected, cpu, gpu)
        for name, selected in (("b3d", policy), ("rating_exclusive", exclusive))
    }
    numeric = (
        overall["mean"] <= 0.0015
        and overall["p99"] <= 0.010
        and overall["max"] <= 0.040
        and all(result["p99"] <= 0.015 for result in (*per_image.values(), *per_category.values()))
    )
    return {
        "status": "PASS_LOCAL"
        if numeric and all(row["pass"] for row in profile_results.values())
        else "FAIL",
        "criteria_sha256": cr["criteria_sha256"],
        "manifest_sha256": cr["manifest_sha256"],
        "fingerprint": profile["fingerprint"],
        "label_sha256": cm["labels"]["sha256"],
        "recipes": cp | gp,
        "run_hashes": {
            "cpu": file_hash(cpu_dir / "quality-run.json"),
            "gpu": file_hash(gpu_dir / "quality-run.json"),
        },
        "runs": {
            name: {
                "directory": directory.name,
                "collector_status": run["collection_status"],
                "collector_error": run.get("error"),
                "publication": run["publication"],
                "prediction_seconds": run["prediction_seconds"],
                "end_to_end_seconds": run["prediction_and_publication_seconds"],
                "max_inference_seconds": max(run["inference_seconds"]),
                "resources": run["resources"],
            }
            for name, directory, run in (("cpu", cpu_dir, cr), ("gpu", gpu_dir, gr))
        },
        "numeric_pass": numeric,
        "overall_absolute_error": overall,
        "per_category_absolute_error": per_category,
        "images": {
            sha: {
                "file": names[sha],
                "absolute_error": per_image[sha],
                "input_evidence": cpu[sha][0]["input_provenance"],
                "cpu_artifact_sha256": cpu[sha][2],
                "gpu_artifact_sha256": gpu[sha][2],
            }
            for sha in order
        },
        "profiles": profile_results,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("cpu", "gpu", "criteria", "output"):
        parser.add_argument(f"--{argument}", type=Path, required=True)
    args = parser.parse_args()
    result = compare(args.cpu.resolve(), args.gpu.resolve(), args.criteria.resolve())
    atomic_report(args.output, result)
    raise SystemExit(0 if result["status"] == "PASS_LOCAL" else 1)
