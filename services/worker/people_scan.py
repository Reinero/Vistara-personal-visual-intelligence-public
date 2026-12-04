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

from pvi_core.bootstrap.container import image_files
from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import active_pointer, delta_watermark
from pvi_core.people.capacity import VECTOR_BYTES, check_exact_index
from pvi_core.people.catalog import VISIBLE
from pvi_core.people.distances import layout, observation_layout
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
                with c.store.read() as tx:
                    if c.jobs.cancellation_requested(tx, jid, token):
                        break
                previous = counts["scanned"]
                while (folder / f"progress-{counts['scanned'] + 1}").exists():
                    counts["scanned"] += 1
                    cumulative = (folder / f"progress-{counts['scanned']}").read_text()
                    fields = cumulative.split()
                    if fields and all(field.isdecimal() for field in fields):
                        counts["faces"] = int(fields[0])
                        if len(fields) >= 2:
                            counts["resumed_detected"] = int(fields[1])
                            counts["inferred_this_run"] = counts["scanned"] - int(fields[1])
                            if len(fields) >= 5:
                                counts["read_this_run"] = int(fields[2])
                                counts["read_bytes_this_run"] = int(fields[3])
                                counts["peak_input_staging_bytes"] = int(fields[4])
                            if len(fields) >= 6:
                                counts["resumed_prepared"] = int(fields[5])
                            if len(fields) >= 7:
                                counts["gpu_images"] = int(fields[6])
                                counts["cpu_images"] = counts["inferred_this_run"] - counts["gpu_images"]
                            if counts["inferred_this_run"] and counts.get("stage") == "PEOPLE_RESUME_DETECT":
                                counts["stage"] = "PEOPLE_DETECT"
                if counts["scanned"] != previous:
                    with c.store.write() as tx:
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
    counts.update(selected=len(selected), reused=len(selected) - len(fresh), scanned=0, faces=0)
    publish_stage("PEOPLE_SOURCE")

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
            index = tx.connection.execute(text("SELECT revision FROM people_index")).one()
            table, base, extent = layout(tx)
            observed, count = observation_layout(tx.connection.connection.driver_connection)
            old_count = max(extent, observed)
            bounded = extent != observed or count != extent
            pointer = active_pointer(tx) if bounded else None
            if bounded and pointer is None:
                raise PVIError("PEOPLE_INDEX_INVALID", "人物索引矩阵与观测数不一致。", 409)
            if bounded:
                if len(fresh) > 500:
                    raise PVIError("PEOPLE_SCAN_BATCH_REQUIRED", "请分批扫描，每批最多 500 张原图。", 409)
                delta_watermark(tx, pointer)
            else:
                exact_budget(tx, folder, old_count, old_count)
        # Freeze source bindings in one indexed query. Raw bytes are read by the
        # model consumer only when a detection receipt cannot be reused.
        with c.store.read() as tx:
            bindings = tx.connection.execute(text("""
                WITH candidates AS (
                    SELECT a.asset_id,a.sha256,f.normalized_path,f.size,l.root,
                           row_number() OVER(PARTITION BY a.asset_id ORDER BY f.normalized_path,f.file_id) AS choice
                    FROM json_each(:ids) wanted CROSS JOIN asset_files f ON f.asset_id=wanted.value
                    JOIN assets a USING(asset_id) JOIN libraries l USING(library_id)
                    LEFT JOIN asset_visibility v ON v.asset_id=a.asset_id
                    WHERE a.retired_at IS NULL AND l.enabled=1 AND l.retired_at IS NULL
                      AND f.status='AVAILABLE' AND COALESCE(v.hidden,0)=0
                ) SELECT asset_id,sha256,normalized_path,size,root FROM candidates WHERE choice=1
            """), {"ids": json.dumps(fresh)}).mappings()
            sources = {row["asset_id"]: dict(row) for row in bindings}
            maximum = files.source_limit("people")
        if len(sources) != len(fresh):
            raise PVIError("SOURCE_CHANGED", "图片已不可用", 409)
        if stopping.is_set():
            return
        request = dict(cfg, assets=fresh, sources=sources, max_source_bytes=maximum,
                       database=c.store.path.as_uri(), distance_table=table, distance_base=base,
                       distance_extent=extent, distance_revision=index.revision,
                       source_hashes={aid: source["sha256"] for aid, source in sources.items()})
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
            for field in ("read_this_run", "read_bytes_this_run", "peak_input_staging_bytes", "resumed_prepared", "gpu_images", "cpu_images"):
                counts[field] = stats.get(field, 0)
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
            expected_bytes = 4 * len(faces) * (2 * old_count + len(faces) + 1) // 2
            if (folder / "new.rows").stat().st_size != expected_bytes:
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
                with (folder / "new.rows").open("rb") as rows:
                    for position in range(old_count, old_count + len(faces)):
                        tx.connection.exec_driver_sql("INSERT INTO people_distance_rows VALUES(?,?)",
                                                      (position, rows.read(4 * (position + 1))))
                tx.connection.execute(
                    text("UPDATE people_index SET revision=revision+1,tree=:t,density=:h"),
                    dict(t=json.dumps(result["tree"]), h=json.dumps(result["density"])),
                )
            counts.update(scanned=len(fresh), faces=len(faces))
            for key in ("previous_prepared", "previous_scanned", "previous_faces"):
                counts.pop(key, None)
            finish(tx)
