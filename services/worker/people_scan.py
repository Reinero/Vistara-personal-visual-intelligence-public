"""Execute a frozen asset selection and publish its observation generation atomically."""

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path

import psutil
from sqlalchemy import bindparam, text

from pvi_core.bootstrap.container import image_files
from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import active_pointer, delta_watermark
from pvi_core.people.capacity import VECTOR_BYTES, check_exact_index, check_staging
from pvi_core.people.catalog import VISIBLE
from pvi_core.platform.file_safety import directory_guard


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


def run_model(c, cfg, folder, phase, jid, token, counts, stopping):
    with (folder / f"{phase}.log").open("wb") as err:
        proc = subprocess.Popen(
            [cfg["python"], "-m", "pvi_core.people.infer", str(folder), phase],
            cwd=Path(__file__).resolve().parents[2],
            stderr=err,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            while proc.poll() is None:
                if stopping.is_set():
                    break
                with c.store.write() as tx:
                    if c.jobs.guard(tx, jid, token)["cancel_requested"]:
                        break
                    previous = counts["scanned"]
                    while (folder / f"progress-{counts['scanned'] + 1}").exists():
                        counts["scanned"] += 1
                    if counts["scanned"] != previous:
                        c.jobs.checkpoint(tx, jid, token, counts)
                stopping.wait(0.35)
        finally:
            if proc.poll() is None:
                (folder / "stop").touch()
            proc.wait()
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


def visible_selection(tx, selected):
    visible = text(VISIBLE + " AND f.asset_id IN :ids").bindparams(bindparam("ids", expanding=True))
    return {
        asset
        for start in range(0, len(selected), 500)
        for asset in tx.connection.execute(visible, {"ids": selected[start : start + 500]}).scalars()
    }


def run(c, job, stopping):
    jid, token = job["job_id"], job["lease_token"]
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
        if not set(selected) <= visible_selection(tx, selected):
            raise PVIError("SOURCE_CHANGED", "所选资产已变化，请重新选择。", 409)
        fresh = [k for k in selected if k not in seen]
    counts = dict(selected=len(selected), reused=len(selected) - len(fresh), scanned=0, faces=0)

    def finish(tx):
        c.jobs.checkpoint(tx, jid, token, counts)
        c.jobs.finish(tx, jid, token, "SUCCEEDED")

    if not fresh:
        with c.store.write() as tx:
            finish(tx)
        return
    cfg = runtime()
    files = image_files(c.settings)
    stage = c.settings.data_dir / "staging"
    stage.mkdir(exist_ok=True)
    with directory_guard(stage), tempfile.TemporaryDirectory(prefix="people-", dir=stage) as temp:
        folder = Path(temp)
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
        for asset in fresh:
            with c.store.read() as tx:
                detail = c.assets.detail(tx, asset)
                available = [f for f in detail["files"] if f["enabled"] and f["status"] == "AVAILABLE"]
                if detail["hidden"] or not available:
                    raise PVIError("SOURCE_CHANGED", "图片已不可用", 409)
                src = available[0]
                lib = c.scopes.library(tx, src["library_id"])
            check_staging(folder, src["size"])
            with (folder / asset).open("xb") as staged:
                _, hashes[asset] = files.stream_source(
                    Path(src["normalized_path"]), Path(lib["root"]),
                    min(files.source_limit("people"), src["size"]), expected=detail["sha256"], output=staged,
                )
        (folder / "request.json").write_text(json.dumps(dict(cfg, assets=fresh, source_hashes=hashes)), encoding="utf8")
        returncode = run_model(c, cfg, folder, "detect", jid, token, counts, stopping)
        if not model_succeeded(c, jid, token, stopping, returncode):
            return
        faces = json.loads((folder / "detected.json").read_text("utf8"))
        if (folder / "new.vec").stat().st_size != VECTOR_BYTES * len(faces):
            raise PVIError("PEOPLE_INDEX_INVALID", "新人物向量与观测数不一致。", 409)
        if faces and not bounded:
            with c.store.read() as tx:
                revision = tx.connection.execute(text("SELECT revision FROM people_index")).scalar_one()
                if revision != index.revision:
                    raise PVIError("GENERATION_CHANGED", "扫描水位已变化，请重试", 409)
                exact_budget(tx, folder, old_count, old_count + len(faces))
                raw = tx.connection.execute(text("SELECT distances FROM people_index")).scalar_one()
                (folder / "old.dist").write_bytes(raw)
                del raw
                with (folder / "old.vec").open("wb") as out:
                    for vec in tx.connection.execute(
                        text("SELECT feature FROM people_faces ORDER BY position")
                    ).scalars():
                        out.write(vec)
            with c.store.read() as tx:
                exact_budget(tx, folder, old_count, old_count + len(faces))
            returncode = run_model(c, cfg, folder, "cluster", jid, token, counts, stopping)
            if not model_succeeded(c, jid, token, stopping, returncode):
                return
            if (folder / "new.dist").stat().st_size != 4 * (old_count + len(faces)) ** 2:
                raise PVIError("PEOPLE_INDEX_INVALID", "新人物距离与观测数不一致。", 409)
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
            finish(tx)
