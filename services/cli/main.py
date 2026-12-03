import hashlib
import json
import os
import platform
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import psutil
import typer
import uvicorn
from filelock import FileLock, Timeout

from pvi_core.bootstrap.container import build, image_files, maintenance, maintenance_store, tag_maintenance
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.config import load_settings
from services.agent.cli import app as agent_app

app = typer.Typer(help="PVI local library foundation. Original files are read-only.", no_args_is_help=True)

app.add_typer(agent_app, name="agent")
artifacts_app = typer.Typer()
app.add_typer(artifacts_app, name="artifacts")
index_app = typer.Typer()
app.add_typer(index_app, name="index")
tags_app = typer.Typer(help="Local automatic tags; never writes original images")
app.add_typer(tags_app, name="tags")
people_app = typer.Typer(help="Local people candidate index maintenance")
app.add_typer(people_app, name="people")


@people_app.command("rebuild-candidates")
def rebuild_people_candidates(config: Path | None = typer.Option(None)):
    """Build an immutable CPU candidate generation while the project is offline."""
    from pvi_core.people.ann import build_candidates
    from services.desktop.runtime_controller import offline

    settings = load_settings(config)
    with offline(settings):
        store = maintenance_store(settings)
        try:
            store.check_schema()
            output(build_candidates(store, settings.data_dir))
        finally:
            store.engine.dispose()


@tags_app.command("register-model")
def register_tagger(manifest: Path = typer.Option(...), config: Path | None = typer.Option(None)):
    settings = load_settings(config)
    with (
        FileLock(str(settings.data_dir / "app.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "worker.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "model-gpu.lock"), timeout=0),
    ):
        vision, _ = tag_maintenance(settings)
        try:
            output(vision.register(manifest))
        finally:
            vision.store.engine.dispose()


@tags_app.command("register-vocabulary")
def register_vocabulary(manifest: Path = typer.Option(...), config: Path | None = typer.Option(None)):
    settings = load_settings(config)
    with (
        FileLock(str(settings.data_dir / "app.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "worker.lock"), timeout=0),
        FileLock(str(settings.data_dir / "runtime" / "model-gpu.lock"), timeout=0),
    ):
        _, taxonomy = tag_maintenance(settings)
        try:
            output(taxonomy.register_vocabulary(manifest))
        finally:
            taxonomy.store.engine.dispose()


def output(value):
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def protect(path: Path):
    if os.name == "nt":
        user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ['USERNAME']}".lstrip("\\")
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode:
            raise RuntimeError("Cannot restrict session file permissions")
    else:
        path.chmod(0o600)


@app.command()
def doctor(config: Path | None = typer.Option(None)):
    settings = load_settings(config)
    encoder = {"preset": settings.encoder.preset, "ready": False, "status": "DISABLED"}
    if settings.modules.vision:
        from pvi_core.vision.adapters.transformers_encoder import validate_manifest

        try:
            manifest = validate_manifest(Path(settings.encoder.weights_path).resolve())
            encoder.update(status="ARTIFACT_VALIDATED_INFERENCE_NOT_RUN", family=manifest["kind"])
        except PVIError as exc:
            encoder.update(status=exc.code)
    output(
        {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "memory_bytes": psutil.virtual_memory().total,
            "data_dir": settings.data_dir,
            "data_dir_exists": settings.data_dir.exists(),
            "encoder": encoder,
            "network_operations": False,
            "config_valid": True,
        }
    )


@app.command()
def init(config: Path | None = typer.Option(None)):
    """Initialize new application storage; never implicitly migrate an existing library."""
    from pvi_core.platform.initialization import is_initializable
    from services.desktop.runtime_controller import offline

    settings = load_settings(config)
    data = settings.data_dir
    database = data / "db/pvi.sqlite3"
    if database.is_file():
        with offline(settings):
            store = maintenance_store(settings)
            try:
                store.check_schema()  # old schema must use the backed-up migrate command
                output(
                    {
                        "initialized": True,
                        "already_initialized": True,
                        "database": store.path,
                        "schema": store.schema_version(),
                    }
                )
            finally:
                store.engine.dispose()
            return
    if not is_initializable(data):
        raise PVIError(
            "INITIALIZE_TARGET_NOT_EMPTY",
            "Use a new application directory; existing files were preserved",
            409,
        )
    with offline(settings, create=True):
        if not is_initializable(data, locked=True) or database.exists():
            raise PVIError(
                "INITIALIZE_TARGET_CHANGED", "Initialization target changed; retry inspection", 409
            )
        c = build(settings, initialize=True)
        try:
            output(
                {
                    "initialized": True,
                    "already_initialized": False,
                    "database": c.store.path,
                    "schema": c.store.schema_version(),
                }
            )
        finally:
            c.store.engine.dispose()


@app.command()
def inventory(
    root: Path, config: Path | None = typer.Option(None), output_file: Path | None = typer.Option(None)
):
    """Read metadata only; writes a privacy-preserving aggregate, not file names."""
    settings = load_settings(config)
    reader = image_files(settings)
    root = reader.validate_root(str(root))
    extensions, years = Counter(), Counter()
    count = total = largest = oversized = unreadable = 0
    complete, error = True, None
    try:
        for path in reader.walk(root):
            try:
                st = path.stat()
            except OSError:
                unreadable += 1
                continue
            count += 1
            total += st.st_size
            largest = max(largest, st.st_size)
            oversized += st.st_size > settings.images.max_bytes
            extensions[path.suffix.lower() or "<none>"] += 1
            years[time.gmtime(st.st_mtime).tm_year] += 1
    except PVIError as exc:
        complete, error = False, exc.code
    report = {
        "file_count": count,
        "total_bytes": total,
        "largest_bytes": largest,
        "over_byte_limit": oversized,
        "unreadable_files": unreadable,
        "extensions": dict(extensions),
        "mtime_years_utc": dict(years),
        "enumeration_complete": complete,
        "error_code": error,
        "pixel_validation": "NOT_RUN",
        "semantic_quality": "NOT_RUN",
        "originals_modified": False,
    }
    if output_file:
        output_file = output_file.resolve()
        if output_file.is_relative_to(root):
            raise PVIError(
                "OUTPUT_INSIDE_LIBRARY", "Inventory output cannot be inside the source library", 422
            )
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    output(report)


@app.command()
def start(config: Path | None = typer.Option(None)):
    """Foreground supervisor: owns the app lock, API and hidden worker child."""
    from services.agent.external_mcp import ExternalMCP
    from services.api.app import create_app
    from services.desktop.maintenance import data_location_target, relocate_data, restart_after_relocation

    settings = load_settings(config)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock = FileLock(str(settings.data_dir / "app.lock"), timeout=0)
        lock.acquire()
    except Timeout:
        typer.echo("Another PVI instance or maintenance command owns this data directory", err=True)
        raise typer.Exit(1)
    install = Path(__file__).resolve().parents[2]
    lease_path = install / ".pvi-in-use"
    install_lease = None
    worker = None
    c = None
    owns_runtime = False
    external_mcp = None
    stop_event = threading.Event()
    relocation = None
    relocated = False
    relocation_error = None
    try:
        if (install / ".pvi-release").is_file() and lease_path.is_file():
            install_lease = lease_path.open("rb")
        with socket.socket() as probe:
            probe.bind((settings.api.host, settings.api.port))
        c = build(settings)
        runtime = settings.data_dir / "runtime"
        runtime.mkdir(exist_ok=True)
        stop_file = runtime / "stop.request"
        try:
            with (
                FileLock(str(runtime / "worker.lock"), timeout=0),
                FileLock(str(runtime / "model-gpu.lock"), timeout=0),
            ):
                epoch, identity = c.store.begin_epoch(), uid()
                owns_runtime = True
                stop_file.unlink(missing_ok=True)
        except Timeout as exc:
            typer.echo(
                "RUNTIME_BUSY: Previous worker still owns this directory; wait for exit before restarting",
                err=True,
            )
            raise typer.Exit(1) from exc
        with c.store.write() as tx:
            c.tag_governance.manual_scan_only(tx)
        token = secrets.token_urlsafe(32)
        session = runtime / "session.json"
        # Restrict the empty file before writing secrets to it.
        session.touch(exist_ok=True)
        protect(session)
        session.write_text(
            json.dumps(
                {
                    "token": token,
                    "pid": os.getpid(),
                    "epoch": epoch,
                    "url": f"http://127.0.0.1:{settings.api.port}",
                }
            ),
            encoding="utf-8",
        )
        resolved = runtime / "resolved.json"
        resolved.touch(exist_ok=True)
        protect(resolved)
        resolved.write_text(settings.model_dump_json(), encoding="utf-8")
        cfg_hash = hashlib.sha256(settings.model_dump_json().encode()).hexdigest()
        c.store.touch_runtime("api", identity, epoch, cfg_hash)
        worker = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "services.worker.entry",
                str(resolved),
                epoch,
                str(os.getpid()),
                str(psutil.Process().create_time()),
            ],
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        external_mcp = ExternalMCP(c, protect)
        def request_relocation(destination):
            nonlocal relocation
            if relocation is not None or stop_file.exists():
                raise PVIError("STOP_PENDING", "图库正在关闭或迁移。", 409)
            relocation = data_location_target(settings, destination)
            stop_file.touch()
            return relocation

        application = create_app(c, token, request_shutdown=stop_file.touch, external_mcp=external_mcp,
                                 request_relocation=request_relocation if config else None)
        server = uvicorn.Server(
            uvicorn.Config(
                application,
                host=settings.api.host,
                port=settings.api.port,
                access_log=False,
                log_level="warning",
            )
        )

        def supervise():
            while not stop_event.wait(1):
                if stop_file.exists():
                    server.should_exit = True
                try:
                    c.store.touch_runtime("api", identity, epoch, cfg_hash)
                    if worker.poll() is not None:
                        c.store.retire_runtime("worker", epoch)
                except PVIError as exc:
                    if exc.code != "DATABASE_BUSY":
                        server.should_exit = True
                        return

        watcher = threading.Thread(target=supervise, daemon=True)
        watcher.start()
        external_mcp.start()
        ticket = application.state.ui_sessions.issue()
        typer.echo(f"Open in your browser within 30 seconds: http://127.0.0.1:{settings.api.port}/session#ticket={ticket}")
        server.run()
    finally:
        stop_event.set()
        if c and owns_runtime:
            (settings.data_dir / "runtime" / "stop.request").touch()
        if external_mcp:
            external_mcp.stop()
        if worker:
            try:
                worker.wait(timeout=30)
            except subprocess.TimeoutExpired:
                worker.terminate()
                worker.wait(timeout=10)
        if c:
            if owns_runtime:
                (settings.data_dir / "runtime" / "session.json").unlink(missing_ok=True)
            c.store.engine.dispose()
        if relocation is not None and config is not None:
            try:
                destination = relocate_data(settings, config, relocation)
                relocated = True
                typer.echo(f"Data directory relocated to {destination}")
            except Exception as exc:
                relocation_error = exc.message if isinstance(exc, PVIError) else "无法迁移数据目录，请检查空间和权限。"
                typer.echo(relocation_error, err=True)
        if install_lease is not None:
            install_lease.close()
        lock.release()
    if relocation is not None:
        import webbrowser
        result = restart_after_relocation(config, settings, relocated, relocation_error)
        webbrowser.open(result["url"], new=2)


@app.command()
def stop(config: Path | None = typer.Option(None)):
    settings = load_settings(config)
    runtime = settings.data_dir / "runtime"
    if not (runtime / "session.json").exists():
        output({"state": "NOT_RUNNING"})
        return
    (runtime / "stop.request").touch()
    deadline = time.monotonic() + 45
    while (runtime / "session.json").exists() and time.monotonic() < deadline:
        time.sleep(0.25)
    if (runtime / "session.json").exists():
        raise PVIError("STOP_TIMEOUT", "Supervisor did not confirm shutdown; inspect the process", 409)
    output({"state": "STOPPED"})


@app.command()
def worker_once(config: Path | None = typer.Option(None)):
    """Maintenance/testing: execute one queued task with the worker resource lock."""
    from services.worker.main import run_worker

    c = build(load_settings(config))
    with FileLock(str(c.settings.data_dir / "app.lock"), timeout=0):
        run_worker(c, once=True)


@app.command()
def backup(output_dir: Path = typer.Option(..., "--output"), config: Path | None = typer.Option(None)):
    settings = load_settings(config)
    store = maintenance_store(settings)
    try:
        output(maintenance().backup(store, settings.data_dir, output_dir))
    finally:
        store.engine.dispose()


@app.command()
def restore(source: Path = typer.Option(..., "--from"), config: Path | None = typer.Option(None)):
    settings = load_settings(config)
    output(maintenance().restore(source, settings.data_dir))


@app.command()
def migrate(config: Path | None = typer.Option(None)):
    from pvi_core.kernel.types import now

    settings = load_settings(config)
    store = maintenance_store(settings)
    target = settings.data_dir.parent / "PVI-backups" / (now().replace(":", "-") + "-" + uid()[:8])
    try:
        with (
            FileLock(str(settings.data_dir / "app.lock"), timeout=0),
            FileLock(str(settings.data_dir / "runtime" / "worker.lock"), timeout=0),
            FileLock(str(settings.data_dir / "runtime" / "model-gpu.lock"), timeout=0),
        ):
            maintenance().backup(store, settings.data_dir, target, locked=True)
            store.initialize()
            output({"schema": store.schema_version(), "backup": str(target)})
    finally:
        store.engine.dispose()


@artifacts_app.command("prediction-storage")
def prediction_storage(
    action: str = typer.Argument(...),
    shard_mib: int = typer.Option(64, min=16, max=256),
    config: Path | None = typer.Option(None),
):
    """Switch complete prediction payloads between pack and loose storage while offline."""
    from pvi_core.kernel.types import now
    from pvi_core.platform.adapters.prediction_maintenance import pack_predictions, reclaim_packed_sources, unpack_predictions
    from services.desktop.runtime_controller import offline

    if action not in {"pack", "compact", "unpack"}:
        raise typer.BadParameter("Use pack, compact or unpack")
    settings = load_settings(config)
    target = settings.data_dir.parent / "PVI-backups" / (now().replace(":", "-") + "-" + uid()[:8])
    with offline(settings):
        store = maintenance_store(settings)
        try:
            maintenance().backup(store, settings.data_dir, target, locked=True)
            if action in {"pack", "compact"}:
                result = pack_predictions(store, settings.data_dir, shard_mib)
                if action == "compact":
                    result.update(reclaim_packed_sources(store, settings.data_dir))
            else:
                result = unpack_predictions(store, settings.data_dir)
            output(result | {"backup": str(target)})
        finally:
            store.engine.dispose()


@artifacts_app.command("compact-thumbnails")
def compact_thumbnail_storage(config: Path | None = typer.Option(None)):
    """Back up the offline catalog and losslessly compact existing generated thumbnails."""
    from pvi_core.kernel.types import now
    from pvi_core.platform.adapters.prediction_maintenance import compact_thumbnails
    from services.desktop.runtime_controller import offline

    settings = load_settings(config)
    target = settings.data_dir.parent / "PVI-backups" / (now().replace(":", "-") + "-" + uid()[:8])
    with offline(settings):
        store = maintenance_store(settings)
        try:
            maintenance().backup(store, settings.data_dir, target, locked=True)
            output(compact_thumbnails(store, settings.data_dir) | {"backup": str(target)})
        finally:
            store.engine.dispose()


@artifacts_app.command("source-storage")
def source_storage(action: str = typer.Argument("preview"), config: Path | None = typer.Option(None)):
    """Inspect or reclaim superseded standalone source generations while offline."""
    import shutil

    from pvi_core.kernel.types import now
    from pvi_core.platform.adapters.source_storage import enable_incremental_reclaim, reclaim_reusable_pages
    from services.desktop.runtime_controller import offline

    if action not in {"preview", "reclaim"}:
        raise typer.BadParameter("Use preview or reclaim")
    settings = load_settings(config)
    with offline(settings):
        container = build(settings)
        try:
            with container.store.read() as tx:
                if action == "preview":
                    output(container.source_sets.pub.retired_publications(tx))
                    return
                if tx.connection.exec_driver_sql("PRAGMA auto_vacuum").scalar_one() != 2:
                    container.source_sets.pub.retired_publications(tx)
            target = settings.data_dir.parent / "PVI-backups" / (now().replace(":", "-") + "-" + uid()[:8])
            transaction_reserve = 512 * 1024**2
            minimum_before_backup = container.store.path.stat().st_size + transaction_reserve
            if shutil.disk_usage(settings.data_dir).free < minimum_before_backup:
                raise PVIError("DISK_FULL", "来源回收需要备份和事务余量。", 409)
            maintenance().backup(container.store, settings.data_dir, target, locked=True)
            if shutil.disk_usage(settings.data_dir).free < transaction_reserve:
                raise PVIError("DISK_FULL", "已完成备份，但剩余空间不足以回收。", 409)
            converted = enable_incremental_reclaim(container.store)
            result = reclaim_reusable_pages(container)
            output(result | {"backup": str(target), "database_rewritten": converted})
        finally:
            container.store.engine.dispose()


@artifacts_app.command("gc")
def gc(
    dry_run: bool = typer.Option(False, "--dry-run"),
    apply: bool = typer.Option(False, "--apply"),
    config: Path | None = typer.Option(None),
):
    if dry_run and apply:
        raise PVIError("CONFLICTING_OPTIONS", "Use either --dry-run or --apply", 422)
    c = build(load_settings(config))
    output(maintenance().gc_thumbnails(c.store, c.settings.data_dir, apply=apply))


@app.command("evaluate-retrieval")
def evaluate_retrieval(rankings: Path, qrels: Path, k: int = 10):
    from pvi_core.evaluation.retrieval import evaluate

    output(
        evaluate(
            json.loads(rankings.read_text(encoding="utf-8")), json.loads(qrels.read_text(encoding="utf-8")), k
        )
    )


@index_app.command("rebuild")
def index_rebuild(config: Path | None = typer.Option(None), run: bool = typer.Option(False, "--run")):
    c = build(load_settings(config))
    if not c.indexing:
        raise PVIError("ENCODER_NOT_READY", "Enable the local experimental encoder", 503)
    with c.store.write() as tx:
        job = c.indexing.queue(tx)
    if run:
        from services.worker.main import run_worker

        with FileLock(str(c.settings.data_dir / "app.lock"), timeout=0):
            run_worker(c, once=True)
        with c.store.read() as tx:
            job = c.jobs.get(tx, job["job_id"])
    output({k: v for k, v in job.items() if k not in {"lease_token", "lease_owner", "payload"}})


@index_app.command("activate")
def index_activate(generation_id: str, expected_revision: int = 0, config: Path | None = typer.Option(None)):
    c = build(load_settings(config))
    with (
        FileLock(str(c.settings.data_dir / "app.lock"), timeout=0),
        FileLock(str(c.settings.data_dir / "runtime" / "worker.lock"), timeout=0),
        FileLock(str(c.settings.data_dir / "runtime" / "model-gpu.lock"), timeout=0),
    ):
        output(c.search.activate(generation_id, expected_revision))


if __name__ == "__main__":
    app()
