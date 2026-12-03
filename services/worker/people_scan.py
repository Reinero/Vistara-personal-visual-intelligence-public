"""Execute a frozen asset selection and publish its observation generation atomically."""

import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import contextmanager
from uuid import UUID
import time
from pathlib import Path

import psutil
from sqlalchemy import bindparam, text

from pvi_core.assets.adapters.scope_files import change_time_ns
from pvi_core.bootstrap.container import image_files
from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import active_pointer, delta_watermark
from pvi_core.people.capacity import VECTOR_BYTES, check_exact_index, check_staging
from pvi_core.people.catalog import VISIBLE
from pvi_core.platform.file_safety import directory_guard, has_link
from pvi_core.platform.process_owner import WindowsOwner


def runtime():
    path = Path(
        os.environ.get("PVI_PEOPLE_CONFIG")
        or Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PVI-models/people/runtime.json"
    )
    try:
        cfg = json.loads(path.read_text("utf-8-sig"))
        for key in ("python", "weights", "face"):
            if not Path(cfg[key]).is_absolute() or not Path(cfg[key]).exists():
                raise ValueError(key)
        return cfg
    except (OSError, ValueError, KeyError) as exc:
        raise PVIError("PEOPLE_RUNTIME_UNAVAILABLE", "请配置本机人物模型运行环境。", 503) from exc


def exact_budget(tx, path, old_count, count):
    check_exact_index(
        old_count,
        count,
        sqlite_limit=tx.connection.connection.driver_connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH),
        available_ram=psutil.virtual_memory().available,
        free_disk=shutil.disk_usage(path).free,
    )


def stage_exact_distances(tx, destination):
    rowid, size = tx.connection.execute(text("SELECT rowid,length(distances) FROM people_index")).one()
    with destination.open("wb") as output:
        if size:
            db = tx.connection.connection.driver_connection
            with db.blobopen("people_index", "distances", rowid, readonly=True) as distances:
                shutil.copyfileobj(distances, output, length=1024**2)


def people_command(interpreter, folder, phase):
    if os.name != "nt":
        return [interpreter, "-m", "pvi_core.people.infer", str(folder), phase], None

    python = Path(interpreter)
    venv = python.parent.parent
    config = venv / "pyvenv.cfg"
    environment = os.environ.copy()
    if python.parent.name.lower() == "scripts" and config.is_file():
        paths = dict(
            (name.strip().lower(), value.strip())
            for line in config.read_text(encoding="utf-8-sig").splitlines()
            if "=" in line
            for name, value in [line.split("=", 1)]
        )
        python = Path(paths.get("home", "")) / python.name
        if not python.is_absolute() or not python.is_file():
            raise PVIError("PEOPLE_RUNTIME_UNAVAILABLE", "人物扫描解释器的基础运行环境不可用。", 503)
        site = str(venv / "Lib" / "site-packages")
        previous = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = os.pathsep.join([site, previous]) if previous else site
    # Do not start native inference until the real interpreter belongs to the job.
    bootstrap = (
        "import sys;\n"
        "if sys.stdin.buffer.read(1) == b'1':\n"
        " import runpy; sys.argv = sys.argv[1:]; runpy.run_module(sys.argv[0], run_name='__main__')"
    )
    return [str(python), "-c", bootstrap, "pvi_core.people.infer", str(folder), phase], environment


def run_model(c, cfg, folder, phase, jid, token, counts, stopping):
    command, environment = people_command(cfg["python"], folder, phase)
    with (folder / f"{phase}.log").open("wb") as err:
        proc = subprocess.Popen(
            command,
            cwd=Path(__file__).resolve().parents[2],
            stdin=subprocess.PIPE if environment is not None else None,
            stderr=err,
            env=environment,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        owner = None
        try:
            if environment is not None:
                owner = WindowsOwner(proc)
                proc.stdin.write(b"1")
                proc.stdin.close()
            while proc.poll() is None:
                if stopping.is_set():
                    break
                with c.store.write() as tx:
                    if c.jobs.guard(tx, jid, token)["cancel_requested"]:
                        break
                    previous = counts["scanned"]
                    while (folder / f"progress-{counts['scanned'] + 1}").exists():
                        counts["scanned"] += 1
                        cumulative = (folder / f"progress-{counts['scanned']}").read_text()
                        fields = cumulative.split()
                        if fields and all(field.isdecimal() for field in fields):
                            counts["faces"] = int(fields[0])
                            if len(fields) == 2:
                                counts["resumed_detected"] = int(fields[1])
                                counts["inferred_this_run"] = counts["scanned"] - int(fields[1])
                                if counts["inferred_this_run"] and counts.get("stage") == "PEOPLE_RESUME_DETECT":
                                    counts["stage"] = "PEOPLE_DETECT"
                    if counts["scanned"] != previous:
                        c.jobs.checkpoint(tx, jid, token, counts)
                stopping.wait(0.35)
        finally:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
                if proc.poll() is None:
                    (folder / "stop").touch()
                if not owner:
                    proc.wait()
                else:
                    try:
                        proc.wait(timeout=None if getattr(stopping, "held", False) else 8)
                    except subprocess.TimeoutExpired:
                        owner.close()
                        owner = None
                        proc.wait()
            finally:
                if owner:
                    owner.close()
    return proc.returncode


def model_succeeded(c, jid, token, stopping, returncode):
    if stopping.is_set():
        return False
    with c.store.write() as tx:
        if c.jobs.guard(tx, jid, token)["cancel_requested"]:
            c.jobs.finish(tx, jid, token, "CANCELLED")
            return False
    if returncode:
        raise PVIError("PEOPLE_MODEL_FAILED", "人物模型执行失败，请核对本机依赖、权重摘要及图片。", 503)
    return True


def visible_selection(tx, selected, progress=None):
    visible = text(VISIBLE + " AND f.asset_id IN :ids").bindparams(bindparam("ids", expanding=True))
    found = set()
    for start in range(0, len(selected), 500):
        batch = selected[start:start + 500]
        found.update(tx.connection.execute(visible, {"ids": batch}).scalars())
        if progress:
            progress(start + len(batch))
    return found


@contextmanager
def workspace(c, jid, stopping):
    stage = c.settings.data_dir / "staging"
    stage.mkdir(exist_ok=True)
    folder = stage / ("people-job-" + str(UUID(jid)))
    keep = False
    with directory_guard(stage):
        folder.mkdir(exist_ok=True)
        try:
            with directory_guard(folder):
                if any(has_link(entry) for entry in folder.iterdir()):
                    raise PVIError("ROOT_POLICY_VIOLATION", "人物检查点路径异常", 409)
                (folder / "stop").unlink(missing_ok=True)
                yield folder
                if stopping.is_set():
                    with c.store.read() as tx:
                        state = c.jobs.get(tx, jid)
                    keep = state["state"] in {"QUEUED","RUNNING"} and not state["cancel_requested"]
        finally:
            if not keep and folder.parent == stage and not has_link(folder):
                shutil.rmtree(folder)


def clean_terminal_workspaces(c):
    stage = c.settings.data_dir / "staging"
    if not stage.is_dir() or has_link(stage):
        return
    for folder in stage.glob("people-job-*"):
        suffix = folder.name[len("people-job-"):]
        try:
            if str(UUID(suffix)) != suffix:
                continue
        except ValueError:
            continue
        with c.store.read() as tx:
            done = tx.connection.execute(text("""
                SELECT 1 FROM jobs WHERE job_id=:id AND kind='people.scan'
                AND state IN ('SUCCEEDED','FAILED','CANCELLED','PARTIAL')
            """), {"id": suffix}).scalar()
        if done and folder.parent == stage and folder.is_dir() and not has_link(folder):
            try:
                with directory_guard(stage):
                    shutil.rmtree(folder)
            except OSError:
                continue


def run(c, job, stopping):
    jid, token = job["job_id"], job["lease_token"]
    previous = job["checkpoint"]
    counts = {"selected": len(job["payload"]["assets"])}
    for key in ("prepared", "scanned", "faces"):
        saved = max(previous.get(key, 0), previous.get("previous_" + key, 0))
        if saved:
            counts["previous_" + key] = saved
    if "reused" in previous:
        counts["reused"] = previous["reused"]
    validating_resume = "previous_prepared" in counts
    select_phase = "PEOPLE_RESUME_SELECT" if validating_resume else "PEOPLE_SELECT"
    def publish_stage(name):
        counts["stage"] = name
        with c.store.write() as tx:
            c.jobs.checkpoint(tx, jid, token, counts)

    last_selection_report = 0.0
    def selection_progress(checked):
        nonlocal last_selection_report
        counts["checked"] = checked
        now = time.monotonic()
        if now - last_selection_report >= 1:
            publish_stage(select_phase)
            last_selection_report = now

    publish_stage(select_phase)
    with c.store.read() as tx:
        selected = job["payload"]["assets"]
        auto_library = job["payload"].get("auto_library_id")
        if auto_library:
            enabled = c.assets.library(tx, auto_library)["enabled"]
            available = set(tx.connection.execute(text(VISIBLE + """
                AND f.library_id=:lib AND f.asset_id IN (SELECT value FROM json_each(:ids))
            """), {"lib": auto_library, "ids": json.dumps(selected)}).scalars()) if enabled else set()
            selected = [asset for asset in selected if asset in available]
        seen = set(tx.connection.execute(
            text("SELECT asset_id FROM people_scans WHERE asset_id IN (SELECT value FROM json_each(:ids))"),
            {"ids": json.dumps(selected)},
        ).scalars())
        if not set(selected) <= visible_selection(tx, selected, selection_progress):
            raise PVIError("SOURCE_CHANGED", "所选资产已变化，请重新选择。", 409)
        fresh = [k for k in selected if k not in seen]
    counts.update(selected=len(selected), reused=len(selected) - len(fresh), scanned=0, faces=0, prepared=0, prepared_bytes=0)
    publish_stage("PEOPLE_RESUME" if validating_resume else "PEOPLE_PREPARE")

    def finish(tx):
        c.jobs.checkpoint(tx, jid, token, counts)
        c.jobs.finish(tx, jid, token, "SUCCEEDED")

    if not fresh:
        with c.store.write() as tx:
            finish(tx)
        return
    cfg = runtime()
    files = image_files(c.settings)
    with workspace(c, jid, stopping) as folder:
        with c.store.read() as tx:
            index = tx.connection.execute(
                text("SELECT revision,length(distances) AS size FROM people_index")
            ).one()
            old_count = tx.connection.execute(text("SELECT COALESCE(max(position)+1,0) FROM people_faces")).scalar_one()
            bounded = index.size != 4 * old_count**2
            pointer = active_pointer(tx) if bounded else None
            if bounded and pointer is None:
                raise PVIError("PEOPLE_INDEX_INVALID", "人物索引矩阵与观测数不一致。", 409)
            if bounded:
                if len(fresh) > 500:
                    raise PVIError("PEOPLE_SCAN_BATCH_REQUIRED", "请分批扫描，每批最多 500 张原图。", 409)
                delta_watermark(tx, pointer)
            else:
                exact_budget(tx, folder, old_count, old_count)
        hashes = {}
        next_cancel_check = 0.0

        def record_preparation():
            nonlocal next_cancel_check
            now = time.monotonic()
            if now >= next_cancel_check:
                next_cancel_check = now + 0.75
                with c.store.write() as tx:
                    c.jobs.checkpoint(tx, jid, token, counts)
                    if c.jobs.guard(tx, jid, token)["cancel_requested"]:
                        raise PVIError("TASK_CANCELLED", "人物扫描已取消", 409)

        def staging_guard():
            if getattr(stopping, "stopping", stopping).is_set():
                raise PVIError("TASK_CANCELLED", "人物扫描暂存已停止", 409)
            counts["file_bytes"] = staged.tell()
            record_preparation()

        for asset in fresh:
            if stopping.is_set():
                with c.store.write() as tx:
                    c.jobs.checkpoint(tx, jid, token, counts)
                return
            with c.store.read() as tx:
                detail = c.assets.detail(tx, asset)
                available = [f for f in detail["files"] if f["enabled"] and f["status"] == "AVAILABLE"]
                if detail["hidden"] or not available:
                    raise PVIError("SOURCE_CHANGED", "图片已不可用", 409)
                src = available[0]
                lib = c.scopes.library(tx, src["library_id"])
            path = Path(src["normalized_path"])
            target = folder / asset
            marker = folder / (asset + ".source")
            def signature():
                info = path.stat()
                return [str(path), detail["sha256"], info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, change_time_ns(path, info)]
            stamp = signature()
            if marker.is_file() and target.is_file():
                saved = json.loads(marker.read_text())
                info = target.stat()
                if (stamp[-1] is not None and saved == [stamp, info.st_ino, info.st_size, info.st_mtime_ns,
                                                        change_time_ns(target, info)] and info.st_size == src["size"]):
                    hashes[asset] = detail["sha256"]
                    counts["prepared"] += 1
                    counts["prepared_bytes"] += src["size"]
                    counts["resumed_prepared"] = counts.get("resumed_prepared", 0) + 1
                    try:
                        record_preparation()
                    except PVIError as exc:
                        if exc.code != "TASK_CANCELLED":
                            raise
                        with c.store.write() as tx:
                            c.jobs.finish(tx, jid, token, "CANCELLED")
                        return
                    continue
            check_staging(folder, src["size"])
            try:
                part = folder / "preparing.tmp"
                with part.open("wb") as staged:
                    _, hashes[asset] = files.stream_source(
                        path, Path(lib["root"]),
                        min(files.source_limit("people"), src["size"]), expected=detail["sha256"], output=staged,
                        guard=staging_guard,
                    )
                if stamp != signature():
                    raise PVIError("SOURCE_CHANGED", "图片在准备期间变化", 409)
                part.replace(target)
                info = target.stat()
                receipt = folder / "source.tmp"
                receipt.write_text(json.dumps([stamp, info.st_ino, info.st_size, info.st_mtime_ns, change_time_ns(target, info)]))
                receipt.replace(marker)
                counts["prepared"] += 1
                counts["prepared_bytes"] += src["size"]
                counts["read_this_run"] = counts.get("read_this_run", 0) + 1
                if counts["stage"] == "PEOPLE_RESUME" and counts["prepared"] >= counts.get("previous_prepared", 0):
                    counts["stage"] = "PEOPLE_PREPARE"
            except PVIError as exc:
                if exc.code != "TASK_CANCELLED":
                    raise
                if not stopping.is_set():
                    with c.store.write() as tx:
                        c.jobs.finish(tx, jid, token, "CANCELLED")
                return
        request = dict(cfg, assets=fresh, source_hashes=hashes)
        if job.get("parallel_people"):
            request["share_model_decodes"] = True
        (folder / "request.json").write_text(json.dumps(request), encoding="utf8")
        counts.pop("file_bytes", None)
        for marker in folder.glob("progress-*"):
            marker.unlink()
        publish_stage("PEOPLE_RESUME_DETECT" if counts.get("previous_scanned") else "PEOPLE_DETECT")
        returncode = run_model(c, cfg, folder, "detect", jid, token, counts, stopping)
        stats_file = folder / "detect-stats.json"
        if returncode == 0 and stats_file.is_file():
            stats = json.loads(stats_file.read_text())
            counts.update(scanned=stats["completed"], faces=stats["faces"],
                          resumed_detected=stats["resumed_detected"], inferred_this_run=stats["inferred_this_run"])
            with c.store.write() as tx:
                c.jobs.checkpoint(tx, jid, token, counts)
        if not model_succeeded(c, jid, token, stopping, returncode):
            return
        faces = json.loads((folder / "detected.json").read_text("utf8"))
        if (folder / "new.vec").stat().st_size != VECTOR_BYTES * len(faces):
            raise PVIError("PEOPLE_INDEX_INVALID", "新人物向量与观测数不一致。", 409)
        counts.update(scanned=len(fresh), faces=len(faces))
        if faces and not bounded:
            if stopping.is_set():
                return
            cluster_stop = getattr(stopping, "stopping", stopping)
            publish_stage("PEOPLE_CLUSTER")
            with c.store.read() as tx:
                revision = tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one()
                if revision != index.revision:
                    raise PVIError("GENERATION_CHANGED", "扫描水位已变化，请重试", 409)
                exact_budget(tx, folder, old_count, old_count + len(faces))
                stage_exact_distances(tx, folder / "old.dist")
                with (folder / "old.vec").open("wb") as out:
                    for vec in tx.connection.execute(
                        text("SELECT feature FROM people_faces ORDER BY position")
                    ).scalars():
                        out.write(vec)
            with c.store.read() as tx:
                exact_budget(tx, folder, old_count, old_count + len(faces))
            returncode = run_model(c, cfg, folder, "cluster", jid, token, counts, cluster_stop)
            if not model_succeeded(c, jid, token, cluster_stop, returncode):
                return
            if (folder / "new.dist").stat().st_size != 4 * (old_count + len(faces)) ** 2:
                raise PVIError("PEOPLE_INDEX_INVALID", "新人物距离与观测数不一致。", 409)
        publish_stage("PEOPLE_COMMIT")
        with c.store.write() as tx:
            if c.jobs.guard(tx, jid, token)["cancel_requested"]:
                c.jobs.finish(tx, jid, token, "CANCELLED")
                return
            if (
                tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one()
                != index.revision
            ):
                raise PVIError("GENERATION_CHANGED", "扫描水位已变化，请重试", 409)
            if not set(fresh) <= visible_selection(tx, fresh):
                raise PVIError("SOURCE_CHANGED", "扫描期间图片可见性发生变化", 409)
            if bounded:
                if active_pointer(tx) != pointer:
                    raise PVIError("GENERATION_CHANGED", "扫描水位已变化，请重试", 409)
                delta_watermark(tx, pointer, len(faces))
            for asset in fresh:
                tx.connection.execute(text("INSERT INTO people_scans VALUES(:a,:j)"), dict(a=asset, j=jid))
            with (folder / "new.vec").open("rb") as vectors:
                for i, f in enumerate(faces):
                    tx.connection.execute(
                        text("INSERT INTO people_faces VALUES(:p,:id,:a,:b,:img,:v)"),
                        dict(
                            p=old_count + i,
                            id=f["id"],
                            a=f["asset"],
                            b=json.dumps(f["box"]),
                            img=(folder / (f["id"] + ".jpg")).read_bytes(),
                            v=vectors.read(VECTOR_BYTES),
                        ),
                    )
            if faces and bounded:
                tx.connection.execute(text("UPDATE people_index SET revision=revision+1"))
            elif faces:
                result = json.loads((folder / "result.json").read_text("utf8"))
                tx.connection.execute(
                    text("UPDATE people_index SET revision=revision+1,distances=:d,tree=:t,density=:h"),
                    dict(
                        d=(folder / "new.dist").read_bytes(),
                        t=json.dumps(result["tree"]),
                        h=json.dumps(result["density"]),
                    ),
                )
            counts.update(scanned=len(fresh), faces=len(faces))
            for key in ("previous_prepared", "previous_scanned", "previous_faces"):
                counts.pop(key, None)
            finish(tx)
