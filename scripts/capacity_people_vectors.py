"""Shadow-export and independently restore the original people vectors."""

import argparse
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter

from pvi_core.people.vector_segments import VectorSegments, export_people_vectors


def verify_export(database, target):
    target.mkdir()
    generation, restored = target / "generation", target / "restored"
    started = perf_counter()
    stats = export_people_vectors(database, generation)
    stats["export_s"] = perf_counter() - started
    started = perf_counter()
    shutil.copytree(generation, restored)
    digest = hashlib.sha256()
    with closing(VectorSegments(restored)) as vectors:
        observed = vectors.verify()
        assert all(observed[k] == stats[k] for k in observed)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source:
            for identity, asset_id, box, expected in source.execute(
                "SELECT id,asset_id,box,feature FROM people_faces ORDER BY position"
            ):
                stored = vectors.index.execute(
                    "SELECT asset_id,box FROM observations WHERE id=?", (identity,)
                ).fetchone()
                assert stored == (asset_id, box)
                assert vectors.feature(identity) == expected
                digest.update(identity.encode("utf8") + b"\0" + expected)
    stats["ordered_feature_sha256"] = digest.hexdigest()
    stats["restore_verify_s"] = perf_counter() - started
    stats["byte_exact_restore"] = True
    if stats["observations"]:
        first = restored / "00000000.f32"
        with first.open("r+b") as stream:
            original = stream.read(1)[0]
            stream.seek(0)
            stream.write(bytes([original ^ 255]))
        with closing(VectorSegments(restored)) as corrupt:
            try:
                corrupt.verify()
            except ValueError as exc:
                stats["corruption_rejected"] = str(exc)
            else:
                raise ValueError("Corrupt vector segment was accepted")
    (target / "result.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    verify_export(args.database.resolve(), args.target.resolve())
