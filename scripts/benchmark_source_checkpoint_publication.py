"""Measure a whole unchanged-input publication, starting from a verified backup."""

import argparse
import json
import threading
from pathlib import Path
from time import perf_counter

from pvi_core.bootstrap.container import build
from pvi_core.platform.adapters.maintenance import restore
from pvi_core.platform.config import Settings
from services.worker.main import run_worker


def measure(archive, trial):
    trial.mkdir()
    data = trial / "data"
    restore(archive, data)
    c = build(Settings(data_dir=data, modules={"taxonomy": True, "vision_tagger": True}), initialize=True)
    wal = Path(str(c.store.path) + "-wal")
    stop = threading.Event()
    peak_wal = peak_staging = peak_combined = samples = 0

    def sample():
        nonlocal peak_wal, peak_staging, peak_combined, samples
        while True:
            wal_size = file_size(wal)
            staging = sum(file_size(f) for f in (data / "staging").rglob("*") if f.is_file())
            peak_wal = max(peak_wal, wal_size)
            peak_staging = max(peak_staging, staging)
            peak_combined = max(peak_combined, wal_size + staging)
            samples += 1
            if stop.wait(0.03):
                return

    try:
        with c.store.engine.connect() as conn:
            if conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").one()[0]:
                raise RuntimeError("Unable to reset the isolated WAL")
        thread = threading.Thread(target=sample)
        thread.start()
        start = perf_counter()
        try:
            with c.store.write() as tx:
                sid = c.tags.sources.pointer(tx)["source_set_id"]
                job = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid, activate=False))
            run_worker(c, once=True)
            with c.store.read() as tx:
                status = c.jobs.get(tx, job["job_id"])
            elapsed = perf_counter() - start
        finally:
            stop.set()
            thread.join()
        result = dict(
            state=status["state"],
            error=status.get("error"),
            checkpoint=status["checkpoint"],
            seconds=elapsed,
            wal_bytes=peak_wal,
            staging_bytes=peak_staging,
            simultaneous_bytes=peak_combined,
            samples=samples,
        )
        (trial / "result.json").write_text(json.dumps(result, indent=2), encoding="utf8")
        if status["state"] != "SUCCEEDED":
            raise RuntimeError(f"Publication ended in {status['state']}")
        return result
    finally:
        c.store.engine.dispose()


def file_size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("trial", type=Path)
    args = parser.parse_args()
    print(measure(args.archive.resolve(), args.trial.resolve()))
