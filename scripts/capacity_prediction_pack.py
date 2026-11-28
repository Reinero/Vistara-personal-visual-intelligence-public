"""Compare a verified prediction generation with the original loose JSON."""

import argparse
import hashlib
import json
import random
import shutil
from contextlib import closing
from pathlib import Path
from time import perf_counter_ns

from pvi_core.kernel.tag_types import checked
from pvi_core.vision.adapters.prediction_pack import PredictionPack, build_pack
from scripts.capacity_artifact_bench import quantiles


def compare(source, target, shard_mib, rounds, include_json):
    paths = sorted(source.glob("*.json"))
    target.mkdir()
    generation = target / "generation-1"
    start = perf_counter_ns()
    report = build_pack(generation, paths, shard_mib * 1024**2)
    report["build_and_verify_s"] = (perf_counter_ns() - start) / 1e9
    restored = target / "restored"
    start = perf_counter_ns()
    shutil.copytree(generation, restored)
    times = {}
    with closing(PredictionPack(restored)) as pack:
        for path in paths:
            assert pack.read(path.stem) == path.read_bytes()
        report["copy_restore_verified"] = len(paths)
        report["copy_restore_and_verify_s"] = (perf_counter_ns() - start) / 1e9
        for size in (1, 32, 256):
            rng = random.Random(20261126 + size)
            queries = [rng.sample(paths, min(size, len(paths))) for _ in range(rounds)]
            for method in ("loose", "pack"):
                elapsed = []
                for batch in queries:
                    start = perf_counter_ns()
                    for path in batch:
                        if method == "pack":
                            raw = pack.read(path.stem)
                        else:
                            raw = path.read_bytes()
                        if include_json:
                            checked(raw, path.stem)
                        elif method == "loose" and hashlib.sha256(raw).hexdigest() != path.stem:
                            raise ValueError("Loose prediction checksum mismatch")
                    elapsed.append((perf_counter_ns() - start) / 1e6)
                times[f"{method}/{size}"] = {"quantiles_ms": quantiles(elapsed), "samples_ms": elapsed}
    with (restored / "00000000.zst").open("r+b") as stream:
        first_byte = stream.read(1)
        stream.seek(0)
        stream.write(bytes([first_byte[0] ^ 0xFF]))
    with closing(PredictionPack(restored)) as pack:
        digest = pack.index.execute(
            "SELECT logical_sha256 FROM frames WHERE shard=0 AND position=0"
        ).fetchone()[0]
        try:
            pack.read(digest)
        except ValueError as exc:
            report["restored_corruption_rejected"] = str(exc)
        else:
            raise ValueError("Corrupt frame was accepted")
    report["shard_mib"] = shard_mib
    report["json_validation"] = include_json
    report["random_warm"] = times
    (target / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--shard-mib", type=int, default=64)
    parser.add_argument("--rounds", type=int, default=200)
    parser.add_argument("--include-json", action="store_true")
    args = parser.parse_args()
    if args.rounds < 1 or args.shard_mib < 1 or args.target.resolve().is_relative_to(args.source.resolve()):
        parser.error("Use positive sizes and a new target outside the source")
    compare(args.source.resolve(), args.target.resolve(), args.shard_mib, args.rounds, args.include_json)
