"""Rehearse the production people index on authorized feature arrays in a fresh fixture."""

import argparse
import json
from pathlib import Path
from time import perf_counter

import numpy as np
from sqlalchemy import text

from pvi_core.bootstrap.container import build
from pvi_core.people.ann import IVF_PROBES, THRESHOLD, PeopleCandidates, build_candidates
from pvi_core.platform.config import load_settings
from scripts.capacity_catalog_bench import asset_id, fixture


def seed_and_build(c, vectors, count):
    for start in range(0, count, 1024):
        rows = [
            {"p": i, "id": asset_id(i + 1) + "-1", "a": asset_id(i + 1), "feature": vectors[i].tobytes()}
            for i in range(start, min(count, start + 1024))
        ]
        with c.store.write() as tx:
            tx.connection.execute(text("INSERT INTO people_scans VALUES(:a,'synthetic-ann')"), rows)
            tx.connection.execute(
                text("INSERT INTO people_faces VALUES(:p,:id,:a,'[0,0,1,1]',X'01',:feature)"), rows
            )
    start = perf_counter()
    build_candidates(c.store, c.settings.data_dir)
    return perf_counter() - start


def query_ids(count, queries):
    return np.random.default_rng(20261126).choice(count, min(queries, count), replace=False)


def oracle_row(expected, query):
    gold = expected(query)
    gold[query] = np.inf
    return np.argsort(gold, kind="stable")[:10].tolist(), np.flatnonzero(gold <= THRESHOLD).tolist()


def replay(folder, vectors, count, queries, reference, reuse=None, probes=IVF_PROBES, ledger=None):
    if existing := reuse or ledger:
        folder.mkdir()
        settings = load_settings(existing / "local.toml")
    else:
        settings, _ = fixture(folder, count, 48879)
    c = build(settings)
    try:
        build_seconds = None
        if ledger:
            start = perf_counter()
            with c.store.read() as tx:
                if tx.connection.execute(text("SELECT count(*) FROM people_faces")).scalar_one() != count:
                    raise ValueError("Ledger differs from the requested observation count")
            build_candidates(c.store, c.settings.data_dir)
            build_seconds = perf_counter() - start
        elif not reuse:
            build_seconds = seed_and_build(c, vectors, count)
        with c.store.read() as tx:
            indexed_count = tx.connection.execute(
                text("SELECT json_extract(value,'$.count') FROM app_state WHERE name='people_ann_active'")
            ).scalar_one()
        if indexed_count != count:
            raise ValueError("Fixture generation and oracle have different observation counts")
        reader = PeopleCandidates(settings.data_dir, probes=probes)
        samples = []
        for query in query_ids(count, queries):
            before = perf_counter()
            with c.store.read() as tx:
                result = reader.search(tx, asset_id(int(query) + 1) + "-1", 96)
            elapsed = perf_counter() - before
            nearest, relevant = map(set, reference(query))
            found = {int(row["face_id"][-14:-2], 16) - 1 for row in result["items"]}
            retrieved = {int(row["face_id"][-14:-2], 16) - 1 for row in result["nearest"][:10]}
            samples.append(
                dict(
                    seconds=elapsed,
                    top_hits=len(retrieved & nearest),
                    threshold_hits=len(found & relevant),
                    threshold_total=len(relevant),
                    threshold_false_positive=len(found - relevant),
                    mode=result["candidate_mode"],
                    truncated=result["truncated"],
                )
            )
        positives = sum(t["threshold_total"] for t in samples)
        return {
            "count": indexed_count,
            "build_seconds": build_seconds,
            "ivf_probes_requested": probes,
            "top10_recall": sum(t["top_hits"] for t in samples) / (len(samples) * 10),
            "threshold_micro_recall": sum(t["threshold_hits"] for t in samples) / positives
            if positives
            else None,
            "samples": samples,
        }
    finally:
        c.store.engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("vectors", type=Path)
    parser.add_argument("--gold", type=Path, help="Existing pinned model distance matrix")
    parser.add_argument("--count", type=int)
    parser.add_argument("--queries", type=int, default=32)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--reuse-generation", type=Path, help="Read an existing completed fixture generation")
    inputs.add_argument(
        "--build-from-ledger", type=Path, help="Build from an existing fully seeded offline fixture"
    )
    parser.add_argument("--ivf-probes", type=int, choices=(64, 128, 192, 256), default=IVF_PROBES)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--oracle-only", action="store_true", help="Generate the exact reference in a separate process"
    )
    modes.add_argument(
        "--oracle-from", type=Path, help="Reuse a matching separately generated exact reference"
    )
    args = parser.parse_args()
    vectors = np.load(args.vectors, mmap_mode="r", allow_pickle=False)
    count = len(vectors) if args.count is None else args.count
    if vectors.dtype != np.float32 or vectors.ndim != 2 or vectors.shape[1] != 768:
        parser.error("Expected a FP32 768-dimensional feature array")
    if not 42 <= count <= len(vectors) or args.queries < 1:
        parser.error("Use at least 42 available features and one query")
    if args.gold is not None:
        gold = np.load(args.gold, mmap_mode="r", allow_pickle=False)
        if gold.shape != (len(vectors), len(vectors)):
            parser.error("Gold distances differ from feature order")

        def expected(i):
            return gold[i, :count].copy()
    else:
        # Bound exact oracle allocation to one feature block at a time.
        from pvi_core.people.ann import _distance, _units

        def expected(i):
            query = _units(np, [vectors[i].tobytes()])
            distances = np.empty(count, dtype=np.float32)
            for start in range(0, count, 4096):
                block = vectors[start : min(count, start + 4096)]
                values = _units(np, [block.tobytes()])
                distances[start : start + len(block)] = _distance(np, query, values)[0]
            return distances

    stat = args.vectors.stat()
    source = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "count": count, "queries": args.queries}
    if args.oracle_only:
        args.target.mkdir()
        truth = {str(query): oracle_row(expected, query) for query in query_ids(count, args.queries)}
        (args.target / "oracle.json").write_text(
            json.dumps({"source": source, "truth": truth}), encoding="utf8"
        )
        raise SystemExit(0)
    if args.oracle_from:
        oracle = json.loads(args.oracle_from.read_bytes())
        if oracle["source"] != source:
            parser.error("Separate oracle does not match the requested vector file and query plan")

        def reference(query):
            return oracle["truth"][str(query)]
    else:

        def reference(query):
            return oracle_row(expected, query)

    output = replay(
        args.target.resolve(),
        vectors,
        count,
        args.queries,
        reference,
        args.reuse_generation,
        args.ivf_probes,
        args.build_from_ledger,
    )
    output["oracle"] = "recorded model distance matrix" if args.gold else "exact blockwise metric"
    output["oracle_separate_process"] = bool(args.oracle_from)
    (args.target / "result.json").write_text(json.dumps(output, indent=2) + "\n", encoding="utf8")
    print({k: v for k, v in output.items() if k != "samples"})
