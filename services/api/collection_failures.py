"""Paged ingest failure receipts. Original files are touched only for explicit locate."""

import json
from pathlib import Path

from sqlalchemy import bindparam, text

from pvi_core.jobs.ingest_failures import GROUPS, failure_query
from pvi_core.kernel.types import PVIError
from pvi_core.platform.file_safety import has_link, path_key
from pvi_core.workflows.collection_changes import collection_path


def failure_groups(counts):
    groups = {group: sum(counts.get(code, 0) for code in codes) for group, codes in GROUPS.items()}
    return groups | {"other": sum(counts.values()) - sum(groups.values())}


def relative_path(row, details):
    if name := details.get("path"):
        return name
    if row["item_key"].startswith("SCANPATH:"):
        return row["item_key"].removeprefix("SCANPATH:")
    return None


def list_failures(c, tx, job, root, group, after, limit):
    rows = tx.connection.execute(failure_query("""
        SELECT item_key,error_code,details_json FROM job_items
        WHERE job_id=:job AND state='FAILED' AND item_key>:after AND
        """, group, tail=" ORDER BY item_key LIMIT :limit"),
        {"job": job["job_id"], "after": after, "limit": limit + 1}).mappings().all()
    items = []
    legacy_paths = {}
    for row in rows[:limit]:
        details = json.loads(row["details_json"]) if row["details_json"] else {}
        name = relative_path(row, details)
        item = {**details, "key": row["item_key"], "path": name, "code": row["error_code"]}
        if name and "size_bytes" not in item:
            legacy_paths[path_key(collection_path(Path(root), name))] = item
        items.append(item)
    if legacy_paths:
        for path, size in tx.connection.execute(text("""
            SELECT normalized_path,size FROM asset_files WHERE library_id=:lib AND normalized_path IN :paths
            """).bindparams(bindparam("paths", expanding=True)),
            {"lib": job["library_id"], "paths": list(legacy_paths)}):
            legacy_paths[path]["registered_size_bytes"] = size
    return {
        "items": items,
        "next_cursor": items[-1]["key"] if len(rows) > limit else None,
        "current_source_budget": c.assets.ingest_source_budget() if group == "limit" else None,
    }


def failure_file(c, tx, job, key):
    row = tx.connection.execute(text("""
        SELECT item_key,details_json FROM job_items WHERE job_id=:job AND item_key=:key AND state='FAILED'
        """), {"job": job["job_id"], "key": key}).mappings().first()
    name = relative_path(row, json.loads(row["details_json"] or "{}")) if row else None
    library = c.assets.library(tx, job["library_id"])
    if not name or not library["enabled"] or library["retired_at"]:
        raise PVIError("FAILURE_FILE_UNAVAILABLE", "找不到这条失败回执对应的原文件。", 404)
    root = Path(library["root"])
    target = collection_path(root, name)
    try:
        if not has_link(target) and target.is_file() and target.resolve().is_relative_to(root.resolve()):
            return {"path": str(target)}
    except (OSError, ValueError, RuntimeError):
        pass
    raise PVIError("FAILURE_FILE_UNAVAILABLE", "原文件已移动或不可访问。", 404)


UNRESOLVED_IMPORT_ITEM = """
    NOT EXISTS (
        SELECT 1 FROM jobs original JOIN libraries l USING(library_id)
        WHERE original.job_id=i.job_id AND l.enabled=1 AND l.retired_at IS NULL
          AND (
            (i.item_key GLOB 'SCANPATH:*' AND EXISTS (
                SELECT 1 FROM asset_files f
                WHERE f.library_id=l.library_id AND f.normalized_path=pvi_scan_path(l.root,substr(i.item_key,10))
                  AND f.status='AVAILABLE' AND f.asset_id IS NOT NULL
            )) OR (i.asset_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM asset_files f
                WHERE f.asset_id=i.asset_id AND f.library_id=l.library_id AND f.status='AVAILABLE'
            )) OR (i.item_key GLOB 'SCAN:*' AND EXISTS (
                SELECT 1 FROM jobs scan CROSS JOIN job_items later
                    ON later.job_id=scan.job_id AND later.item_key=i.item_key
                JOIN asset_files f ON f.asset_id=later.asset_id AND f.library_id=l.library_id
                WHERE scan.library_id=l.library_id AND scan.created_at>=original.created_at
                  AND later.state='SUCCEEDED' AND f.status='AVAILABLE'
            ))
          )
    )
"""


EXPECTED_IMPORT_SKIP = "(i.state='SKIPPED' AND i.error_code IS 'UNSUPPORTED_FORMAT')"


def import_issue_counts(tx, job_id):
    rows = tx.connection.execute(text("""
        SELECT CASE WHEN NOT (""" + UNRESOLVED_IMPORT_ITEM + """) THEN 'resolved'
                    WHEN """ + EXPECTED_IMPORT_SKIP + """ THEN 'ignored'
                    ELSE lower(i.state) END AS issue_status, count(*) AS amount
        FROM job_items i WHERE i.job_id=:id AND i.state IN ('FAILED','SKIPPED')
        GROUP BY issue_status
    """), {"id": job_id})
    counts = {"resolved": 0, "failed": 0, "skipped": 0, "ignored": 0}
    counts.update(rows.tuples().all())
    return counts
