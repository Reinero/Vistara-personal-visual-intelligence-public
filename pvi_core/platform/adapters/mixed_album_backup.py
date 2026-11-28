"""Offline v3 album reader gate includes historical revisions, not only active definitions."""

import json
import sqlite3
from contextlib import closing

from pvi_core.collections.mixed_rule import validate_mixed_rule
from pvi_core.kernel.tag_types import canonical, checked, require
from pvi_core.kernel.types import PVIError
from pvi_core.taxonomy.query_language import normalize


def requires_mixed_album_reader(database_path):
    try:
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='albums'").fetchone():
                return False
            current = {r["album_id"]: dict(r) for r in db.execute("SELECT * FROM albums")}
            history = [
                dict(r) for r in db.execute("SELECT * FROM album_revisions ORDER BY album_id,revision")
            ]
            concepts = [
                dict(r) | {"aliases": json.loads(r["aliases_json"])}
                for r in db.execute("SELECT * FROM tag_concepts")
            ]
            found = False
            for row in [*current.values(), *history]:
                value = checked(row["definition_json"], row["checksum"])
                require(type(value.get("version")) is int and value["version"] in {1, 2, 3}, "BACKUP_CORRUPT")
                if value["version"] != 3 and "browse_filters" not in value:
                    continue
                found = True
                refs = value.pop("_resolved_concept_ids", None)
                bindings = value.pop("_resolved_concept_bindings", None)
                validate_mixed_rule(value)
                expression, resolved = normalize(value["filter_expression"], concepts)
                require(
                    canonical(expression) == canonical(value["filter_expression"])
                    and refs == sorted(set(resolved))
                    and bindings
                    == {c["slug"]: c["concept_id"] for c in concepts if c["concept_id"] in resolved},
                    "BACKUP_CORRUPT",
                )
            if found:
                grouped = {}
                for row in history:
                    require(row["album_id"] in current, "BACKUP_CORRUPT")
                    grouped.setdefault(row["album_id"], []).append(row)
                for identity, row in current.items():
                    chain = grouped.get(identity, [])
                    require(
                        [r["revision"] for r in chain] == list(range(1, row["revision"] + 1)),
                        "BACKUP_CORRUPT",
                    )
                    require(
                        all(
                            chain[-1][k] == row[k]
                            for k in ("state", "definition_json", "checksum")
                        ),
                        "BACKUP_CORRUPT",
                    )
                    require(chain[-1]["created_at"] == row["updated_at"], "BACKUP_CORRUPT")
            return found
    except (ValueError, TypeError, KeyError, RecursionError, sqlite3.DatabaseError, PVIError) as exc:
        raise PVIError("BACKUP_CORRUPT", "混合查询相册规则或历史引用损坏", 409) from exc
