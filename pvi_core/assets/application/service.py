from contextlib import ExitStack, contextmanager
from pathlib import Path

from pvi_core.assets.public import AssetRepository, ImageFiles
from pvi_core.assets.raster import INLINE_SOURCE_BYTES
from pvi_core.kernel.types import PVIError
from pvi_core.platform.public import Store


class Assets:
    def root_recovered_since(self, tx, library_id, revision):
        return any(
            row["data"].get("library_revision", 0) > revision
            for row in self.store.audit_history(tx, library_id, ["assets.root_relocation"])
        )

    def path_recovery_snapshot(self, tx, library_id):
        return self.repository.path_recovery_snapshot(tx, library_id)

    def verify_root_mapping(self, snapshot, target_root, *, max_seconds=None, pin_files=True, evidence=None):
        return self.files.verify_root_mapping(snapshot, target_root, max_seconds=max_seconds, pin_files=pin_files, evidence=evidence)

    def relocate_root(self, tx, expected, verified):
        return self.repository.relocate_root(tx, expected, verified)

    def rendition_recipe(self, name):
        return self.files.rendition_recipe(name)

    def rendition_metadata(self, sha, name):
        return self.files.rendition_metadata(sha, name)

    def rendition_content(self, sha, name):
        return self.files.rendition_content(sha, name)

    def generate_rendition(self, raw, sha, name, guard, *, frozen=None, on_preview=None):
        return self.files.generate_rendition(raw, sha, name, guard, frozen=frozen, on_preview=on_preview)

    def navigation_file(self, tx, item, sha256):
        from pvi_core.kernel.tag_types import require

        data = self.repository.detail(tx, item["asset_id"])
        require(not data["hidden"] and data["sha256"] == sha256, "NAVIGATION_STALE")
        entry = next((f for f in data["files"] if f["file_id"] == item["file_id"]), None)
        require(entry is not None, "NAVIGATION_CURRENT_UNAVAILABLE")
        library = self.repository.library(tx, item["library_id"])
        require(
            entry["library_id"] == item["library_id"]
            and entry["revision"] == item["file_revision"]
            and library["revision"] == item["library_revision"]
            and library["enabled"]
            and entry["status"] == "AVAILABLE",
            "NAVIGATION_STALE",
        )
        return {"path": entry["normalized_path"], "root": library["root"], "sha256": sha256, "size": entry["size"]}

    def navigation_content(self, binding):
        return self.files.content(Path(binding["path"]), Path(binding["root"]), binding["sha256"])

    def verify_navigation_source(self, binding):
        if binding.get("size", 0) <= INLINE_SOURCE_BYTES:
            self.navigation_content(binding)
        else:
            self.files.stream_source(
                Path(binding["path"]), Path(binding["root"]), self.files.source_limit("preview"),
                expected=binding["sha256"],
            )

    @contextmanager
    def navigation_source(self, binding, *, disk_only=False):
        with self.files.processing_input(
            Path(binding["path"]), Path(binding["root"]), "preview", expected=binding["sha256"], disk_only=disk_only
        ) as (source, _):
            yield source

    @contextmanager
    def prediction_source(self, asset_id, *, library_id=None):
        with self.store.read() as tx:
            data = self.repository.detail(tx, asset_id)
        files = [
            entry for entry in data["files"] if entry["enabled"] and entry["status"] == "AVAILABLE"
            and (library_id is None or entry["library_id"] == library_id)
        ]
        maximum = self.files.source_limit("tag")
        if files and files[0]["size"] > maximum:
            raise PVIError("PREDICTION_INPUT_UNSUPPORTED", "源文件超过标签读取限额。", 422)
        if library_id is None and (not files or files[0]["size"] <= INLINE_SOURCE_BYTES):
            raw, _ = self.original(asset_id)
            yield raw
            return
        last_error = None
        for entry in files:
            with ExitStack() as stack:
                try:
                    source, _ = stack.enter_context(self.files.processing_input(
                        Path(entry["normalized_path"]), Path(entry["root"]), "tag", expected=data["sha256"]
                    ))
                except PVIError as exc:
                    last_error = exc
                    if exc.code in {"ASSET_CONTENT_CHANGED", "ASSET_FILE_MISSING", "CHANGED_DURING_READ"}:
                        with self.store.write() as tx:
                            self.repository.invalidate(tx, entry["file_id"], exc.code)
                    continue
                yield source
                return
        raise last_error or PVIError("ASSET_FILE_MISSING", "没有可用的原图副本。", 404)

    def freeze_selection(self, tx, data):
        return self.repository.freeze_selection(tx, data)

    def member_selection_status(self, tx, items):
        return self.repository.member_selection_status(tx, items)

    def organization_selection_status(self, tx, items):
        return self.repository.organization_selection_status(tx, items)

    def selection_status(self, tx, items):
        return self.repository.selection_status(tx, items)

    def browse(self, tx, body):
        return self.repository.browse(tx, body)

    def stream_browse(self, tx, body):
        return self.repository.stream_browse(tx, body)

    def browse_candidates(self, tx, body, ids):
        return self.repository.browse_candidates(tx, body, ids)

    def browse_navigation(self, tx, body, navigation):
        return self.repository.browse_navigation(tx, body, navigation)

    def directories(self, tx, *args):
        return self.repository.directories(tx, *args)

    def organization(self, tx, asset_id):
        return self.repository.organization_current(tx, asset_id)

    def organize(self, tx, asset_id, **kwargs):
        return self.repository.organize(tx, asset_id, **kwargs)

    def personal_library(self, tx, *args):
        return self.repository.personal_library(tx, *args)

    def rating_history_scope(self, tx, rating, start_ns, before_ns):
        return self.repository.rating_history_scope(tx, rating, start_ns, before_ns)

    def rating_history_events(self, tx, asset_id, rating, start_ns, before_ns, offset, limit):
        return self.repository.rating_history_events(tx, asset_id, rating, start_ns, before_ns, offset, limit)

    def path_state(self, tx, library_id, path):
        return self.repository.path_state(tx, library_id, path)

    def invalidate_revision(self, tx, file_id, revision, code):
        return self.repository.invalidate_revision(tx, file_id, revision, code)

    def verify_annotation_preview(self, asset_id, kind):
        import io

        from PIL import Image

        try:
            raw = self.original(asset_id)[0] if kind == "ORIGINAL" else self.thumbnail(asset_id)
            with Image.open(io.BytesIO(raw)) as image:
                image.verify()
        except (PVIError, OSError, ValueError) as exc:
            raise PVIError(
                "PREVIEW_NOT_AVAILABLE", "当前预览不可用或已改变，请重新加载后评分；也可跳过", 409
            ) from exc
        with self.store.read() as tx:
            record = self.repository.detail(tx, asset_id)
        return {"asset_id": asset_id, "sha256": record["sha256"], "kind": kind}

    def annotation_availability(self, tx, ids):
        return self.repository.annotation_availability(tx, ids)

    def __init__(self, store: Store, repository: AssetRepository, files: ImageFiles):
        self.store, self.repository, self.files = store, repository, files

    def register(self, tx, root, name):
        return self.repository.register(tx, self.files.validate_root(root), name)

    def library(self, tx, identity):
        return self.repository.library(tx, identity)

    def inspect(self, path, root, *, warm_display=True, defer_thumbnail=False):
        if defer_thumbnail and not warm_display:
            return self.files.inspect(path, root, warm_display=False, defer_thumbnail=True,
                                      existing_thumbnail=self.thumbnail_for_digest)
        return self.files.inspect(path, root, warm_display=warm_display, defer_thumbnail=defer_thumbnail)

    def thumbnail_for_digest(self, digest):
        with self.store.read() as tx:
            return self.repository.thumbnail_for_digest(tx, digest)

    def libraries(self, tx):
        return self.repository.libraries(tx)

    def validate_root(self, root):
        return self.files.validate_root(root)

    def walk(self, root, *, with_stat=False, stopping=None):
        if stopping is not None:
            return self.files.walk(root, with_stat=with_stat, stopping=stopping)
        return self.files.walk(root, with_stat=True) if with_stat else self.files.walk(root)

    def detail(self, tx, asset_id):
        return self.repository.detail(tx, asset_id)

    def list_assets(self, tx, *args):
        return self.repository.list_assets(tx, *args)

    def stream_assets(self, tx, library_ids, hidden, sort):
        return self.repository.list_assets(tx, library_ids, hidden, sort, None, 0, stream=True)

    def set_enabled(self, tx, *args):
        return self.repository.set_enabled(tx, *args)

    def record(self, tx, *args):
        return self.repository.record(tx, *args)

    def failed_file(self, tx, *args, **kwargs):
        return self.repository.failed_file(tx, *args, **kwargs)

    def ingest_source_budget(self):
        return self.files.source_budget("ingest")

    def finish_scan(self, tx, *args):
        return self.repository.finish_scan(tx, *args)

    def reuse(self, tx, library_id, path, scan_id, *, stamp=None, mark_seen=True):
        """Use metadata only for an unchanged, previously verified file."""
        identity = self.repository.reuse(tx, library_id, path, scan_id, stamp=stamp, mark_seen=mark_seen)
        if identity:
            info = self.repository.detail(tx, identity)
            try:
                self.files.thumbnail(info["thumbnail_ref"])
            except (PVIError, OSError, TypeError):
                return None
        return identity

    def seen(self, tx, library_id, path, scan_id):
        self.repository.seen(tx, library_id, path, scan_id)

    def original(self, asset_id):
        with self.store.read() as tx:
            data = self.repository.detail(tx, asset_id)
        last_error = None
        for entry in data["files"]:
            if not entry["enabled"] or entry["status"] != "AVAILABLE":
                continue
            try:
                raw = self.files.content(Path(entry["normalized_path"]), Path(entry["root"]), data["sha256"])
                from pvi_core.assets.raster import MIME

                return raw, MIME[data["format"]]
            except PVIError as exc:
                last_error = exc
                if exc.code != "FILE_TOO_LARGE":
                    with self.store.write() as tx:
                        self.repository.invalidate(tx, entry["file_id"], exc.code)
        raise last_error or PVIError("ASSET_FILE_MISSING", "No available original file", 404)

    def thumbnail(self, asset_id, *, browsable=False):
        with self.store.read() as tx:
            asset = self.repository.detail(tx, asset_id)
            if browsable and (
                asset["hidden"] or not any(f["enabled"] and f["status"] == "AVAILABLE" for f in asset["files"])
            ):
                raise PVIError("ASSET_NOT_FOUND", "图像不在当前图库。", 404)
        ref = asset["thumbnail_ref"]
        if not ref:
            raise PVIError("THUMBNAIL_NOT_READY", "Thumbnail not ready", 404)
        try:
            return self.files.thumbnail(ref)
        except PVIError as exc:
            from pvi_core.assets.adapters.digikam_thumbnails import REF

            if exc.code != "THUMBNAIL_NOT_READY" or not REF.fullmatch(ref):
                raise
            for entry in asset["files"]:
                if entry["enabled"] and entry["status"] == "AVAILABLE":
                    try:
                        return self.files.rebuild_digikam_thumbnail(
                            ref, Path(entry["normalized_path"]), Path(entry["root"]), asset["sha256"]
                        )
                    except PVIError as fallback:
                        if fallback.code not in {
                            "ASSET_FILE_MISSING", "ASSET_CONTENT_CHANGED", "CHANGED_DURING_READ",
                            "PATH_OUTSIDE_LIBRARY", "FILE_TOO_LARGE",
                        }:
                            raise
            raise

    def legacy_metadata(self, asset_id, formats, library_ids=None):
        from pvi_core.assets.adapters.legacy_metadata import read_legacy

        with self.store.read() as tx:
            data = self.repository.detail(tx, asset_id)
        # Pick one stable file instance; never merge unrelated sidecars across copies.
        entries = sorted(
            (
                f
                for f in data["files"]
                if f["enabled"]
                and f["status"] == "AVAILABLE"
                and (not library_ids or f["library_id"] in library_ids)
            ),
            key=lambda f: f["file_id"],
        )
        if not entries:
            raise PVIError("ASSET_FILE_MISSING", "无可用原图", 404)
        entry = entries[0]
        path = Path(entry["normalized_path"])
        root = Path(entry["root"])
        raw = self.files.content(path, root, data["sha256"])
        return read_legacy(raw, path, root, formats)

    def replay_legacy_metadata(self, payload):
        from pvi_core.assets.adapters.legacy_metadata import replay_payload

        return replay_payload(payload)

    def tag_snapshot(self, tx):
        return self.repository.tag_snapshot(tx)

    def source_publication_selection(self, tx, libraries, include_hidden, limit):
        return self.repository.source_publication_selection(tx, libraries, include_hidden, limit)
