"""Generate a seeded 768-D FP32 capacity fixture in bounded batches."""

import argparse
import json
import shutil
from pathlib import Path

import numpy as np


def generate(folder, count, seed):
    folder.mkdir(parents=True)
    size = count * 768 * 4
    # Raw corpus plus one full-precision serialized index and a free-space reserve.
    needed = 2 * size + 10 * 1024**3
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise ValueError(f"Insufficient disk: {free} B free, {needed} B required")
    rng = np.random.default_rng(seed)
    path = folder / "vectors.npy"
    vectors = np.lib.format.open_memmap(path, mode="w+", dtype="<f4", shape=(count, 768))
    offset = 0
    while offset < count:
        # Small clusters, dense clusters, boundary vectors and isolated noise.
        for width, noise in ((12, 0.12), (24, 0.31), (80, 0.16), (12, 1.0)):
            members = min(width, count - offset)
            if not members:
                break
            values = rng.standard_normal((members, 768), dtype=np.float32)
            if noise < 1:
                values *= noise
                values += rng.standard_normal(768, dtype=np.float32)
            vectors[offset : offset + members] = values
            offset += members
    vectors.flush()
    del vectors
    (folder / "fixture.json").write_text(
        json.dumps(
            dict(
                count=count,
                dimension=768,
                seed=seed,
                bytes=path.stat().st_size,
                required_free_bytes=needed,
                start_free_bytes=free,
            )
        )
        + "\n",
        encoding="utf8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--instances", type=int, default=2_000_000)
    parser.add_argument("--seed", type=int, default=20261126)
    args = parser.parse_args()
    if args.instances < 1:
        parser.error("--instances must be positive")
    generate(args.folder, args.instances, args.seed)
