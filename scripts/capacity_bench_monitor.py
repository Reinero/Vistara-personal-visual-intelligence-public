"""Collect telemetry while an isolated benchmark command runs. CLI args stay local."""

import argparse
import csv
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import psutil

from pvi_core.platform.windows_memory import commit_headroom


@contextmanager
def monitored_child(command, commit_limit):
    if commit_limit is None:
        with subprocess.Popen(command) as child:
            yield child
        return
    from pvi_core.vision.model_process import WindowsOwner

    # Attach the real interpreter before it may start the requested process tree.
    entry = (
        "import subprocess,sys;"
        "sys.exit(subprocess.call(sys.argv[1:]) if sys.stdin.buffer.read(1)==b'1' else 1)"
    )
    with subprocess.Popen(
        [sys._base_executable, "-c", entry, *command],
        stdin=subprocess.PIPE,
    ) as child:
        try:
            owner = WindowsOwner(child, memory_limit=commit_limit)
        except BaseException:
            child.stdin.close()
            raise
        try:
            child.stdin.write(b"1")
            child.stdin.close()
            yield child
        finally:
            owner.close()


def gpu_log(folder, stop):
    peaks = {}
    failures = 0
    with (folder / "gpu.jsonl").open("x", encoding="utf8") as stream:
        while True:
            try:
                raw = subprocess.check_output(
                    [
                        "nvidia-smi",
                        "--query-gpu=uuid,memory.used,memory.total,utilization.gpu",
                        "--format=csv,noheader,nounits",
                    ],
                    text=True,
                    timeout=3,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                sample = list(csv.reader(raw.strip().splitlines(), skipinitialspace=True))
                for uuid, used, _, _ in sample:
                    peaks[uuid] = max(peaks.get(uuid, 0), int(used))
            except (ValueError, OSError, subprocess.SubprocessError):
                failures += 1
                sample = None
            print(json.dumps([time.monotonic(), sample]), file=stream, flush=True)
            if stop.wait(0.5):
                return peaks, failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pid", type=int, action="append", default=[], help="additional owned service roots")
    parser.add_argument("--volume", type=Path, default=Path.cwd(), help="data volume to sample")
    parser.add_argument(
        "--watch-file", type=Path, action="append", default=[], help="e.g. isolated DB, WAL, SHM"
    )
    parser.add_argument(
        "--job-limit-gib", type=int, help="Windows commit limit for this benchmark process tree"
    )
    parser.add_argument("--command", nargs=argparse.REMAINDER, required=True)
    args = parser.parse_args()
    if not args.command:
        parser.error("--command needs an executable and its arguments")
    if args.job_limit_gib is not None and (os.name != "nt" or args.pid or args.job_limit_gib <= 0):
        parser.error("A positive job commit limit requires Windows and a newly started process tree")
    limit = args.job_limit_gib * 1024**3 if args.job_limit_gib is not None else None
    roots = [psutil.Process(pid) for pid in args.pid]
    args.output.mkdir(parents=True, exist_ok=False)
    stop = Event()
    metadata = dict(
        os=platform.platform(),
        python=sys.version,
        cpu=platform.processor(),
        logical_cores=psutil.cpu_count(),
        physical_cores=psutil.cpu_count(logical=False),
        total_ram=psutil.virtual_memory().total,
        command_exe=os.path.basename(args.command[0]),
        service_pids=args.pid,
        watch_files=[f.name for f in args.watch_file],
        job_commit_limit_bytes=limit,
    )
    with ThreadPoolExecutor(1) as pool, (args.output / "resources.jsonl").open("x", encoding="utf8") as out:
        gpu_worker = pool.submit(gpu_log, args.output, stop)
        try:
            with monitored_child(args.command, limit) as child:
                try:
                    roots.append(psutil.Process(child.pid))
                except psutil.NoSuchProcess:
                    pass
                known = {}
                rss_peak = disk_peak = 0
                free_min = None
                lowest_commit = None
                tree_failures = 0
                while True:
                    current = {}
                    tree_complete = True
                    for root in roots:
                        try:
                            if root.is_running():
                                current.update(
                                    {
                                        (p.pid, p.create_time()): p
                                        for p in [root, *root.children(recursive=True)]
                                    }
                                )
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            continue
                        except OSError as exc:
                            if getattr(exc, "winerror", None) != 1455:
                                raise
                            tree_complete = False
                            tree_failures += 1
                            current.update(known)
                    rss = 0
                    cpu = 0.0
                    for identity, p in current.items():
                        try:
                            rss += p.memory_info().rss
                            cpu += known.get(identity, p).cpu_percent()
                            current[identity] = known.get(identity, p)
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            continue
                    known = current
                    sizes = []
                    for f in args.watch_file:
                        try:
                            sizes.append(f.stat().st_size)
                        except FileNotFoundError:
                            sizes.append(0)
                    free = shutil.disk_usage(args.volume).free
                    rss_peak = max(rss_peak, rss)
                    disk_peak = max(disk_peak, sum(sizes))
                    free_min = free if free_min is None else min(free_min, free)
                    io = psutil.disk_io_counters()
                    remaining_commit = commit_headroom()
                    if remaining_commit is not None:
                        lowest_commit = remaining_commit if lowest_commit is None else min(lowest_commit, remaining_commit)
                    print(
                        json.dumps(
                            [
                                time.monotonic(),
                                rss,
                                cpu,
                                psutil.virtual_memory().available,
                                free,
                                sizes,
                                psutil.cpu_percent(percpu=True),
                                [io.read_bytes, io.write_bytes] if io else None,
                                remaining_commit,
                                tree_complete,
                            ]
                        ),
                        file=out,
                        flush=True,
                    )
                    if child.poll() is not None:
                        break
                    time.sleep(0.1)
                metadata.update(
                    exit=child.returncode,
                    sampled_rss_peak=rss_peak,
                    watched_peak_bytes=disk_peak,
                    volume_min_free=free_min,
                    system_commit_min_available=lowest_commit,
                    process_tree_sample_failures=tree_failures,
                )
        finally:
            stop.set()
            metadata["device_peak_mib"], metadata["gpu_sample_failures"] = gpu_worker.result()
    metadata["columns"] = [
        "monotonic_seconds",
        "process_tree_rss",
        "process_cpu_percent",
        "system_available_ram",
        "volume_free_bytes",
        "watched_sizes_bytes",
        "host_cpu_percent_by_core",
        "system_disk_cumulative_read_write_bytes",
        "system_commit_available_bytes",
        "process_tree_complete",
    ]
    (args.output / "environment.json").write_text(json.dumps(metadata, indent=2), encoding="utf8")
    return metadata["exit"]


if __name__ == "__main__":
    raise SystemExit(main())
