"""Loopback transport for the tag workstation. Only named PVI operations are exposed."""

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import BaseModel, Field

from services.webui.file_clipboard import access_clipboard


class Command(BaseModel, extra="forbid"):
    action: str
    identity: UUID | None = None
    body: dict = Field(default_factory=dict)
    query: dict = Field(default_factory=dict)


ROUTES = {
    "digikam_import_preview": ("GET", "/api/collections/digikam/import"),
    "digikam_import_confirm": ("WRITE", "/api/collections/digikam/import"),
    "digikam_import_labels": ("GET", "/api/collections/digikam/import/labels"),
    "digikam_import_remove": ("WRITE", "/api/collections/digikam/import/{id}/remove"),
    "digikam_import_picture": ("WRITE", "/api/collections/digikam/import/{id}/picture"),
    "data_footprint": ("GET", "/api/collections/data-location/footprint"),
    "data_location": ("GET", "/api/collections/data-location"),
    "data_relocate": ("WRITE", "/api/collections/data-location/relocate"),
    "digikam_settings": ("GET", "/api/collections/digikam"),
    "tag_prediction_runs": ("GET", "/api/tags/prediction-runs"),
    "digikam_catalog_status": ("GET", "/api/collections/digikam/catalog"),
    "digikam_catalog_mode": ("WRITE", "/api/collections/digikam/catalog/{id}"),
    "digikam_catalog_items": ("GET", "/api/collections/digikam/catalog/{id}"),
    "digikam_detect": ("GET", "/api/collections/digikam/detect"),
    "digikam_save": ("WRITE", "/api/collections/digikam"),
    "background_pause": ("WRITE", "/api/system/background/pause"),
    "background_resume": ("WRITE", "/api/system/background/resume"),
    "system_logs": ("GET", "/api/system/logs"),
    "system_activity": ("GET", "/api/system/activity"),
    "log_ingest_formats": ("GET", "/api/system/logs/jobs/{id}/formats"),
    "log_ingest_failures": ("GET", "/api/system/logs/jobs/{id}/failures"),
    "log_retry_tags": ("WRITE", "/api/system/logs/jobs/{id}/retry-tags"),
    "collection": ("WRITE", "/api/collections/local"),
    "collection_preview": ("POST", "/api/collections/lifecycle/preview"),
    "collection_merge_candidates": ("GET", "/api/collections/{id}/merge-candidates"),
    "collection_confirm": ("WRITE", "/api/collections/lifecycle/confirm"),
    "collection_receipts": ("GET", "/api/collections/lifecycle"),
    "collection_receipt": ("GET", "/api/collections/lifecycle/{id}"),
    "collection_failures": ("GET", "/api/collections/lifecycle/{id}/failures"),
    "collection_retry": ("WRITE", "/api/collections/lifecycle/{id}/retry"),
    "job": ("GET", "/api/jobs/{id}"),
    "job_cancel": ("WRITE", "/api/jobs/{id}/cancel"),
    "pause_scan": ("WRITE", "/api/ingest/batches/{id}/pause"),
    "people_scan": ("WRITE", "/api/people/scan"),
    "people_import": ("WRITE", "/api/people/import"),
    "people_move_dirs": ("POST", "/api/people/move/directories"),
    "people_move_preview": ("POST", "/api/people/move/preview"),
    "people_move_confirm": ("WRITE", "/api/people/move/confirm"),
    "people_edit": ("WRITE", "/api/people/edit"),
    "people_expand_confirm": ("WRITE", "/api/people/expand/confirm"),
    "people_newcomers": ("GET", "/api/people/newcomers"),
    "people_newcomers_organize": ("WRITE", "/api/people/newcomers/organize"),
    "people_photo_preview": ("POST", "/api/people/organize-photos/preview"),
    "people_photo_organize": ("WRITE", "/api/people/organize-photos"),
    "people_photo_remove": ("WRITE", "/api/people/organize-photos/remove"),
    "files": ("GET", "/api/assets/{id}/file-actions"),
    "rename": ("WRITE", "/api/assets/{id}/rename-file"),
    "delete_file": ("WRITE", "/api/assets/{id}/delete-file"),
    "collection_automation": ("WRITE", "/api/collections/{id}/automation"),
    "collection_rename": ("WRITE", "/api/libraries/{id}/display-name"),
    "aliases": ("GET", "/api/tags/user-aliases"),
    "alias_preview": ("POST", "/api/tags/user-aliases/preview"),
    "alias_add": ("WRITE", "/api/tags/user-aliases"),
    "alias_retract": ("WRITE", "/api/tags/user-aliases/{id}/retract"),
    "libraries": ("GET", "/api/libraries"),
    "collection_scan_coverage": ("GET", "/api/collections/scan-coverage"),
    "collection_sync_status": ("GET", "/api/collections/sync-status"),
    "collection_storage": ("GET", "/api/collections/{id}/storage"),
    "collection_storage_overview": ("GET", "/api/collections/storage-overview"),
    "collection_cleanup_preview": ("POST", "/api/collections/{id}/storage/cleanup/preview"),
    "collection_cleanup_confirm": ("WRITE", "/api/collections/{id}/storage/cleanup/confirm"),
    "collection_cleanup_all_preview": ("POST", "/api/collections/all/storage/cleanup/preview"),
    "collection_cleanup_all_confirm": ("WRITE", "/api/collections/all/storage/cleanup/confirm"),
    "personal_albums": ("GET", "/api/manual-albums"),
    "personal_album_create": ("WRITE", "/api/manual-albums"),
    "personal_album_members": ("GET", "/api/manual-albums/{id}/members"),
    "personal_album_selection_basis": ("POST", "/api/browse/assets"),
    "personal_album_selection": ("WRITE", "/api/asset-selections"),
    "personal_album_selection_state": ("GET", "/api/asset-selections/{id}"),
    "personal_album_batch": ("WRITE", "/api/manual-member-batches"),
    "personal_album_batch_state": ("GET", "/api/manual-member-batches/{id}"),
    "options": ("GET", "/api/ingest/options"),
    "installed_pixai": ("WRITE", "/api/ingest/installed-pixai"),
    "installed_models": ("WRITE", "/api/ingest/installed-models"),
    "register": ("WRITE", "/api/libraries"),
    "browse": ("POST", "/api/libraries/{id}/browse"),
    "precise_start": ("WRITE", "/api/collections/{id}/tag-operations"),
    "precise_latest": ("GET", "/api/collections/{id}/tag-operations/latest"),
    "precise_status": ("GET", "/api/tag-operations/{id}"),
    "precise_command": ("WRITE", "/api/tag-operations/{id}/command"),
    "scan_request": ("WRITE", "/api/ingest/scan-requests"),
    "prepare": ("WRITE", "/api/ingest/preparations"),
    "preparation": ("GET", "/api/ingest/preparations/{id}"),
    "estimate": ("POST", "/api/ingest/preparations/{id}/estimate"),
    "queue": ("WRITE", "/api/ingest/batches"),
    "recent": ("GET", "/api/ingest/workstation/batches"),
    "batch": ("GET", "/api/ingest/batches/{id}"),
    "items": ("GET", "/api/ingest/batches/{id}/items"),
    "retry": ("WRITE", "/api/ingest/batches/{id}/retry"),
    "review": ("POST", "/api/ingest/batches/{id}/publish-preview"),
    "publish": ("WRITE", "/api/ingest/batches/{id}/publish"),
    "job_items": ("GET", "/api/jobs/{id}/items"),
}


def register_workstation(app, pvi, host, error):
    last_selection = {}

    @app.post("/api/pvi/workstation")
    def workstation(command: Command, request: Request):
        if request.headers.get("origin") != f"http://{host}":
            raise error(403, "仅本机图库页面可以操作任务。")
        if command.action == "clipboard_write":
            mode = command.body.get("mode")
            if mode not in {"copy", "cut"}:
                raise error(422, "剪贴操作无效。")
            assets = command.body.get("assets")
            if not isinstance(assets, list) or not 0 < len(assets) <= 2000 or any(not isinstance(a, str) for a in assets):
                raise error(422, "请选择 1 至 2000 张原图。")
            assets = list(dict.fromkeys(assets))
            selection = {name: command.body[name] for name in ("library_id", "directory") if name in command.body}
            rows = []
            for start in range(0, len(assets), 100):
                rows.extend(pvi.read("/api/gallery/clipboard-selection",
                                     {**selection, "assets": assets[start:start + 100]})["files"])
            marker = str(uuid4())
            paths = [row["path"] for row in rows]
            try:
                access_clipboard("write", paths=paths, mode=mode, marker=marker)
            except (OSError, ValueError, subprocess.SubprocessError):
                raise error(503, "系统文件剪贴板不可用。") from None
            last_selection["value"] = (marker, paths, mode, [{k: v for k, v in row.items() if k != "path"} for row in rows])
            return {"files": len(rows)}
        if command.action == "clipboard_paste":
            try:
                operation = str(UUID(request.headers.get("idempotency-key", "")))
            except ValueError:
                raise error(422, "缺少操作标识。") from None
            try:
                files = access_clipboard("read")
            except (OSError, ValueError, subprocess.SubprocessError):
                raise error(503, "系统文件剪贴板不可用。") from None
            paths = files["paths"]
            if not paths:
                return {"empty": True}
            current = last_selection.get("value")
            same_selection = current and current[:3] == (files.get("marker"), paths, files["mode"])
            if files.get("marker") and not same_selection:
                raise error(409, "图库的剪贴记录已过期，请重新选择原图。")
            field, values = ("sources", current[3]) if same_selection else ("external", paths)
            total = {"copied": 0, "moved": 0, "skipped": [], "errors": []}
            for start in range(0, len(values), 100):
                result = pvi.read("/api/gallery/transfer", {
                    "library_id": str(command.identity), "directory": command.body.get("directory", ""),
                    "mode": files["mode"], field: values[start:start + 100],
                }, operation=operation + "-" + str(start), timeout=300)
                for name in ("copied", "moved", "skipped", "errors"):
                    total[name] += result[name]
            return total
        if command.action == "pick_folder":
            try:
                result = subprocess.run(
                    [sys.executable, "-m", "services.webui.workstation", "--pick-folder"],
                    capture_output=True,
                    encoding="utf-8",
                    timeout=120,
                    check=True,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
            except (OSError, subprocess.SubprocessError):
                raise error(503, "无法打开系统目录选择器，请输入绝对路径。") from None
            return {"folder": result.stdout.rstrip("\r\n")}
        if command.action == "open_folder":
            directory = command.body.get("directory", "")
            if not command.identity or not isinstance(directory, str) or len(directory) > 1024:
                raise error(422, "目录范围无效。")
            library = next((row for row in pvi.read("/api/libraries")["items"]
                            if row["enabled"] and row["library_id"] == str(command.identity)), None)
            if library is None:
                raise error(404, "图库未启用。")
            try:
                root = Path(library["root"]).resolve(strict=True)
                relative = Path(directory)
                if relative.anchor or ".." in relative.parts:
                    raise error(422, "目录必须位于登记图库内。")
                target = (root / relative).resolve(strict=True)
                if not target.is_relative_to(root) or not target.is_dir():
                    raise error(422, "目录必须位于登记图库内。")
                os.startfile(str(target), "explore")
            except (AttributeError, OSError, ValueError, RuntimeError) as exc:
                raise error(503, "系统文件管理器未能打开此目录。") from exc
            return {"opened": True}
        if command.action not in ROUTES:
            if command.action in {"candidates", "save_candidates", "confirm_raw_name"}:
                fp, label = command.query.get("fp", ""), command.query.get("label", "")
                if not re.fullmatch("[a-f0-9]{64}", str(fp)) or not re.fullmatch(
                    "[A-Za-z0-9_.-]{1,128}", str(label)
                ):
                    raise error(422, "词条身份无效。")
                path = f"/api/tags/predictors/{fp}/candidate-names/{label}"
                if command.action == "candidates":
                    return pvi.read(path)
                try:
                    key = str(UUID(request.headers.get("idempotency-key", "")))
                except ValueError:
                    raise error(422, "缺少操作标识。") from None
                if command.action == "confirm_raw_name":
                    path = f"/api/tags/predictors/{fp}/confirmed-name/{label}"
                return pvi.read(path, command.body, operation=key)
            if command.action == "reveal" and command.identity:
                files = pvi.read(f"/api/assets/{command.identity}/file-actions")["files"]
                row = next((f for f in files if f["file_id"] == command.body.get("file_id")), None)
                if not row:
                    raise error(404, "登记文件已不可用。")
                try:
                    reveal_file(row["path"])
                except OSError as exc:
                    raise error(503, "Windows 文件管理器未能定位该文件。") from exc
                return {"opened": True}
            if command.action in {"reveal_ingest_failure", "reveal_log_ingest_failure"} and command.identity:
                if command.action == "reveal_log_ingest_failure":
                    lookup = f"/api/system/logs/jobs/{command.identity}/failure-file?" + urlencode({
                        "key": command.body.get("key", ""),
                    })
                else:
                    lookup = f"/api/collections/lifecycle/{command.identity}/failure-file?" + urlencode({
                        "job_id": command.body.get("job_id", ""),
                        "key": command.body.get("key", ""),
                    })
                row = pvi.read(lookup)
                try:
                    reveal_file(row["path"])
                except (AttributeError, OSError) as exc:
                    raise error(503, "Windows 文件管理器未能定位该文件。") from exc
                return {"opened": True}
            raise error(422, "未知工作站操作。")
        if command.action == "register":
            path_value = command.body.get("root")
            if not isinstance(path_value, str) or not Path(path_value).is_absolute():
                raise error(422, "请选择本机目录或输入绝对路径。")
        method, path = ROUTES[command.action]
        if "{id}" in path:
            if not command.identity:
                raise error(422, "缺少任务或图库身份。")
            path = path.format(id=command.identity)
        key = None
        if method == "WRITE":
            try:
                key = str(UUID(request.headers.get("idempotency-key", "")))
            except ValueError:
                raise error(422, "缺少有效的操作标识。") from None
        if command.action == "queue" and command.body.get("mode") != "IMPORT_ONLY" and not (
            command.body.get("mode") == "IMPORT_AND_TAGS"
            and isinstance(command.body.get("expected_source_context"), dict)
            and command.body["expected_source_context"].get("review_sources")
        ):
            raise error(422, "工作站需要显式预检模型和手动发布。")
        if command.query:
            path += "?" + urlencode(command.query)
        long_merge = (command.action in {"collection_preview", "collection_confirm"}
                      and command.body.get("action") == "merge")
        result = pvi.read(
            path,
            None if method == "GET" else command.body,
            operation=key,
            timeout=660 if long_merge else 180 if command.action in {
                "estimate", "queue", "review", "publish", "retry", "installed_models", "installed_pixai", "people_move_confirm", "data_footprint",
                "collection_cleanup_preview", "collection_cleanup_confirm",
                "collection_cleanup_all_preview", "collection_cleanup_all_confirm",
            } else 30,
        )
        return result


def reveal_file(path):
    import ctypes

    initialized = False
    item = ctypes.c_void_p()
    try:
        try:
            ctypes.oledll.ole32.CoInitializeEx(None, 2)
            initialized = True
        except OSError as exc:
            if exc.winerror != -2147417850:  # Thread already initialized in another apartment.
                raise
        ctypes.oledll.shell32.SHParseDisplayName(ctypes.c_wchar_p(path), None, ctypes.byref(item), 0, None)
        ctypes.oledll.shell32.SHOpenFolderAndSelectItems(item, 0, None, 0)
    finally:
        if item.value:
            ctypes.windll.ole32.CoTaskMemFree(item)
        if initialized:
            ctypes.windll.ole32.CoUninitialize()


if __name__ == "__main__" and sys.argv[1:] == ["--pick-folder"]:
    import tkinter as tk
    from tkinter.filedialog import askdirectory

    window = tk.Tk()
    window.withdraw()
    window.attributes("-topmost", True)
    try:
        print(askdirectory(parent=window, title="选择要登记的本机图库文件夹", mustexist=True))
    finally:
        window.destroy()
