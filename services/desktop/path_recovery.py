"""Offline desktop path recovery; worker/API locks precede every catalog operation."""

import json
import os
from contextlib import contextmanager
from pathlib import Path

from pvi_core.bootstrap.container import build
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError, uid
from pvi_core.platform.file_safety import directory_guard, has_link
from services.desktop.runtime_controller import offline

OPERATION_PATH = "/desktop/path-recovery"


class PathRecoveryController:
    def __init__(self, settings):
        self.settings = settings.model_copy(deep=True)

    @contextmanager
    def opened(self):
        with offline(self.settings):
            c = build(self.settings)
            try:
                yield c
            finally:
                c.store.engine.dispose()

    def libraries(self):
        with self.opened() as c, c.store.read() as tx:
            return c.assets.libraries(tx)

    @staticmethod
    def guard(c, tx):
        active = c.jobs.active_jobs(tx)
        if active:
            raise PVIError(
                "PATH_RECOVERY_JOBS_PENDING",
                "仍有排队或运行任务，请启动服务完成或取消后再停止服务进行恢复",
                409,
                jobs=active,
            )
        require(
            not c.scopes.active_tag_intent(tx) and not c.scopes.active_batch(tx),
            "PATH_RECOVERY_HANDOFF_PENDING",
            "仍有待恢复的导入交接，请先恢复或取消原批次",
        )

    @staticmethod
    def overlap(c, tx, library_id, target):
        root = Path(target)
        for library in c.assets.libraries(tx):
            if library["library_id"] != library_id:
                other = Path(library["root"])
                require(not (root.is_relative_to(other) or other.is_relative_to(root)), "LIBRARY_OVERLAP")

    def diagnose(self, library_id):
        with self.opened() as c:
            with c.store.read() as tx:
                data = c.assets.path_recovery_snapshot(tx, library_id)
            try:
                with c.assets.verify_root_mapping(data, data["library"]["root"]) as result:
                    return result | {"library": data["library"], "root_state": "REACHABLE", "read_only": True}
            except PVIError as exc:
                return {
                    "library": data["library"],
                    "root_state": "UNAVAILABLE",
                    "reason_code": exc.code,
                    "file_count": len(data["files"]),
                    "items": [],
                    "counts": {},
                    "read_only": True,
                }

    def preview(self, library_id, target_root):
        with self.opened() as c:
            with c.store.read() as tx:
                self.guard(c, tx)
                data = c.assets.path_recovery_snapshot(tx, library_id)
                target = c.assets.validate_root(target_root)
                self.overlap(c, tx, library_id, target)
            with c.assets.verify_root_mapping(data, str(target)) as result:
                return {
                    "version": 1,
                    "snapshot": data,
                    "mapping": result,
                    "preview_checksum": checksum({"snapshot": data, "mapping": result}),
                }

    def apply(self, preview, operation_key):
        require(isinstance(preview, dict) and preview.get("version") == 1, "PATH_RECOVERY_PREVIEW_INVALID")
        data, mapping = preview["snapshot"], preview["mapping"]
        require(
            preview["preview_checksum"] == checksum({"snapshot": data, "mapping": mapping}),
            "PATH_RECOVERY_PREVIEW_INVALID",
        )
        payload = {
            "library_id": data["library"]["library_id"],
            "preview_checksum": preview["preview_checksum"],
        }
        with self.opened() as c:
            replay = c.store.replay("POST", OPERATION_PATH, operation_key, payload)
            if replay:
                return replay[1]
            with c.store.read() as tx:
                self.guard(c, tx)
                require(
                    checksum(c.assets.path_recovery_snapshot(tx, payload["library_id"])) == checksum(data),
                    "PATH_RECOVERY_STALE",
                    "预检后图库登记发生变化，请重新预检",
                )
                self.overlap(c, tx, payload["library_id"], mapping["target_root"])
            require(mapping["can_apply"], "PATH_RECOVERY_INCOMPLETE", "存在缺失或内容冲突，未更改登记")
            with c.assets.verify_root_mapping(data, mapping["target_root"]) as verified:
                require(
                    verified["mapping_checksum"] == mapping["mapping_checksum"],
                    "PATH_RECOVERY_STALE",
                    "目标文件或目录身份已变化，请重新预检",
                )

                def update(tx):
                    self.guard(c, tx)
                    return 200, c.assets.relocate_root(tx, data, verified) | {"operation_key": operation_key}

                return c.store.mutate("POST", OPERATION_PATH, operation_key, payload, update)[1]

    def resolve(self, operation_key):
        require(isinstance(operation_key, str) and 0 < len(operation_key) <= 128, "IDEMPOTENCY_KEY_REQUIRED")
        with self.opened() as c:
            return c.store.resolve("POST", OPERATION_PATH, operation_key)

    def remember(self, operation_key):
        """Persist only the lookup key, never source paths or preview file lists."""
        with offline(self.settings):
            path = self.settings.data_dir / "runtime/path-recovery-pending.json"
            require(not has_link(path), "DATA_DIRECTORY_UNSAFE")
            with directory_guard(path.parent):
                temp = path.with_name(uid() + ".tmp")
                created = False
                try:
                    with temp.open("x", encoding="utf-8") as stream:
                        created = True
                        json.dump({"operation_key": operation_key}, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    temp.replace(path)
                finally:
                    if created:
                        temp.unlink(missing_ok=True)

    def remembered(self):
        with offline(self.settings):
            path = self.settings.data_dir / "runtime/path-recovery-pending.json"
            if not path.exists():
                return ""
            require(not has_link(path) and path.stat().st_size <= 1024, "DATA_DIRECTORY_UNSAFE")
            with directory_guard(path.parent):
                value = json.loads(path.read_text(encoding="utf-8"))
            key = value.get("operation_key")
            require(isinstance(key, str) and 0 < len(key) <= 128, "DATA_DIRECTORY_UNSAFE")
            return key
