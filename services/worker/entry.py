import hashlib
import os
import sys
import threading
from pathlib import Path

import psutil

from pvi_core.bootstrap.container import build
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.config import Settings
from services.worker.main import run_worker


def main():
    settings = Settings.model_validate_json(Path(sys.argv[1]).read_text(encoding="utf-8"))
    epoch = sys.argv[2]
    if os.name == "nt":
        process = psutil.Process()
        try:
            process.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            process.ionice(psutil.IOPRIO_LOW)
        except psutil.AccessDenied:
            pass
    c = build(settings)
    stop = threading.Event()
    identity = uid()
    config_hash = hashlib.sha256(settings.model_dump_json().encode()).hexdigest()
    parent_pid = int(sys.argv[3]) if len(sys.argv) > 3 else os.getppid()
    parent_created = float(sys.argv[4]) if len(sys.argv) > 4 else psutil.Process(parent_pid).create_time()

    def parent_alive():
        try:
            parent = psutil.Process(parent_pid)
            return parent.is_running() and parent.create_time() == parent_created
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False

    def monitor():
        while not stop.is_set():
            if not parent_alive():
                stop.set()
                break
            try:
                c.store.touch_runtime("worker", identity, epoch, config_hash)
            except PVIError as exc:
                if exc.code != "DATABASE_BUSY":
                    stop.set()
                    break
            if (settings.data_dir / "runtime" / "stop.request").exists():
                stop.set()
                break
            stop.wait(1)

    thread = threading.Thread(target=monitor, daemon=True)
    try:
        run_worker(c, stop, on_acquired=thread.start, worker_instance=identity)
    finally:
        stop.set()
        if thread.ident is not None:
            thread.join(timeout=2)
        c.store.retire_runtime("worker", epoch, identity)
        c.store.engine.dispose()


if __name__ == "__main__":
    main()
