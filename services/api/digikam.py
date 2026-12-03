import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from uuid import UUID

from fastapi import Query, Request
from fastapi.responses import Response
from pydantic import Field, StrictBool
from sqlalchemy import text

from pvi_core.assets.adapters.digikam_catalog import disk_stamp, path_key
from pvi_core.assets.adapters.digikam_thumbnails import MAX_BLOB
from pvi_core.kernel.tag_types import require
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import StrictModel
from pvi_core.workflows.digikam_import import preview, queue, remove
from pvi_core.workflows.digikam_thumbnail_reuse import ensure


class DigiKamSelection(StrictModel):
    enabled: StrictBool
    thumbnail_database: str = Field(default="", max_length=2048)


class CatalogMode(StrictModel):
    enabled: StrictBool


class ImportSelection(StrictModel):
    preview: str = Field(min_length=64, max_length=64)
    root_id: int
    library_id: UUID | None = None


class ImportPicture(StrictModel):
    path: str = Field(min_length=1, max_length=4096)


def register_digikam(app, container, mutate):
    settings = container.assets.files.digikam_settings

    @app.get("/api/collections/digikam/import")
    def import_preview():
        with container.store.read() as tx:
            return preview(container, tx)

    @app.post("/api/collections/digikam/import")
    def import_confirm(body: ImportSelection, request: Request):
        def apply(tx):
            current = preview(container, tx)
            require(current["preview"] == body.preview, "DIGIKAM_IMPORT_STALE", "请重新预览合集映射。", status=409)
            job = queue(container, tx, current, body.root_id, str(body.library_id) if body.library_id else None)
            return 202, {"job_id": job["job_id"], "state": job["state"]}

        return mutate(request, apply)

    @app.get("/api/collections/digikam/import/labels")
    def imported_labels(q: str = Query(default="", max_length=128)):
        with container.store.read() as tx:
            rows = tx.connection.execute(text("""
                SELECT DISTINCT t.tag_key,t.label FROM digikam_import_tags t
                JOIN libraries l USING(library_id)
                JOIN digikam_import_assets d USING(library_id,image_id)
                JOIN asset_visibility v ON v.asset_id=d.asset_id
                JOIN asset_files f ON f.file_id=d.file_id AND f.asset_id=d.asset_id AND f.library_id=d.library_id
                JOIN assets a ON a.asset_id=d.asset_id
                WHERE l.enabled=1 AND l.retired_at IS NULL AND v.hidden=0 AND f.status='AVAILABLE'
                  AND a.retired_at IS NULL AND instr(pvi_casefold(t.label),pvi_casefold(:q))>0
                ORDER BY t.label,t.tag_key LIMIT 50
            """), {"q": q})
            return {"items": [dict(row) for row in rows.mappings()]}

    @app.post("/api/collections/digikam/import/{identity}/remove")
    def remove_import(identity: UUID, request: Request):
        def apply(tx):
            remove(container, tx, str(identity))
            return 200, {"library_id": str(identity)}

        return mutate(request, apply)

    @app.post("/api/collections/digikam/import/{identity}/picture")
    def materialize_picture(identity: UUID, body: ImportPicture, request: Request):
        def apply(tx):
            lib = str(identity)
            root = Path(library(tx, lib)["root"])
            path = Path(body.path)
            require(path.is_absolute() and path.is_relative_to(root), "DIGIKAM_MAPPING_INVALID", status=409)
            require(not container.jobs.busy(tx, lib), "LIBRARY_BUSY", "请等待当前合集任务完成。", status=409)
            values = {"lib": lib, "path": path_key(path)}
            previous = tx.connection.execute(text("""
                SELECT status FROM asset_files WHERE library_id=:lib AND normalized_path=:path
            """), values).scalar()
            require(previous is None, "DIGIKAM_ALREADY_RECORDED",
                    "这张图片已有入库失败记录，请在原任务中查看或重试。"
                    if previous == "UNREADABLE" else "这张图片已有 PVI 登记。",
                    status=409)
            row = tx.connection.execute(text("""
                SELECT d.size,d.mtime_ns FROM digikam_catalog_files d JOIN digikam_import_sources USING(library_id)
                WHERE d.library_id=:lib AND d.path=:path
            """), values).first()
            stamp = disk_stamp(path)
            require(row and stamp and tuple(row) == stamp, "DIGIKAM_IMPORT_STALE",
                    "图片已变化，请重新导入清单。", status=409)
            job = container.workflows.queue(tx, lib, catalog_only=True, digikam_materialize=True,
                                            changes={"upsert": {path.relative_to(root).as_posix(): list(stamp)},
                                                     "missing": []})
            return 202, {"job_id": job["job_id"]}

        return mutate(request, apply)

    @app.get("/api/collections/digikam")
    def current():
        with container.store.read() as tx:
            return settings.describe(tx)

    @app.get("/api/collections/digikam/detect")
    def detect():
        return settings.detect()

    @app.post("/api/collections/digikam")
    def save(body: DigiKamSelection, request: Request):
        def apply(tx):
            database = settings.validate(body.enabled, body.thumbnail_database)
            settings.save(tx, body.enabled, database)
            ensure(container, tx, retry=True)
            return 200, settings.describe(tx)

        response = mutate(request, apply)
        settings.refresh_adapter()
        return response

    def library(tx, identity):
        row = container.assets.library(tx, identity)
        if not row["enabled"] or row.get("retired_at"):
            raise PVIError("LIBRARY_DISABLED", "合集未启用。", 409)
        return row

    @app.get("/api/collections/digikam/catalog")
    def catalog_status():
        with container.store.read() as tx:
            return {"libraries": dict(tx.connection.execute(text(
                "SELECT library_id,initialized FROM digikam_collections"
            )).all()), "imported": tx.connection.execute(text(
                "SELECT library_id FROM digikam_import_sources"
            )).scalars().all()}

    @app.post("/api/collections/digikam/catalog/{identity}")
    def configure_catalog(identity: UUID, body: CatalogMode, request: Request):
        identity = str(identity)

        def apply(tx):
            library(tx, identity)
            require(not tx.connection.execute(text("SELECT 1 FROM digikam_import_sources WHERE library_id=:lib"),
                                              {"lib": identity}).scalar(), "DIGIKAM_MAPPING_MANAGED",
                    "请使用「撤销 digiKam 导入」恢复配置。", status=409)
            if container.jobs.busy(tx, identity):
                raise PVIError("LIBRARY_BUSY", "请在当前合集的扫描完成后更改设置。", 409)
            values = {"lib": identity}
            if body.enabled:
                enabled, database = settings.selection(tx)
                if not enabled:
                    raise PVIError("DIGIKAM_NOT_ENABLED", "请先在「合集」中启用 digiKam 缩略图。", 409)
                settings.catalog_database(database)
                tx.connection.execute(text(
                    "INSERT OR IGNORE INTO digikam_collections(library_id) VALUES(:lib)"
                ), values)
            else:
                tx.connection.execute(text("DELETE FROM digikam_collections WHERE library_id=:lib"), values)
            job = container.workflows.queue(tx, identity, catalog_only=True)
            return 200, {"enabled": body.enabled, "job_id": job["job_id"]}

        return mutate(request, apply)

    @app.get("/api/collections/digikam/catalog/{identity}")
    def catalog(identity: UUID, after: str = Query("", max_length=4096)):
        identity = str(identity)
        with container.store.read() as tx:
            root = Path(library(tx, identity)["root"])
            ready = tx.connection.execute(text(
                "SELECT initialized FROM digikam_collections WHERE library_id=:lib"
            ), {"lib": identity}).scalar()
            if ready is None:
                raise PVIError("DIGIKAM_NOT_ENABLED", "此合集尚未启用清单复用。", 409)
            rows = tx.connection.execute(text("""
                SELECT * FROM (
                    SELECT d.path, d.name, d.size, d.mtime_ns, NULL AS asset
                    FROM digikam_catalog_files d WHERE d.library_id=:lib AND d.path>:after AND NOT EXISTS (
                        SELECT 1 FROM asset_files f WHERE f.library_id=d.library_id AND f.normalized_path=d.path)
                    UNION ALL
                    SELECT f.normalized_path, NULL, f.size, f.mtime_ns, f.asset_id
                    FROM asset_files f JOIN asset_visibility v USING(asset_id)
                    WHERE f.library_id=:lib AND f.normalized_path>:after AND f.status='AVAILABLE' AND v.hidden=0
                ) ORDER BY path LIMIT 43
            """), {"lib": identity, "after": after}).all()
        items = []
        for path, name, size, stamp, asset in rows[:42]:
            source = Path(path)
            if asset or (source.is_relative_to(root) and disk_stamp(source) == (size, stamp)):
                items.append({"path": path, "name": name or source.name, "asset_id": asset})
        return {"ready": bool(ready), "items": items, "next": rows[41].path if len(rows) == 43 else None}

    @app.get("/api/collections/digikam/catalog/{identity}/thumbnail")
    def catalog_thumbnail(identity: UUID, path: str = Query(max_length=4096)):
        with container.store.read() as tx:
            root = Path(library(tx, str(identity))["root"])
            row = tx.connection.execute(text("""
                SELECT d.size,d.mtime_ns,d.unique_hash FROM digikam_catalog_files d
                WHERE d.library_id=:lib AND d.path=:path AND NOT EXISTS (
                    SELECT 1 FROM asset_files f WHERE f.library_id=d.library_id AND f.normalized_path=d.path)
            """), {"lib": str(identity), "path": path}).first()
        requested = Path(path)
        reader = settings.adapter()
        if reader and row and requested.is_relative_to(root) and disk_stamp(requested) == (row.size, row.mtime_ns):
            try:
                with reader.connect() as db:
                    thumb = db.execute("""SELECT t.id,t.data,t.orientationHint,t.modificationDate
                        FROM UniqueHashes u JOIN Thumbnails t ON t.id=u.thumbId
                        WHERE u.uniqueHash=? AND u.fileSize=? AND length(t.data) BETWEEN 24 AND ?""",
                        (row.unique_hash, row.size, MAX_BLOB)).fetchone()
                if thumb and round(datetime.fromisoformat(thumb[3]).timestamp() * 1000) == row.mtime_ns // 1_000_000:
                    digest = hashlib.sha256(thumb[1]).hexdigest()
                    edge = container.settings.images.thumbnail_size
                    raw = reader.read(f"digikam-v1-{edge}/{'0' * 64}-{thumb[0]}-{digest}-{thumb[2] or 1}.png")
                    if raw is not None:
                        return Response(raw, media_type="image/png", headers={"Cache-Control": "no-store"})
            except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
                pass
        raise PVIError("THUMBNAIL_NOT_READY", "暂无匹配的 digiKam 缩略图。", 404)
