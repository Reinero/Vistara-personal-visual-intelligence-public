"""Catalog-only file filtering: all file predicates bind the same file row."""

import json
from collections import OrderedDict
from itertools import chain
from pathlib import Path
from threading import Lock

from sqlalchemy import bindparam, text

from pvi_core.assets.adapters.files import path_key
from pvi_core.kernel.navigation import clamped_page_offset
from pvi_core.kernel.organization import validate_history
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.time_bounds import utc_nanoseconds


IMPORTED_ID_CACHE_LIMIT = 1_000_000
PAGE_ID_CACHE_LIMIT = 2_000_000


def offset_for(cursor, signature):
    if not cursor:
        return 0
    try:
        digest, offset = cursor.split(":")
        require(digest == signature and offset.isdigit(), "CURSOR_STALE")
        return int(offset)
    except ValueError:
        require(False, "INVALID_CURSOR", status=400)


class CatalogBrowse:
    def __init__(self, store, assets):
        self.store, self.assets = store, assets
        self._import_pages = OrderedDict()
        self._import_pages_lock = Lock()

    def imported_ids(self, tx, key, keys_query, count_query, args):
        """Retain bounded key indexes for recent imported and directory pages."""
        with self._import_pages_lock:
            if key in self._import_pages:
                self._import_pages.move_to_end(key)
                return self._import_pages[key]
            ids = tuple(tx.connection.execute(keys_query, args | {"size": IMPORTED_ID_CACHE_LIMIT + 1}).scalars())
            total = len(ids)
            if total > IMPORTED_ID_CACHE_LIMIT:
                total = tx.connection.execute(count_query, args).scalar_one()
                ids = ids[:IMPORTED_ID_CACHE_LIMIT]
            while self._import_pages and (
                len(self._import_pages) >= 3
                or len(ids) + sum(len(entry[0]) for entry in self._import_pages.values()) > PAGE_ID_CACHE_LIMIT
            ):
                self._import_pages.popitem(last=False)
            self._import_pages[key] = (ids, total)
            return ids, total

    def prefix(self, tx, library_id, directory):
        library = self.assets.library(tx, library_id)
        require(library["enabled"], "LIBRARY_DISABLED")
        result = path_key(Path(library["root"]) / directory).replace("\\", "/").rstrip("/") + "/"
        return result

    def query(self, tx, body, candidate_ids=None, navigation=None, *, stream=False):
        self.assets.organization.validate_watermark(tx)
        validate_history(
            tx.connection.execute(
                text("SELECT * FROM asset_organization_events ORDER BY asset_id,revision")
            ).mappings()
        )
        ids, directory = body["library_ids"], body["directory"]
        require(directory is None or len(ids) == 1, "DIRECTORY_REQUIRES_ONE_LIBRARY", status=422)
        for identity in ids:
            require(self.assets.library(tx, identity)["enabled"], "LIBRARY_DISABLED")
        where = ["l.enabled=1", "f.status='AVAILABLE'", "v.hidden=0"]
        args = {}
        if body.get("people_group"):
            from pvi_core.people.catalog import Catalog
            people = Catalog(tx)
            revision, _, mode = (body.get("people_version") or "").partition("@")
            require(people.version == revision, "PEOPLE_GROUP_CHANGED", "人物分组有变，请重新选择。")
            group = next((g for g in people.groups(mode or "standard")[0] if g["key"] == body["people_group"]), None)
            require(group is not None, "PEOPLE_GROUP_CHANGED")
            args["people_assets"] = json.dumps(sorted({people.assets[k] for k in group["items"]}))
            where.append("a.asset_id IN (SELECT value FROM json_each(:people_assets))")
        if candidate_ids is not None:
            require(candidate_ids, "SELECTION_EMPTY")
            where.append("a.asset_id IN :candidate_ids")
            args["candidate_ids"] = candidate_ids
        path = "replace(f.normalized_path,char(92),'/')"
        if ids:
            where.append("l.library_id IN :ids")
            args["ids"] = ids
        directory_where = []
        if directory is not None:
            args["prefix"] = self.prefix(tx, ids[0], directory)
            directory_where.append(f"substr({path},1,length(:prefix))=:prefix")
            if not body["recursive"]:
                directory_where.append(f"instr(substr({path},length(:prefix)+1),'/')=0")
        where.extend(directory_where)
        if body.get("folder_scopes"):
            scopes = [[row["library"], self.prefix(tx, row["library"], row["directory"])]
                      for row in body["folder_scopes"]]
            args["folder_scopes"] = json.dumps(scopes)
            suffix = "" if body["recursive"] else f" AND instr(substr({path},length(s.prefix)+1),'/')=0"
            where.append(f"""EXISTS (
                SELECT 1 FROM (SELECT json_extract(value,'$[0]') AS library_id,
                                     json_extract(value,'$[1]') AS prefix
                              FROM json_each(:folder_scopes)) s
                WHERE s.library_id=l.library_id AND substr({path},1,length(s.prefix))=s.prefix{suffix}
            )""")
        if body["path_text"]:
            where.append(f"instr(pvi_casefold({path}),pvi_casefold(:query))>0")
            args["query"] = body["path_text"]
        if body["formats"]:
            where.append("a.format IN :formats")
            args["formats"] = body["formats"]
        for field, column in (("bytes", "f.size"), ("width", "a.width"), ("height", "a.height")):
            for bound, operator in (("min", ">="), ("max", "<=")):
                key = f"{bound}_{field}"
                if body[key] is not None:
                    where.append(f"{column}{operator}:{key}")
                    args[key] = body[key]
        for key, operator in (("modified_from", ">="), ("modified_before", "<")):
            if body[key] is not None:
                where.append(f"f.mtime_ns{operator}:{key}")
                args[key] = utc_nanoseconds(body[key])
        date_where = []
        for key, operator in (("imported_from", ">="), ("imported_before", "<")):
            if body.get(key) is not None:
                date_where.append(f"pvi_iso_ns(a.created_at){operator}:{key}")
                args[key] = utc_nanoseconds(body[key])
        if body.get("imported_unknown"):
            date_where.append("pvi_iso_ns(a.created_at) IS NULL")
        where.extend(date_where)
        latest = "LEFT JOIN asset_organization_events o ON o.asset_id=a.asset_id AND o.revision=(SELECT MAX(revision) FROM asset_organization_events WHERE asset_id=a.asset_id)"
        basename = f"substr({path},length(rtrim({path},replace({path},'/','')))+1)"
        relative = f"substr({path},length(rtrim(replace(l.root_key,char(92),'/'),'/'))+2)"
        for index, clause in enumerate(body.get("catalog_clauses", [])):
            key = f"clause_{index}"
            value = clause["value"]
            field = clause["field"]
            if field == "folder":
                predicate = f"instr(pvi_casefold({relative}),pvi_casefold(:{key}))=1"
                args[key] = value + "/"
            elif field == "name":
                predicate = f"instr(pvi_casefold({basename}),pvi_casefold(:{key}))>0"
                args[key] = value
            elif field == "date":
                predicate = f"pvi_iso_ns(a.created_at)>=:{key}_start AND pvi_iso_ns(a.created_at)<:{key}_before"
                args[key + "_start"] = utc_nanoseconds(clause["start"])
                args[key + "_before"] = utc_nanoseconds(clause["before"])
            elif field == "score":
                operator = value[:-1] or "="
                predicate = f"json_extract(o.data_json,'$.rating'){operator}:{key}"
                args[key] = int(value[-1])
            elif field == "orientation":
                operator = {"landscape": ">", "square": "=", "portrait": "<"}[value]
                predicate = f"a.width{operator}a.height"
            else:
                predicate = f"COALESCE(json_extract(o.data_json,'$.favorite'),0)=:{key}"
                args[key] = int(value == "yes")
            where.append(f"NOT COALESCE(({predicate}),0)" if clause["exclude"] else f"({predicate})")
        if body["favorite"] is not None:
            where.append("COALESCE(json_extract(o.data_json,'$.favorite'),0)=:fav")
            args["fav"] = int(body["favorite"])
        grouping = body.get("group_by", "none")
        sort_keys = body.get("sort_keys") or []
        folder = f"rtrim(substr({path},1,length({path})-length({basename})), '/')"
        people_revision = None
        group_columns = ""
        group_cte = ""
        group_join = ""
        if grouping == "people" or any(key.startswith("people_") for key in sort_keys):
            from pvi_core.people.catalog import Catalog, gallery_revision
            people_revision = gallery_revision(tx)
            args["gallery_groups"] = Catalog(tx, membership_only=True).gallery_groups()
            group_cte = "gallery_groups AS MATERIALIZED (SELECT key AS aid, value AS person FROM json_each(:gallery_groups)), "
            group_join = "LEFT JOIN gallery_groups gg ON gg.aid=a.asset_id"
            group_columns = """, json_extract(gg.person,'$[0]') AS person_key,
                json_extract(gg.person,'$[1]') AS person_label, json_extract(gg.person,'$[2]') AS group_priority"""
        if grouping == "people":
            group_columns += """, json_extract(gg.person,'$[0]') AS group_key,
                json_extract(gg.person,'$[1]') AS group_label"""
        elif grouping != "none":
            dates = "f.mtime_ns / 1000000000,'unixepoch','localtime'"
            group = {
                "path": folder,
                "format": "a.format",
                "week": f"date({dates},'-6 days','weekday 1')",
                "month": f"strftime('%Y-%m',{dates})",
                "year": f"strftime('%Y',{dates})",
            }[grouping]
            group_columns += f", {group} AS group_key, {group} AS group_label"
        gallery_assets = body.get("gallery_assets")
        scoped_order = gallery_assets is not None
        if scoped_order:
            args["gallery_assets"] = json.dumps(gallery_assets)
            group_cte += ("selected_gallery AS MATERIALIZED ("
                          "SELECT key AS scope_ordinal,value AS scope_asset FROM json_each(:gallery_assets)), ")
            group_join += " JOIN selected_gallery sg ON sg.scope_asset=a.asset_id"
            group_columns += ", sg.scope_ordinal"
        folder_column = f", {folder} AS parent_path" if any(key.startswith("path_") for key in sort_keys) else ""
        columns = f"""a.asset_id,a.sha256,a.width,a.height,a.format,a.created_at AS imported_at,
          f.file_id,f.revision AS file_revision,f.normalized_path AS display_path,f.size,f.mtime_ns,l.library_id,l.revision AS library_revision,l.root,
          o.event_id AS organization_event_id,json_extract(o.data_json,'$.rating') AS rating,
          COALESCE(json_extract(o.data_json,'$.favorite'),0) AS favorite,COALESCE(o.revision,0) AS organization_revision,
          row_number() OVER(PARTITION BY a.asset_id ORDER BY f.normalized_path,f.file_id) AS choice,
          {basename} AS display_name{folder_column}{group_columns}"""
        def matched_cte(extra=""):
            return f"WITH {group_cte}candidates AS (SELECT {columns} FROM assets a JOIN asset_files f USING(asset_id) JOIN libraries l USING(library_id) JOIN asset_visibility v USING(asset_id) {latest} {group_join} WHERE {' AND '.join(where)}{extra}), matched AS (SELECT * FROM candidates WHERE choice=1) "

        cte = matched_cte()
        sort_name, direction = body["sort"].rsplit("_", 1)
        sort_columns = {
            "name": "display_name COLLATE NOCASE",
            "imported": "imported_at",
            "modified": "mtime_ns",
            "bytes": "size",
            "area": "width*height",
            "path": "display_path COLLATE NOCASE",
            "created": "pvi_file_birth_ns(display_path)",
            "format": "format",
            "rating": "rating",
            "orientation": "CASE WHEN width>height THEN 0 WHEN width=height THEN 1 ELSE 2 END",
        }
        revisions = {"catalog": self.store.revision(tx), "asset_user": self.store.revision(tx, "asset_user")}
        normalized = {
            k: (v.isoformat() if hasattr(v, "isoformat") else v)
            for k, v in body.items()
            if k not in {"cursor", "limit", "page_offset"}
        }
        if normalized.get("catalog_clauses"):
            normalized["catalog_clauses"] = [
                {key: value.isoformat() if hasattr(value, "isoformat") else value for key, value in clause.items()}
                for clause in normalized["catalog_clauses"]
            ]
        store_id = self.store.local_user(tx)
        signature = checksum(
            {
                "read_version": 3,
                "store_id": store_id,
                "filters": normalized,
                "revisions": revisions,
                "candidate_ids": candidate_ids,
                **({"people": people_revision} if people_revision is not None else {}),
            }
        )
        offset = offset_for(body["cursor"], signature)
        tag_prefix = []
        group_order = []
        if grouping != "none":
            group_field = "modified" if grouping in {"week", "month", "year"} else grouping
            group_direction = next(
                (key.rsplit("_", 1)[-1] for key in sort_keys if key.startswith(group_field + "_")),
                "desc" if group_field == "modified" else "asc",
            )
            group_order = [f"group_label COLLATE NOCASE {group_direction} NULLS LAST", "group_key"]
            if grouping == "people":
                priority = "DESC" if "people_asc" in sort_keys else "ASC"
                group_order.insert(0, f"group_priority {priority} NULLS LAST")
        terms = list(group_order)
        if sort_keys:
            for item in sort_keys:
                field, arrow = item.rsplit("_", 1)
                if field == "tags":
                    tag_prefix = terms.copy()
                    continue
                if field == "people":
                    if grouping != "people":
                        priority = "DESC" if arrow == "asc" else "ASC"
                        terms.extend([f"group_priority {priority} NULLS LAST",
                                      "person_label COLLATE NOCASE NULLS LAST", "person_key NULLS LAST"])
                    continue
                expression = "parent_path COLLATE NOCASE" if field == "path" else sort_columns[field]
                terms.append(f"{expression} {arrow} NULLS LAST")
            if sort_keys[0].startswith("path_"):
                terms.append(f"display_name COLLATE NOCASE {sort_keys[0].rsplit('_', 1)[-1]}")
            direction = sort_keys[0].rsplit("_", 1)[-1]
        else:
            terms.append("scope_ordinal" if scoped_order else f"{sort_columns[sort_name]} {direction} NULLS LAST")
        order = ",".join(terms + [f"asset_id {direction}", f"file_id {direction}"])
        rank = f", dense_rank() OVER (ORDER BY {','.join(tag_prefix)}) AS tag_sort_rank" if tag_prefix else ""


        def statement(sql):
            value = text(sql)
            for key in ("ids", "formats", "candidate_ids"):
                if key in args:
                    value = value.bindparams(bindparam(key, expanding=True))
            return value

        # For import order the winning file cannot affect rank. A directory
        # path rank depends only on the first available path for each asset.
        unscoped = 3 + bool(ids)
        paged_imports = (
            not scoped_order and not sort_keys and grouping == "none" and
            len(where) == unscoped + len(date_where) and sort_name == "imported"
        )
        paged_paths = (
            not scoped_order and not sort_keys and grouping == "none" and
            bool(directory_where) and len(where) == unscoped + len(directory_where)
            and sort_name == "path" and navigation is None
        )
        library_filter = " AND l.library_id IN :ids" if ids else ""
        dates = "".join(" AND " + predicate for predicate in date_where)
        visible_imports = f"""FROM assets a JOIN asset_visibility v USING(asset_id)
            WHERE v.hidden=0{dates} AND EXISTS (
                SELECT 1 FROM asset_files f JOIN libraries l USING(library_id)
                WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1{library_filter}
            )"""
        simple_modified = (
            stream and not scoped_order and grouping == "none"
            and len(where) == unscoped + len(directory_where) + len(date_where)
            and (sort_keys == [f"modified_{direction.lower()}"] or not sort_keys and sort_name == "modified")
        )
        if simple_modified:
            directory_filters = "".join(" AND " + predicate for predicate in directory_where)
            # Resolve the same available file as the full browse query, without sorting
            # the wide per-copy records or looking up organization events.
            ordered = f"""SELECT a.asset_id FROM assets a JOIN asset_visibility v USING(asset_id)
                JOIN asset_files chosen ON chosen.file_id = (
                    SELECT f.file_id FROM asset_files f JOIN libraries l USING(library_id)
                    WHERE f.asset_id=a.asset_id AND f.status='AVAILABLE' AND l.enabled=1
                    {library_filter}{directory_filters}
                    ORDER BY f.normalized_path,f.file_id LIMIT 1
                )
                WHERE v.hidden=0{dates}
                ORDER BY chosen.mtime_ns {direction} NULLS LAST,a.asset_id {direction}"""
            ids_in_order = tx.connection.execute(statement(ordered), args).scalars()
            return ({"asset_id": identity} for identity in ids_in_order)
        page_index = None
        if paged_imports:
            position_order = f"a.created_at {direction} NULLS LAST,a.asset_id {direction}"
            page_keys = f"SELECT a.asset_id {visible_imports} ORDER BY {position_order}"
            count_keys = "SELECT count(*) " + visible_imports
        elif paged_paths:
            directory_keys = (
                "WITH scope_paths AS MATERIALIZED ("
                "SELECT f.asset_id,min(f.normalized_path) AS display_path FROM asset_files f "
                "JOIN libraries l USING(library_id) WHERE l.enabled=1 AND f.status='AVAILABLE' "
                f"AND l.library_id IN :ids AND {' AND '.join(directory_where)} GROUP BY f.asset_id) "
            )
            visible_paths = (
                "FROM scope_paths JOIN assets a USING(asset_id) "
                "JOIN asset_visibility v USING(asset_id) WHERE v.hidden=0"
            )
            page_keys = (
                f"{directory_keys}SELECT asset_id {visible_paths} "
                f"ORDER BY display_path COLLATE NOCASE {direction} NULLS LAST,asset_id {direction}"
            )
            count_keys = f"{directory_keys}SELECT count(*) {visible_paths}"
        if paged_imports or paged_paths:
            page_index, total = self.imported_ids(tx, signature, statement(page_keys + " LIMIT :size"),
                                                  statement(count_keys), args)
        if stream:
            if page_index is not None:
                if len(page_index) == total:
                    return ({"asset_id": identity} for identity in page_index)
                if paged_paths:
                    rows = tx.connection.execute(statement(page_keys + " LIMIT -1 OFFSET :offset"),
                                                 args | {"offset": len(page_index)})
                    return ({"asset_id": identity} for identity in chain(page_index, rows.scalars()))
                tail = ""
                tail_args = args
                if page_index:
                    last = page_index[-1]
                    imported = tx.connection.execute(
                        text("SELECT created_at FROM assets WHERE asset_id=:id"), {"id": last}
                    ).scalar_one()
                    operator = ">" if direction == "ASC" else "<"
                    tail = f" AND (a.created_at,a.asset_id) {operator} (:anchor_time,:anchor_id)"
                    tail_args = args | {"anchor_time": imported, "anchor_id": last}
                rows = tx.connection.execute(
                    statement(f"SELECT a.asset_id {visible_imports}{tail} ORDER BY {position_order}"), tail_args
                )
                return ({"asset_id": identity} for identity in chain(page_index, rows.scalars()))
            rows = tx.connection.execute(statement(cte + f"SELECT asset_id FROM matched ORDER BY {order}"), args)
            return ({"asset_id": identity} for identity in rows.scalars())
        if page_index is None:
            total = tx.connection.execute(statement(cte + "SELECT count(*) FROM matched"), args).scalar_one()
        if body.get("page_offset") is not None:
            offset = clamped_page_offset(body["page_offset"], total, body["limit"])
        if navigation is not None:
            from pvi_core.kernel.navigation import film_window, target_position

            identity = navigation["current_asset_id"]
            if page_index is not None and len(page_index) == total:
                position = page_index.index(identity) if identity in page_index else None
            else:
                ranked = (
                    cte
                    + f", ranked AS (SELECT *, row_number() OVER(ORDER BY {order})-1 AS nav_position FROM matched) "
                )
                position = tx.connection.execute(
                    statement(ranked + "SELECT nav_position FROM ranked WHERE asset_id=:current"),
                    args | {"current": navigation["current_asset_id"]},
                ).scalar_one_or_none()
            require(position is not None, "NAVIGATION_CURRENT_UNAVAILABLE")
            target = target_position(position, total, navigation["action"])
            if navigation.get("filmstrip"):
                offset, limit = film_window(total, target)
                body = body | {"limit": limit}
            else:
                offset = max(0, target - 1)
                body = body | {"limit": min(total, target + 2) - offset}
        require(offset <= total, "CURSOR_STALE")
        params = args | {"limit": body["limit"], "offset": offset}
        if page_index is not None:
            if min(total, offset + body["limit"]) <= len(page_index):
                page_ids = page_index[offset:offset + body["limit"]]
            else:
                page_ids = tx.connection.execute(
                    statement(page_keys + " LIMIT :limit OFFSET :offset"), params,
                ).scalars().all()
            page_query = statement(
                matched_cte(" AND a.asset_id IN :page_ids")
                + f"SELECT *{rank} FROM matched ORDER BY {order}"
            ).bindparams(bindparam("page_ids", expanding=True))
            params = args | {"page_ids": page_ids}
        else:
            page_query = statement(cte + f"SELECT *{rank} FROM matched ORDER BY {order} LIMIT :limit OFFSET :offset")
        rows = list(self._page_rows(tx.connection.execute(page_query, params).mappings()))
        return {
            **({"position": target, "window_start": offset} if navigation is not None else {}),
            "items": rows,
            "total_count": total,
            **({"page_offset": offset} if body.get("page_offset") is not None else {}),
            "store_id": store_id,
            "next_cursor": f"{signature}:{offset + len(rows)}" if offset + len(rows) < total else None,
            **revisions,
        }

    @staticmethod
    def _page_rows(rows):
        for record in rows:
            row = dict(record)
            row.pop("choice")
            row.pop("person_key", None)
            row.pop("person_label", None)
            root = path_key(Path(row.pop("root"))).replace("\\", "/").rstrip("/")
            normalized_path = row["display_path"].replace("\\", "/")
            row["relative_path"] = normalized_path[len(root) + 1 :]
            row.update(hidden=False, index_state="NOT_PLANNED", favorite=bool(row["favorite"]))
            yield row

    def directories(self, tx, library_id, directory, cursor, limit, q=""):
        prefix = self.prefix(tx, library_id, directory)
        rows = tx.connection.execute(
            text("""SELECT DISTINCT replace(f.normalized_path,char(92),'/') AS path
          FROM asset_files f JOIN asset_visibility v USING(asset_id)
          WHERE library_id=:l AND status='AVAILABLE' AND v.hidden=0
          AND substr(replace(f.normalized_path,char(92),'/'),1,length(:p))=:p"""),
            {"l": library_id, "p": prefix},
        ).scalars()
        needle = q.strip().casefold()
        paths = set()
        for path in rows:
            folders = path[len(prefix) :].split("/")[:-1]
            if needle:
                paths.update(
                    "/".join(folders[:index])
                    for index, name in enumerate(folders, 1)
                    if needle in name.casefold()
                )
            elif folders:
                paths.add(folders[0])
        names = sorted(
            paths,
            key=lambda s: (s.casefold(), s),
        )
        signature = checksum([library_id, directory, self.store.revision(tx), *([needle] if needle else [])])
        offset = offset_for(cursor, signature)
        require(offset <= len(names), "CURSOR_STALE")
        return {
            "items": [
                {
                    "name": n.rsplit("/", 1)[-1],
                    "relative_path": directory.rstrip("/") + "/" + n if directory else n,
                }
                for n in names[offset : offset + limit]
            ],
            "next_cursor": f"{signature}:{offset + limit}" if offset + limit < len(names) else None,
        }
