"""Manual album use cases; all mutations stay inside the owner's transaction."""

from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError


class ManualAlbums:
    def __init__(self, store, assets, records, enabled):
        self.store, self.assets, self.records, self.enabled = store, assets, records, enabled

    def available(self):
        require(self.enabled(), "CAPABILITY_DISABLED", status=503)

    @staticmethod
    def offset(cursor, signature, count):
        if not cursor:
            return 0
        try:
            digest, raw = cursor.split(":")
            require(digest == signature and raw.isdigit() and int(raw) <= count, "CURSOR_STALE")
            return int(raw)
        except (ValueError, TypeError) as exc:
            raise PVIError("CURSOR_STALE", "相册分页已过时，请刷新", 409) from exc

    def qualification(self, tx, members):
        return self.assets.annotation_availability(tx, [m["asset_id"] for m in members])

    @staticmethod
    def eligibility(member, data):
        if not data or data["sha256"] != member["sha256"]:
            return "CONTENT_CHANGED"
        if data["hidden"]:
            return "HIDDEN"
        return "AVAILABLE" if data["readable"] else "FILE_UNAVAILABLE"

    def get(self, tx, identity):
        history = self.records.history(tx, identity)
        return self.view(tx, history["album"], list(history["members"].values()))

    def view(self, tx, album, members):
        """Render only owner-validated state in the caller's transaction."""
        identity = album["album_id"]
        enabled = self.enabled()
        preview = enabled and album["state"] == "ACTIVE"
        statuses = self.qualification(tx, members) if preview else {}
        visible = (
            sum(self.eligibility(m, statuses.get(m["asset_id"])) == "AVAILABLE" for m in members)
            if preview
            else None
        )
        busy = self.records.busy(tx, identity)

        def action(allowed, reason):
            return {"allowed": bool(allowed), "reason_code": None if allowed else reason}

        reason = "CAPABILITY_DISABLED" if not enabled else "ALBUM_BUSY" if busy else "ALBUM_ARCHIVED"
        writable = enabled and not busy
        return album | {
            "kind": "MANUAL",
            "member_count": len(members),
            "visible_count": visible,
            "unavailable_count": len(members) - visible if preview else None,
            "counts_status": "READY" if preview else "DISABLED",
            "active_batch_id": busy,
            "store_id": self.store.local_user(tx),
            "available_actions": {
                "rename": action(writable and album["state"] == "ACTIVE", reason),
                "archive": action(writable and album["state"] == "ACTIVE", reason),
                "restore": action(
                    writable and album["state"] == "ARCHIVED", reason if not writable else "ALBUM_ACTIVE"
                ),
                "members": action(writable and album["state"] == "ACTIVE", reason),
                "member_selection": action(writable and album["state"] == "ACTIVE", reason),
                "accept": action(writable and album["state"] == "ACTIVE", reason),
                "move": action(writable and album["state"] == "ACTIVE", reason),
            },
        }

    def listing(self, tx, state, cursor, limit):
        ids = self.records.listing(tx, state)
        rows = [self.records.current(tx, i) for i in ids]
        signature = checksum(
            [
                self.store.local_user(tx),
                state,
                [(r["album_id"], r["revision"]) for r in rows],
                self.store.revision(tx),
                self.enabled(),
            ]
        )
        start = self.offset(cursor, signature, len(rows))
        return {
            "items": [self.get(tx, r["album_id"]) for r in rows[start : start + limit]],
            "next_cursor": f"{signature}:{start + limit}" if start + limit < len(rows) else None,
        }

    @staticmethod
    def receipt(value, event, expected):
        return value | {
            "operation_receipt": {
                "changed": event is not None,
                "event_id": event["event_id"] if event else None,
                "original_expected_revision": expected,
            }
        }

    def create(self, tx, data):
        self.available()
        identity, event = self.records.create(tx, data["name"])
        return self.receipt(self.get(tx, identity), event, None)

    def writable(self, tx, identity, expected, *, allow_archived=False, return_history=False):
        self.available()
        require(not self.records.busy(tx, identity), "ALBUM_BUSY")
        history = self.records.history(tx, identity)
        album = history["album"]
        require(album["revision"] == expected, "ALBUM_REVISION_CONFLICT")
        require(allow_archived or album["state"] == "ACTIVE", "ALBUM_ARCHIVED")
        return history if return_history else album

    def control(self, tx, identity, action, data):
        history = self.writable(
            tx,
            identity,
            data["expected_revision"],
            allow_archived=action in {"archive", "restore"},
            return_history=True,
        )
        album = history["album"]
        event = None
        if action == "rename":
            if data["name"] != album["name"]:
                event = self.records.append(
                    tx, identity, "RENAME", {"old_name": album["name"], "new_name": data["name"]}
                )
        elif action in {"archive", "restore"}:
            state = "ARCHIVED" if action == "archive" else "ACTIVE"
            if album["state"] != state:
                event = self.records.append(
                    tx, identity, action.upper(), {"old_state": album["state"], "new_state": state}
                )
        elif action == "move-member":
            before = [
                {"asset_id": m["asset_id"], "ordinal": m["ordinal"]}
                for m in sorted(history["members"].values(), key=lambda member: member["ordinal"])
            ]
            ids = [m["asset_id"] for m in before]
            moving, target = data["asset_id"], data["before_asset_id"]
            require(moving in ids and (target is None or target in ids), "MEMBER_NOT_FOUND", status=404)
            if moving != target:
                reordered = [i for i in ids if i != moving]
                reordered.insert(len(reordered) if target is None else reordered.index(target), moving)
                if reordered != ids:
                    event = self.records.append(
                        tx,
                        identity,
                        "MOVE",
                        {
                            "action": "MOVE",
                            "asset_id": moving,
                            "before_asset_id": target,
                            "old_ordinal": next(m["ordinal"] for m in before if m["asset_id"] == moving),
                            "old_target_ordinal": next(
                                m["ordinal"] for m in before if m["asset_id"] == target
                            )
                            if target is not None
                            else None,
                        },
                    )
        else:
            raise PVIError("VALIDATION_ERROR", "未知相册操作", 422)
        current_album, current_members = self.records.check_post_state(tx, history, event)
        return self.receipt(self.view(tx, current_album, current_members), event, data["expected_revision"])

    def navigation_revision(self, tx, identity):
        """Public active-album revision for ephemeral navigation qualification."""
        self.available()
        album = self.records.current(tx, identity)
        require(album["state"] == "ACTIVE", "NAVIGATION_STALE", "相册已归档")
        return album["revision"]

    def members(self, tx, identity, visibility, cursor, limit, navigation=None, candidate_ids=None, page_offset=None):
        history = self.records.history(tx, identity)
        album = history["album"]
        preview = self.enabled() and album["state"] == "ACTIVE"
        if visibility == "VISIBLE":
            self.available()
            require(album["state"] == "ACTIVE", "ALBUM_ARCHIVED")
        members = sorted(history["members"].values(), key=lambda m: m["ordinal"])
        statuses = self.qualification(tx, members)
        values = []
        for position, member in enumerate(members, 1):
            data = statuses.get(member["asset_id"])
            eligibility = self.eligibility(member, data)
            if visibility == "VISIBLE" and eligibility != "AVAILABLE":
                continue
            row = {k: member[k] for k in ("asset_id", "sha256", "ordinal")}
            row.update(position=position, eligibility=eligibility)
            if visibility == "VISIBLE" and preview:
                row.update(
                    width=data["width"],
                    height=data["height"],
                    format=data["format"],
                    display_name=(data.get("available_path") or member["asset_id"]).replace(chr(92), "/").rsplit("/", 1)[-1],
                    thumbnail_url=f"/api/assets/{member['asset_id']}/thumbnail",
                )
            values.append(row)
        signature = checksum(
            [
                self.store.local_user(tx),
                identity,
                album["revision"],
                self.store.revision(tx),
                visibility,
                preview,
            ]
        )
        if candidate_ids is not None:
            selected = set(candidate_ids)
            values = [v for v in values if v["asset_id"] in selected]
        start = self.offset(cursor, signature, len(values))
        if page_offset is not None:
            from pvi_core.kernel.navigation import clamped_page_offset

            start = clamped_page_offset(page_offset, len(values), limit)
        if navigation is not None:
            from pvi_core.kernel.navigation import film_window, target_position

            position = next(
                (i for i, a in enumerate(values) if a["asset_id"] == navigation["current_asset_id"]), None
            )
            require(position is not None, "NAVIGATION_CURRENT_UNAVAILABLE")
            target = target_position(position, len(values), navigation["action"])
            if navigation.get("filmstrip"):
                start, limit = film_window(len(values), target)
            else:
                start = max(0, target - 1)
                limit = min(len(values), target + 2) - start
        return {
            **({"position": target, "window_start": start} if navigation is not None else {}),
            **({"page_offset": start} if page_offset is not None else {}),
            "album_id": identity,
            "album_revision": album["revision"],
            "store_id": self.store.local_user(tx),
            "catalog": self.store.revision(tx),
            "catalog_revision": self.store.revision(tx),
            "visibility": visibility,
            "items": values[start : start + limit],
            "total_count": len(values),
            "next_cursor": f"{signature}:{start + limit}" if start + limit < len(values) else None,
        }

    def freeze_removal(self, tx, data):
        self.available()
        album = self.records.history(tx, data["album_id"])["album"]
        require(album["revision"] == data["expected_album_revision"], "ALBUM_REVISION_CONFLICT")
        require(album["state"] == "ACTIVE", "ALBUM_ARCHIVED")
        require(not self.records.busy(tx, data["album_id"]), "ALBUM_BUSY")
        scope = data["scope"]
        visibility = data["visibility"]
        require(
            scope != "ALL_MEMBERS" or visibility == "ALL_IDENTITIES", "SELECTION_PURPOSE_MISMATCH", status=422
        )
        page = self.members(
            tx,
            data["album_id"],
            visibility,
            data.get("page_cursor") if scope == "CURRENT_PAGE" else None,
            data.get("page_limit", 200) if scope == "CURRENT_PAGE" else 10000,
        )
        rows = page["items"]
        if scope == "CURRENT_PAGE":
            require([r["asset_id"] for r in rows] == data["asset_ids"], "SELECTION_PAGE_MISMATCH")
        elif scope == "EXPLICIT_IDS":
            ids = set(data["asset_ids"])
            rows = [r for r in rows if r["asset_id"] in ids]
            require({r["asset_id"] for r in rows} == ids, "SELECTION_SCOPE_MISMATCH")
        return [{k: r[k] for k in ("ordinal", "asset_id", "sha256")} for r in rows]

    def selection_context(self, tx, data):
        self.available()
        album = self.records.current(tx, data["album_id"])
        require(album["state"] == "ACTIVE", "ALBUM_ARCHIVED")
        require(album["revision"] == data["expected_album_revision"], "ALBUM_REVISION_CONFLICT")
        require(not self.records.busy(tx, data["album_id"]), "ALBUM_BUSY")
