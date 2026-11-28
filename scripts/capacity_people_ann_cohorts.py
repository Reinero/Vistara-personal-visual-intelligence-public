"""Summarize candidate recall using the authorized trial's existing anonymous cohorts."""

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np

from pvi_core.people.ann import THRESHOLD
from scripts.capacity_people_ann_replay import query_ids


def compare(trial, evidence):
    fresh = json.loads((trial / "rev2/features-ccip/detections.json").read_bytes())["rows"]
    golden = json.loads((trial / "ccip/detections.json").read_bytes())["rows"]
    if [item["id"] for item in fresh] != [item["id"] for item in golden]:
        raise ValueError("Detection order differs from the archived matrix")
    split = {item["id"]: item for item in json.loads((trial / "host/split.json").read_bytes())}
    families = Counter(item["family"] for item in split.values())
    multiplicity = Counter(item["image"] for item in fresh)
    distances = np.load(trial / "ccip/distances.npy", allow_pickle=False)
    result = json.loads(evidence.read_bytes())
    count = len(fresh)
    assert distances.shape == (count, count)
    assert result["count"] == len(result["samples"]) == count
    assert result["oracle"] == "recorded model distance matrix"
    positives = distances <= THRESHOLD
    np.fill_diagonal(positives, False)
    degrees = positives.sum(axis=1)
    cohorts = {name: [] for name in (
        "holdout", "calibration", "multiple_observations", "near_duplicate_family",
        "degree_at_least_eight", "no_threshold_neighbors",
    )}
    for index, sample in zip(query_ids(count, count), result["samples"], strict=True):
        assert sample["threshold_total"] == degrees[index]
        image = fresh[index]["image"]
        entry = split[image]
        cohorts[entry["partition"]].append(sample)
        if multiplicity[image] > 1:
            cohorts["multiple_observations"].append(sample)
        if families[entry["family"]] > 1:
            cohorts["near_duplicate_family"].append(sample)
        if degrees[index] >= 8:
            cohorts["degree_at_least_eight"].append(sample)
        if degrees[index] == 0:
            cohorts["no_threshold_neighbors"].append(sample)
    summary = {}
    for name, samples in cohorts.items():
        neighbors = sum(row["threshold_total"] for row in samples)
        enclosed = sum(row["threshold_hits"] for row in samples)
        top_hits = sum(row["top_hits"] for row in samples)
        summary[name] = {
            "queries": len(samples), "top10_hits": top_hits, "top10_total": len(samples) * 10,
            "threshold_hits": enclosed, "threshold_total": neighbors,
            "threshold_micro_recall": enclosed / neighbors if neighbors else None,
            "threshold_false_positive": sum(row["threshold_false_positive"] for row in samples),
        }
    return {"observations": count, "threshold": THRESHOLD, "cohorts": summary,
            "unlabelled_axes": ["cross_artist_identity", "costume_change"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = compare(args.trial, args.evidence)
    with args.output.open("x", encoding="utf8") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
