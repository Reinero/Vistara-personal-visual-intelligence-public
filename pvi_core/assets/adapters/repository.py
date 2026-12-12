import base64
import json
from pathlib import Path

from sqlalchemy import bindparam, text

from pvi_core.assets.adapters.browse import CatalogBrowse
from pvi_core.assets.adapters.files import path_key
from pvi_core.assets.adapters.organization import AssetOrganization
from pvi_core.kernel.people_move_reservation import file_reserved, require_unreserved_libraries
from pvi_core.kernel.types import PVIError, now, uid


class SQLAssets:
    def path_recovery_snapshot(self, tx, library_id):
        from pvi_core.assets.adapters.path_recovery import snapshot

        return snapshot(self, tx, library_id)

    def relocate_root(self, tx, expected, verified):
        require_unreserved_libraries(tx, (expected["library"]["library_id"],))
        from pvi_core.assets.adapters.path_recovery import relocate

        return relocate(self, tx, expected, verified)

    def freeze_selection(self, tx, data):
        from pvi_core.assets.query_types import BrowseFilters
        from pvi_core.kernel.fixed_selection import MAX_TARGETS
        from pvi_core.kernel.tag_types import require

        query = BrowseFilters.model_validate(data["query"]).model_dump() | {
            "cursor": None,
            "limit": MAX_TARGETS + 1,
        }
        candidates = None
        if data["scope"] == "CURRENT_PAGE":
            query.update(cursor=data["page_cursor"], limit=data["page_limit"])
        elif data["scope"] == "EXPLICIT_IDS":
            candidates = data["asset_ids"]
        result = self.browser.query(tx, query, candidates)
        rows = result["items"]
        if data["scope"] == "CURRENT_PAGE":
            require([r["asset_id"] for r in rows] == data["asset_ids"], "SELECTION_PAGE_MISMATCH")
        else:
            require(result["total_count"] <= MAX_TARGETS, "SELECTION_TOO_LARGE", status=413)
            if candidates is not None:
                require({r["asset_id"] for r in rows} == set(candidates), "SELECTION_SCOPE_MISMATCH")
        keys = (
            "asset_id",
            "sha256",
            "file_id",
            "file_revision",
            "library_id",
            "library_revision",
            "organization_revision",
            "organization_event_id",
        )
        return [{k: row[k] for k in keys} for row in rows]

    def selection_status(self, tx, items):
        return self._selection_status(tx, items, True)

    def organization_selection_status(self, tx, items):
        # Batch execution verifies each target organization chain in the same transaction.
        return self._selection_status(tx, items, False)

    def member_selection_status(self, tx, items):
        return self._selection_status(tx, items, False, False)

    def _selection_status(self, tx, items, verify_history, verify_organization=True):
        from pvi_core.kernel.organization import validate_history

        if verify_organization:
            self.organization.validate_watermark(tx)
        if verify_history:
            validate_history(
                tx.connection.execute(
                    text("SELECT * FROM asset_organization_events ORDER BY asset_id,revision")
                ).mappings()
            )
        result = {}
        for start in range(0, len(items), 200):
            group = items[start : start + 200]
            query = text("""SELECT f.file_id,f.asset_id,f.revision AS file_revision,f.status,f.library_id,
              a.sha256,COALESCE(v.hidden,1) AS hidden,l.enabled,l.revision AS library_revision,
              COALESCE(o.revision,0) AS organization_revision,o.event_id AS organization_event_id
              FROM asset_files f LEFT JOIN assets a USING(asset_id) LEFT JOIN asset_visibility v USING(asset_id)
              JOIN libraries l USING(library_id) LEFT JOIN asset_organization_events o ON o.asset_id=f.asset_id AND
              o.revision=(SELECT MAX(revision) FROM asset_organization_events WHERE asset_id=f.asset_id)
              WHERE f.file_id IN :ids""").bindparams(bindparam("ids", expanding=True))
            current = {
                r["file_id"]: dict(r)
                for r in tx.connection.execute(query, {"ids": [i["file_id"] for i in group]}).mappings()
            }
            for item in group:
                row = current.get(item["file_id"])
                status = "AVAILABLE"
                if not row:
                    status = "FILE_UNAVAILABLE"
                elif row["asset_id"] != item["asset_id"] or row["sha256"] != item["sha256"]:
                    status = "CONTENT_CHANGED"
                elif row["hidden"]:
                    status = "HIDDEN"
                elif not row["enabled"]:
                    status = "LIBRARY_DISABLED"
                elif row["status"] != "AVAILABLE":
                    status = "FILE_UNAVAILABLE"
                elif any(row[k] != item[k] for k in ("file_revision", "library_id", "library_revision")):
                    status = "FILE_CONTEXT_CHANGED"
                elif verify_organization and any(
                    row[k] != item[k] for k in ("organization_revision", "organization_event_id")
                ):
                    status = "ORGANIZATION_CHANGED"
                result[item["asset_id"]] = status
        return result

    def browse(self, tx, body):
        return self.browser.query(tx, body)

    def stream_browse(self, tx, body):
        return self.browser.query(tx, body, stream=True)

    def browse_candidates(self, tx, body, ids):
        return self.browser.query(tx, body, candidate_ids=ids)

    def browse_navigation(self, tx, body, navigation):
        return self.browser.query(tx, body, navigation=navigation)

    def directories(self, tx, *args):
        return self.browser.directories(tx, *args)

    def organization_current(self, tx, asset_id):
        return self.organization.current(tx, asset_id)

    def organize(self, tx, asset_id, **kwargs):
        return self.organization.save(tx, asset_id, **kwargs)

    def personal_library(self, tx, *args):
        from pvi_core.assets.adapters.personal_library import personal_library

        return personal_library(self.store, self.organization, tx, *args)

    def rating_history_scope(self, tx, rating, start_ns, before_ns):
        from pvi_core.assets.adapters.personal_library import rating_history_scope

        return rating_history_scope(self.organization, tx, rating, start_ns, before_ns)

    def rating_history_events(self, tx, asset_id, rating, start_ns, before_ns, offset, limit):
        from pvi_core.assets.adapters.personal_library import rating_history_events

        return rating_history_events(tx, asset_id, rating, start_ns, before_ns, offset, limit)

    def path_state(self, tx, library_id, path):
        row = (
            tx.connection.execute(
                text(
                    "SELECT f.*,a.sha256 AS asset_sha256 FROM asset_files f LEFT JOIN assets a USING(asset_id) WHERE f.library_id=:l AND f.normalized_path=:p"
                ),
                {"l": library_id, "p": path_key(path)},
            )
            .mappings()
            .first()
        )
        return dict(row) if row else None

    def invalidate_revision(self, tx, file_id, revision, code):
        if file_reserved(tx, file_id):
            return
        result = tx.connection.execute(
            text("""UPDATE asset_files SET status='UNREADABLE',error_code=:e,
          revision=revision+1 WHERE file_id=:f AND revision=:r"""),
            {"f": file_id, "r": revision, "e": code},
        )
        if result.rowcount:
            self.store.bump(tx)

    def annotation_availability(self, tx, ids):
        if not ids:
            return {}
        if len(ids) > 500:
            result = {}
            for offset in range(0, len(ids), 500):
                result.update(self.annotation_availability(tx, ids[offset : offset + 500]))
            return result
        rows = tx.connection.execute(
            text("""SELECT a.asset_id,a.sha256,a.width,a.height,a.format,a.phash AS dhash,
          (SELECT MIN(f.normalized_path) FROM asset_files f JOIN libraries l USING(library_id)
          WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1) AS available_path,
          COALESCE(v.hidden,1) AS hidden,EXISTS(SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
          WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1) AS readable
          FROM assets a LEFT JOIN asset_visibility v USING(asset_id) WHERE a.asset_id IN :ids""").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": ids},
        ).mappings()
        return {r["asset_id"]: dict(r) for r in rows}

    def __init__(self, store):
        self.store = store
        self.organization = AssetOrganization(store)
        self.browser = CatalogBrowse(store, self)

    def library(self, tx, library_id):
        row = (
            tx.connection.execute(text("SELECT * FROM libraries WHERE library_id=:id"), {"id": library_id})
            .mappings()
            .first()
        )
        if not row:
            raise PVIError("LIBRARY_NOT_FOUND", "Library not found", 404)
        return dict(row)

    def libraries(self, tx):
        return [
            dict(r)
            for r in tx.connection.execute(
                text("SELECT * FROM libraries WHERE retired_at IS NULL ORDER BY created_at,library_id")
            ).mappings()
        ]

    def register(self, tx, root, name):
        for row in self.libraries(tx):
            other = Path(row["root"])
            if root.is_relative_to(other) or other.is_relative_to(root):
                raise PVIError(
                    "LIBRARY_OVERLAP", "Directory is already registered or overlaps a library", 409
                )
        identity = uid()
        tx.connection.execute(
            text(
                "INSERT INTO libraries(library_id,root,root_key,display_name,created_at) "
                "VALUES(:id,:root,:key,:name,:time)"
            ),
            {"id": identity, "root": str(root), "key": path_key(root), "name": name, "time": now()},
        )
        self.store.bump(tx)
        return self.library(tx, identity)

    def set_enabled(self, tx, library_id, enabled, expected_revision):
        require_unreserved_libraries(tx, (library_id,))
        library = self.library(tx, library_id)
        if library["retired_at"]:
            raise PVIError("LIBRARY_RETIRED", "合集登记已退役", 409)
        if library["revision"] != expected_revision:
            raise PVIError("REVISION_CONFLICT", "Library changed; refresh before retrying", 409)
        if bool(library["enabled"]) == enabled:
            return library
        tx.connection.execute(
            text("UPDATE libraries SET enabled=:e,revision=revision+1 WHERE library_id=:id"),
            {"e": int(enabled), "id": library_id},
        )
        if not enabled:
            tx.connection.execute(
                text(
                    "UPDATE asset_files SET status_before_disable=status,status='DISABLED',revision=revision+1 "
                    "WHERE library_id=:id"
                ),
                {"id": library_id},
            )
        else:
            tx.connection.execute(
                text(
                    "UPDATE asset_files SET status=CASE WHEN status_before_disable='MISSING' "
                    "THEN 'MISSING' ELSE 'UNREADABLE' END,"
                    "error_code=CASE WHEN error_code='COLLECTION_MISSING_CLEANED' THEN error_code "
                    "ELSE 'REVERIFY_REQUIRED' END,revision=revision+1 "
                    "WHERE library_id=:id"
                ),
                {"id": library_id},
            )
        self.store.bump(tx)
        return self.library(tx, library_id)

    def thumbnail_for_digest(self, tx, digest):
        return tx.connection.execute(text("""
            SELECT format,width,height,phash,thumbnail_ref FROM assets
            WHERE sha256=:sha AND retired_at IS NULL
        """), {"sha": digest}).mappings().one_or_none()

    def record(self, tx, library_id, path, info, scan_id):
        require_unreserved_libraries(tx, (library_id,))
        c = tx.connection
        asset_id = c.execute(
            text("SELECT asset_id FROM assets WHERE sha256=:sha AND retired_at IS NULL"), {"sha": info.sha256}
        ).scalar()
        created = not asset_id
        if created:
            asset_id = uid()
            c.execute(
                text("INSERT INTO assets(asset_id,sha256,format,width,height,phash,created_at,thumbnail_ref) VALUES(:id,:sha,:fmt,:w,:h,:ph,:created,:thumb)"),
                {
                    "id": asset_id,
                    "sha": info.sha256,
                    "fmt": info.format,
                    "w": info.width,
                    "h": info.height,
                    "ph": info.phash,
                    "created": now(),
                    "thumb": info.thumbnail_ref,
                },
            )
            c.execute(text("INSERT INTO asset_visibility(asset_id) VALUES(:id)"), {"id": asset_id})
        else:
            c.execute(
                text("UPDATE assets SET thumbnail_ref=:t WHERE asset_id=:id AND thumbnail_ref IS NOT :t"),
                {"t": info.thumbnail_ref, "id": asset_id},
            )
        old = (
            c.execute(
                text(
                    "SELECT asset_id,status,size,mtime_ns FROM asset_files WHERE library_id=:lib AND normalized_path=:p"
                ),
                {"lib": library_id, "p": path_key(path)},
            )
            .mappings()
            .first()
        )
        c.execute(
            text("""INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,size,mtime_ns,last_seen_scan,status)
            VALUES(:id,:lib,:p,:a,:s,:m,:scan,'AVAILABLE') ON CONFLICT(library_id,normalized_path)
            DO UPDATE SET asset_id=excluded.asset_id,size=excluded.size,mtime_ns=excluded.mtime_ns,
            last_seen_scan=excluded.last_seen_scan,status='AVAILABLE',error_code=NULL,revision=asset_files.revision+1"""),
            {
                "id": uid(),
                "lib": library_id,
                "p": path_key(path),
                "a": asset_id,
                "s": info.size,
                "m": info.mtime_ns,
                "scan": scan_id,
            },
        )
        if (
            created
            or not old
            or old["asset_id"] != asset_id
            or old["status"] != "AVAILABLE"
            or old["size"] != info.size
            or old["mtime_ns"] != info.mtime_ns
        ):
            # A previously unregistered path can only add a file to the
            # catalog. Replacing or restoring an existing path is conservative.
            self.store.bump(tx, catalog_append=old is None, file_library=library_id)
        return asset_id

    def attach_verified_original(self, tx, library_id, path, asset_id, stamp):
        require_unreserved_libraries(tx, (library_id,))
        file_id = uid()
        row = tx.connection.execute(text("""
            INSERT INTO asset_files(file_id,library_id,normalized_path,asset_id,size,mtime_ns,status)
            SELECT :file,:library,:path,a.asset_id,:size,:mtime,'AVAILABLE' FROM assets a
            WHERE a.asset_id=:asset AND a.retired_at IS NULL
            ON CONFLICT(library_id,normalized_path) DO NOTHING RETURNING file_id
        """), {"file": file_id, "library": library_id, "path": path_key(path), "asset": asset_id,
               "size": stamp[0], "mtime": stamp[1]}).scalar()
        if row is None:
            raise PVIError("DIGIKAM_IMPORT_STALE", "原文件登记已变化，请重试导入。", 409)
        return row

    def failed_file(self, tx, library_id, path, code, scan_id, *, stamp=(None, None)):
        require_unreserved_libraries(tx, (library_id,))
        tx.connection.execute(
            text("""INSERT INTO asset_files(file_id,library_id,normalized_path,last_seen_scan,status,error_code,size,mtime_ns)
            VALUES(:id,:lib,:p,:scan,'UNREADABLE',:err,:size,:mtime) ON CONFLICT(library_id,normalized_path)
            DO UPDATE SET status='UNREADABLE',error_code=:err,last_seen_scan=:scan,revision=asset_files.revision+1,
                          size=excluded.size,mtime_ns=excluded.mtime_ns"""),
            {"id": uid(), "lib": library_id, "p": path_key(path), "scan": scan_id, "err": code,
             "size": stamp[0], "mtime": stamp[1]},
        )
        self.store.bump(tx, file_library=library_id)

    def invalidate(self, tx, file_id, code):
        if file_reserved(tx, file_id):
            return
        tx.connection.execute(
            text(
                "UPDATE asset_files SET status='UNREADABLE',error_code=:err,revision=revision+1 WHERE file_id=:id"
            ),
            {"err": code, "id": file_id},
        )
        self.store.bump(tx)

    def finish_scan(self, tx, library_id, scan_id):
        result = tx.connection.execute(
            text(
                "UPDATE asset_files SET status='MISSING',revision=revision+1 "
                "WHERE library_id=:lib AND (last_seen_scan IS NULL OR last_seen_scan!=:scan) AND status!='MISSING'"
            ),
            {"lib": library_id, "scan": scan_id},
        )
        if result.rowcount:
            self.store.bump(tx, file_library=library_id)

    def seen(self, tx, library_id, path, scan_id):
        tx.connection.execute(
            text("UPDATE asset_files SET last_seen_scan=:s WHERE library_id=:l AND normalized_path=:p"),
            {"s": scan_id, "l": library_id, "p": path_key(path)},
        )

    def reuse(self, tx, library_id, path, scan_id, *, stamp=None, mark_seen=True):
        row = (
            tx.connection.execute(
                text(
                    "SELECT asset_id,size,mtime_ns FROM asset_files WHERE library_id=:l "
                    "AND normalized_path=:p AND status='AVAILABLE'"
                ),
                {"l": library_id, "p": path_key(path)},
            )
            .mappings()
            .first()
        )
        if not row or not row["asset_id"]:
            return None
        if stamp is None:
            try:
                stat = path.stat()
            except OSError:
                return None
            stamp = (stat.st_size, stat.st_mtime_ns)
        if (row["size"], row["mtime_ns"]) == stamp:
            if mark_seen:
                self.seen(tx, library_id, path, scan_id)
            return row["asset_id"]
        return None

    def list_assets(self, tx, library_ids, hidden, sort, cursor, limit, *, stream=False):
        revision = self.store.revision(tx)
        signature = [sorted(library_ids), hidden, sort]
        after = None
        if cursor:
            try:
                decoded = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if decoded["revision"] != revision or decoded["scope"] != signature:
                    raise PVIError("CURSOR_STALE", "Library changed; refresh the list", 409)
                after = decoded["after"]
                if (
                    not isinstance(after, list)
                    or len(after) != 2
                    or not all(isinstance(x, str) for x in after)
                ):
                    raise ValueError("Invalid cursor position")
            except (ValueError, KeyError, TypeError) as exc:
                raise PVIError("INVALID_CURSOR", "Invalid cursor", 400) from exc
        where = "f.status='AVAILABLE' AND l.enabled=1" + (" AND v.hidden=0" if not hidden else "")
        args = {"limit": limit + 1}
        if library_ids:
            for identity in library_ids:
                if not self.library(tx, identity)["enabled"]:
                    raise PVIError("LIBRARY_DISABLED", "Selected library is disabled", 409)
            where += " AND l.library_id IN :ids"
            args["ids"] = library_ids
        grouped = (
            """SELECT a.asset_id,a.width,a.height,a.format,a.created_at AS imported_at,a.thumbnail_ref,
            v.hidden,MIN(f.normalized_path) AS display_path FROM assets a JOIN asset_visibility v USING(asset_id)
            JOIN asset_files f USING(asset_id) JOIN libraries l USING(library_id) WHERE """
            + where
            + " GROUP BY a.asset_id"
        )
        direction = "DESC" if sort == "imported_desc" else "ASC"
        outer = "SELECT * FROM (" + grouped + ")"
        if after:
            operator = "<" if direction == "DESC" else ">"
            outer += f" WHERE (imported_at,asset_id) {operator} (:time,:id)"
            args.update(time=after[0], id=after[1])
        sql = outer + f" ORDER BY imported_at {direction},asset_id {direction}"
        statement = text(sql if stream else sql + " LIMIT :limit")
        if library_ids:
            statement = statement.bindparams(bindparam("ids", expanding=True))
        records = tx.connection.execute(statement, args).mappings()
        if stream:
            return self._list_asset_rows(records, revision)
        rows = [dict(r) for r in records]
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = base64.urlsafe_b64encode(
                json.dumps(
                    {
                        "revision": revision,
                        "scope": signature,
                        "after": [last["imported_at"], last["asset_id"]],
                    }
                ).encode()
            ).decode()
        return {
            "items": list(self._list_asset_rows(rows[:limit], revision)),
            "next_cursor": next_cursor,
            "catalog_revision": revision,
            "taxonomy_revision": None,
            "total_count": None,
        }

    @staticmethod
    def _list_asset_rows(rows, revision):
        for record in rows:
            row = dict(record)
            row["display_name"] = Path(row.pop("display_path")).name
            row["thumbnail_state"] = "READY" if row.pop("thumbnail_ref") else "MISSING"
            row.update(availability="AVAILABLE", index_state="NOT_PLANNED", revision=revision)
            yield row

    def detail(self, tx, asset_id):
        row = (
            tx.connection.execute(
                text(
                    "SELECT a.*,v.hidden,v.asset_id AS visibility_id FROM assets a LEFT JOIN asset_visibility v USING(asset_id) "
                    "WHERE a.asset_id=:id AND a.retired_at IS NULL"
                ),
                {"id": asset_id},
            )
            .mappings()
            .first()
        )
        if not row:
            raise PVIError("ASSET_NOT_FOUND", "Asset not found or visibility state is invalid", 404)
        result = dict(row)
        if result.pop("visibility_id") is None:
            raise PVIError(
                "VISIBILITY_STATE_INVALID", "Asset visibility record is missing; maintenance is required", 409
            )
        result["files"] = [
            dict(r)
            for r in tx.connection.execute(
                text(
                    "SELECT f.*,l.root,l.enabled FROM asset_files f "
                    "JOIN libraries l USING(library_id) WHERE f.asset_id=:id AND l.retired_at IS NULL ORDER BY normalized_path"
                ),
                {"id": asset_id},
            ).mappings()
        ]
        result.update(
            imported_at=result["created_at"],
            catalog_revision=self.store.revision(tx),
            index_state="NOT_PLANNED",
        )
        result["display_name"] = (
            Path(result["files"][0]["normalized_path"]).name if result["files"] else asset_id[:8]
        )
        return result

    def tag_snapshot(self, tx):
        return [
            dict(r)
            for r in tx.connection.execute(
                text(
                    "SELECT a.asset_id,a.sha256,a.created_at AS imported_at,COALESCE(v.hidden,1) AS hidden FROM assets a LEFT JOIN asset_visibility v USING(asset_id) WHERE a.retired_at IS NULL ORDER BY a.asset_id"
                )
            ).mappings()
        ]

    def source_publication_selection(self, tx, libraries, include_hidden, limit):
        sql = """SELECT a.asset_id,a.sha256 FROM assets a JOIN asset_visibility v USING(asset_id)
              WHERE a.retired_at IS NULL AND (:include_hidden OR v.hidden=0) AND EXISTS(
                SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
                WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1 AND l.retired_at IS NULL"""
        args = {"include_hidden": include_hidden, "limit": limit}
        if libraries:
            for identity in libraries:
                if not self.library(tx, identity)["enabled"]:
                    raise PVIError("LIBRARY_DISABLED", "Selected library is disabled", 409)
            sql += " AND f.library_id IN :libraries"
            args["libraries"] = libraries
        query = text(sql + ") ORDER BY a.asset_id LIMIT :limit")
        if libraries:
            query = query.bindparams(bindparam("libraries", expanding=True))
        return [dict(row) for row in tx.connection.execute(query, args).mappings()]
