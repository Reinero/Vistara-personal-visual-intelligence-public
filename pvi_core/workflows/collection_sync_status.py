"""Share collection watcher observations without writing to the catalogue."""

import json
import os
from pathlib import PurePosixPath

from pvi_core.kernel.types import uid

STATUS_FILE = "collection-sync.json"
MAX_STATUS_BYTES = 2 * 1024**2
VISIBLE_DIRECTORIES = 4


def directory_scope(paths):
    if paths is None:
        return {"whole_collection": True, "directories": [], "directory_count": 0}
    directories = set()
    for path in paths:
        name = PurePosixPath(path.replace("\\", "/"))
        if name.parts and not name.anchor and ".." not in name.parts:
            directories.add(name.parent.as_posix())
    return {"whole_collection": False, "directories": sorted(directories)[:VISIBLE_DIRECTORIES],
            "directory_count": len(directories)}


def save_sync_status(data_dir, epoch, items):
    path = data_dir / "runtime" / STATUS_FILE
    path.parent.mkdir(exist_ok=True)
    staged = path.with_name(STATUS_FILE + "." + uid() + ".tmp")
    try:
        with staged.open("x", encoding="utf-8") as stream:
            json.dump({"epoch": epoch, "items": items}, stream, ensure_ascii=True)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def read_sync_status(data_dir, epoch):
    try:
        with (data_dir / "runtime" / STATUS_FILE).open("rb") as stream:
            data = stream.read(MAX_STATUS_BYTES + 1)
        if len(data) <= MAX_STATUS_BYTES:
            snapshot = json.loads(data)
            if isinstance(snapshot, dict) and snapshot.get("epoch") == epoch and isinstance(snapshot.get("items"), dict):
                return snapshot["items"]
    except (OSError, ValueError):
        pass
    return {}
