from sqlalchemy import text

from pvi_core.kernel.organization import read_event, validate_history
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import PVIError, now, uid

RATING_UNSET = object()


class AssetOrganization:
    def __init__(self, store):
        self.store = store

    def validate_watermark(self, tx):
        try:
            revision = self.store.revision(tx, "asset_user")
        except (PVIError, ValueError, TypeError) as exc:
            raise PVIError("ORGANIZATION_CORRUPT", "收藏备注水位损坏，请恢复有效备份", 409) from exc
        count = tx.connection.execute(text("SELECT count(*) FROM asset_organization_events")).scalar_one()
        require(revision == count, "ORGANIZATION_CORRUPT", "收藏备注水位与历史不一致，请恢复有效备份")

    def current(self, tx, asset_id):
        self.validate_watermark(tx)
        require(
            tx.connection.execute(
                text("SELECT 1 FROM assets WHERE asset_id=:a AND retired_at IS NULL"), {"a": asset_id}
            ).scalar(),
            "ASSET_NOT_FOUND",
            status=404,
        )
        rows = tx.connection.execute(
            text("SELECT * FROM asset_organization_events WHERE asset_id=:a ORDER BY revision"),
            {"a": asset_id},
        ).mappings()
        event = validate_history(rows)
        return (
            event
            if event
            else {
                "asset_id": asset_id,
                "revision": 0,
                "favorite": False,
                "note": "",
                "event_id": None,
                "previous_event_id": None,
            }
        )

    def save(self, tx, asset_id, expected, favorite=None, note=None, undo_event=None, rating=RATING_UNSET):
        old = self.current(tx, asset_id)
        require(
            old["revision"] == expected, "REVISION_CONFLICT", "图片个人状态已被其他页面修改，请刷新后再保存"
        )
        favorite = old["favorite"] if favorite is None else favorite
        note = old["note"] if note is None else note
        rating = old.get("rating") if rating is RATING_UNSET else rating
        kind = "SET"
        if undo_event is not None:
            require(old["event_id"] == undo_event and expected > 0, "UNDO_CONFLICT")
            kind = "UNDO"
            before = {"favorite": False, "note": ""}
            if old["previous_event_id"]:
                row = (
                    tx.connection.execute(
                        text("SELECT * FROM asset_organization_events WHERE event_id=:e"),
                        {"e": old["previous_event_id"]},
                    )
                    .mappings()
                    .first()
                )
                require(row is not None, "ORGANIZATION_CORRUPT")
                before = read_event(row)
                require(
                    before["asset_id"] == asset_id and before["revision"] == expected - 1,
                    "ORGANIZATION_CORRUPT",
                )
            favorite, note = before["favorite"], before["note"]
            rating = before.get("rating")
        require(
            type(favorite) is bool
            and isinstance(note, str)
            and len(note) <= 4000
            and (rating is None or type(rating) is int and 1 <= rating <= 5),
            "VALIDATION_ERROR",
            status=422,
        )
        event = {
            "format_version": 2 if rating is not None else 1,
            "event_id": uid(),
            "asset_id": asset_id,
            "revision": expected + 1,
            "previous_event_id": old["event_id"],
            "kind": kind,
            "favorite": favorite,
            "note": note,
            "created_at": now(),
        }
        if rating is not None:
            event["rating"] = rating
        tx.connection.execute(
            text(
                "INSERT INTO asset_organization_events VALUES(:event_id,:asset_id,:revision,:previous_event_id,:data,:hash)"
            ),
            event | {"data": canonical(event), "hash": checksum(event)},
        )
        self.store.bump(tx, "asset_user")
        # Audit only identity/revision, never the private note body.
        self.store.audit(tx, "assets.organization", asset_id, {"revision": event["revision"], "kind": kind})
        return event
