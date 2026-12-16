"""SQL-owned manual album facts and rebuildable membership projection."""

import hashlib
from types import MappingProxyType

from sqlalchemy import text

from pvi_core.kernel.manual_albums import MAX_MEMBERS, MAX_ORDINAL, move_order, read_event, replay
from pvi_core.kernel.tag_types import canonical, checksum, require
from pvi_core.kernel.types import now, uid


class ManualAlbumRecords:
    def __init__(self, store):
        self.store = store
        self._last_read = None

    def read_members(self, tx, identity):
        """Reuse one verified order, never a visibility or availability decision."""
        current = self.current(tx, identity)
        # A revision alone cannot detect modified event payloads or projections.
        # Hash every persisted column in the caller's snapshot, streaming rather
        # than retaining large historical MOVE payloads between requests.
        prior = self._last_read
        digest = hashlib.sha256()
        for table, order in (("manual_album_events", "revision"), ("manual_album_members", "ordinal")):
            digest.update(table.encode())
            rows = tx.connection.exec_driver_sql(
                f"SELECT * FROM {table} WHERE album_id=? ORDER BY {order}", (identity,)
            )
            for row in rows:
                digest.update(repr(tuple(row)).encode("utf8"))
                digest.update(b"\n")
        key = (current, digest.digest())
        if prior and prior[0] == key:
            return current, prior[1]
        history = self.history(tx, identity)
        ordered = sorted(history["members"].values(), key=lambda m: m["ordinal"])
        members = tuple(MappingProxyType(m) for m in ordered)
        self._last_read = (key, members)
        return current, members

    def current(self, tx, identity):
        row = (
            tx.connection.execute(text("SELECT * FROM manual_albums WHERE album_id=:i"), {"i": identity})
            .mappings()
            .first()
        )
        require(row is not None, "ALBUM_NOT_FOUND", status=404)
        return dict(row)

    def members(self, tx, identity):
        return [
            dict(r)
            for r in tx.connection.execute(
                text("SELECT * FROM manual_album_members WHERE album_id=:i ORDER BY ordinal"), {"i": identity}
            ).mappings()
        ]

    def history(self, tx, identity):
        current = self.current(tx, identity)
        history = replay(
            tx.connection.execute(
                text("SELECT * FROM manual_album_events WHERE album_id=:i ORDER BY revision"), {"i": identity}
            ).mappings()
        )
        require(all(current[k] == history["album"][k] for k in history["album"]), "MANUAL_ALBUM_CORRUPT")
        projected = self.members(tx, identity)
        expected = sorted(history["members"].values(), key=lambda r: r["ordinal"])
        require(
            len(projected) == len(expected)
            and all(
                all(a[k] == b[k] for k in ("asset_id", "ordinal", "last_event_id"))
                for a, b in zip(projected, expected)
            ),
            "MANUAL_ALBUM_CORRUPT",
        )
        return history

    def check_post_state(self, tx, history, event):
        """Verify this writer's delta and persisted projection after a full prefix replay.

        The input history was validated in this same writer transaction. Immutable
        prefix rows cannot change concurrently; no state survives the transaction.
        """
        album = dict(history["album"])
        members = history["members"]
        if event is not None:
            stored = (
                tx.connection.execute(
                    text("SELECT * FROM manual_album_events WHERE event_id=:i"), {"i": event["event_id"]}
                )
                .mappings()
                .first()
            )
            require(stored is not None and read_event(stored) == event, "MANUAL_ALBUM_CORRUPT")
            require(
                event["album_id"] == album["album_id"]
                and event["revision"] == album["revision"] + 1
                and event["previous_event_id"] == history["events"][album["revision"]]["event_id"],
                "MANUAL_ALBUM_CORRUPT",
            )
            kind = event["kind"]
            require(kind in {"RENAME", "ARCHIVE", "RESTORE", "MOVE"}, "MANUAL_ALBUM_CORRUPT")
            require(album["state"] == "ACTIVE" or kind == "RESTORE", "MANUAL_ALBUM_CORRUPT")
            if kind == "RENAME":
                require(
                    event["old_name"] == album["name"] and event["new_name"] != album["name"],
                    "MANUAL_ALBUM_CORRUPT",
                )
                album["name"] = event["new_name"]
            elif kind in {"ARCHIVE", "RESTORE"}:
                before, after = ("ACTIVE", "ARCHIVED") if kind == "ARCHIVE" else ("ARCHIVED", "ACTIVE")
                require(
                    event["old_state"] == album["state"] == before and event["new_state"] == after,
                    "MANUAL_ALBUM_CORRUPT",
                )
                album["state"] = after
            else:
                order = move_order(members, event)
                members = {
                    asset: members[asset] | {"ordinal": number, "last_event_id": event["event_id"]}
                    for number, asset in enumerate(order)
                }
            album.update(revision=event["revision"], updated_at=event["created_at"])
        stored_album = self.current(tx, album["album_id"])
        require(all(stored_album[k] == album[k] for k in album), "MANUAL_ALBUM_CORRUPT")
        count, revision = tx.connection.execute(
            text("SELECT count(*),MAX(revision) FROM manual_album_events WHERE album_id=:i"),
            {"i": album["album_id"]},
        ).first()
        require(count == revision == album["revision"], "MANUAL_ALBUM_CORRUPT")
        projected = self.members(tx, album["album_id"])
        expected = sorted(members.values(), key=lambda member: member["ordinal"])
        require(
            len(projected) == len(expected)
            and all(
                all(a[k] == b[k] for k in ("asset_id", "ordinal", "last_event_id"))
                for a, b in zip(projected, expected)
            ),
            "MANUAL_ALBUM_CORRUPT",
        )
        return album, expected

    def busy(self, tx, identity):
        rows = (
            tx.connection.execute(
                text("""SELECT b.batch_id FROM manual_member_batches b JOIN manual_member_attempts a USING(batch_id)
          JOIN jobs j USING(job_id) WHERE b.album_id=:i AND a.sequence=(SELECT MAX(sequence) FROM manual_member_attempts WHERE batch_id=b.batch_id)
          AND j.state IN ('QUEUED','RUNNING') ORDER BY b.created_at,b.batch_id"""),
                {"i": identity},
            )
            .scalars()
            .all()
        )
        require(len(rows) <= 1, "MANUAL_ALBUM_CORRUPT")
        return rows[0] if rows else None

    def listing(self, tx, state):
        return (
            tx.connection.execute(
                text(
                    "SELECT album_id FROM manual_albums WHERE :s='ALL' OR state=:s ORDER BY created_at DESC,album_id DESC"
                ),
                {"s": state},
            )
            .scalars()
            .all()
        )

    def create(self, tx, name):
        identity, event_id, stamp = uid(), uid(), now()
        data = {
            "format_version": 1,
            "event_id": event_id,
            "album_id": identity,
            "revision": 1,
            "previous_event_id": None,
            "kind": "CREATE",
            "created_at": stamp,
            "name": name,
        }
        tx.connection.execute(
            text("INSERT INTO manual_albums VALUES(:i,:n,'ACTIVE',1,:t,:t)"),
            {"i": identity, "n": name, "t": stamp},
        )
        self._insert(tx, data)
        return identity, data

    @staticmethod
    def _insert(tx, data):
        row = data | {"data_json": canonical(data), "checksum": checksum(data)}
        read_event(row)
        tx.connection.execute(
            text(
                "INSERT INTO manual_album_events(event_id,album_id,revision,previous_event_id,kind,data_json,checksum) VALUES(:event_id,:album_id,:revision,:previous_event_id,:kind,:data_json,:checksum)"
            ),
            row,
        )

    def append(self, tx, identity, kind, extra):
        album = self.current(tx, identity)
        parent = tx.connection.execute(
            text(
                "SELECT event_id,revision FROM manual_album_events WHERE album_id=:i ORDER BY revision DESC LIMIT 1"
            ),
            {"i": identity},
        ).first()
        require(parent and parent[1] == album["revision"], "MANUAL_ALBUM_CORRUPT")
        data = {
            "format_version": 2 if kind == "MOVE" and "action" in extra else 1,
            "event_id": uid(),
            "album_id": identity,
            "revision": album["revision"] + 1,
            "previous_event_id": parent[0],
            "kind": kind,
            "created_at": now(),
        } | extra
        if kind == "MOVE":
            move_ids = move_order({m["asset_id"]: m for m in self.members(tx, identity)}, data)
        self._insert(tx, data)
        if kind == "ADD":
            tx.connection.execute(
                text("INSERT INTO manual_album_members VALUES(:a,:i,:o,:e)"),
                {"a": identity, "i": data["asset_id"], "o": data["new_ordinal"], "e": data["event_id"]},
            )
        elif kind == "REMOVE":
            result = tx.connection.execute(
                text("DELETE FROM manual_album_members WHERE album_id=:a AND asset_id=:i AND ordinal=:o"),
                {"a": identity, "i": data["asset_id"], "o": data["old_ordinal"]},
            )
            require(result.rowcount == 1, "MANUAL_ALBUM_CORRUPT")
        elif kind == "MOVE":
            tx.connection.execute(text("DELETE FROM manual_album_members WHERE album_id=:a"), {"a": identity})
            if move_ids:
                tx.connection.execute(
                    text("INSERT INTO manual_album_members VALUES(:a,:i,:o,:e)"),
                    [
                        {"a": identity, "i": asset, "o": number, "e": data["event_id"]}
                        for number, asset in enumerate(move_ids)
                    ],
                )
        tx.connection.execute(
            text("UPDATE manual_albums SET revision=:r,updated_at=:t,name=:n,state=:s WHERE album_id=:i"),
            {
                "r": data["revision"],
                "t": data["created_at"],
                "n": data["new_name"] if kind == "RENAME" else album["name"],
                "s": data["new_state"] if kind in {"ARCHIVE", "RESTORE"} else album["state"],
                "i": identity,
            },
        )
        return data

    def member(self, tx, identity, asset):
        row = (
            tx.connection.execute(
                text("SELECT * FROM manual_album_members WHERE album_id=:a AND asset_id=:i"),
                {"a": identity, "i": asset},
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    def change_member(self, tx, identity, operation, item, batch_id, attempt_id):
        member = self.member(tx, identity, item["asset_id"])
        if (operation == "ADD") == bool(member):
            return None
        if operation == "ADD":
            count, maximum = tx.connection.execute(
                text("SELECT count(*),MAX(ordinal) FROM manual_album_members WHERE album_id=:i"),
                {"i": identity},
            ).first()
            require(count < MAX_MEMBERS, "ALBUM_CAPACITY_EXCEEDED")
            if maximum == MAX_ORDINAL:
                self.append(
                    tx,
                    identity,
                    "MOVE",
                    {
                        "action": "NORMALIZE",
                        "asset_id": None,
                        "before_asset_id": None,
                        "old_ordinal": None,
                        "old_target_ordinal": None,
                    },
                )
                maximum = count - 1
            old, new = None, (maximum if maximum is not None else -1) + 1
        else:
            old, new = member["ordinal"], None
        return self.append(
            tx,
            identity,
            operation,
            {
                "asset_id": item["asset_id"],
                "sha256": item["sha256"],
                "old_ordinal": old,
                "new_ordinal": new,
                "member_batch_id": batch_id,
                "attempt_id": attempt_id,
            },
        )
