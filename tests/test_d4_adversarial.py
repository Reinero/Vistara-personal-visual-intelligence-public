# ruff: noqa: F811
import hashlib
import json
import sqlite3

import pytest
from sqlalchemy import text
from test_annotations_api import post
from test_auto_tags import tagged  # noqa: F401
from test_source_corrections_d4 import correction
from test_source_sets_d2 import activate, drain, dual, predict  # noqa: F401

from pvi_core.bootstrap.container import maintenance
from pvi_core.kernel.types import PVIError


def test_global_empty_source_is_dto_error_not_database_failure(dual):
    _, api, _, ids, *_ = dual
    concept = post(
        api, "/api/tags/concepts", dict(canonical_name="a", slug="a", type="general", aliases=[]), status=201
    )
    post(
        api,
        "/api/tags/corrections/v2",
        dict(
            event_format_version=2,
            scope="GLOBAL",
            model_source_id="",
            asset_id=ids[0],
            target_key={"concept_id": concept["concept_id"]},
            action="ADD_CONFIRMED",
            expected_target_revision=0,
        ),
        status=422,
    )


@pytest.mark.parametrize("damage", ["scope", "action", "revision"])
def test_invalid_scope_ledger_cannot_be_backed_up(dual, tmp_path, damage):
    c, api, ps, ids, *_ = dual
    event = post(api, "/api/tags/corrections/v2", correction(ps[0], ids[0]))
    with c.store.write() as tx:
        statement = {"scope": "scope_key='GLOBAL'", "action": "action='UNKNOWN'", "revision": "revision=2"}[
            damage
        ]
        tx.connection.execute(
            text("UPDATE tag_correction_events SET " + statement + " WHERE event_id=:id"),
            {"id": event["event_id"]},
        )
    with pytest.raises(PVIError) as error:
        maintenance().backup(c.store, c.settings.data_dir, tmp_path / "bad")
    assert error.value.code == "BACKUP_CORRUPT"


@pytest.mark.parametrize("damage", ["chunk", "ledger"])
def test_restore_checks_chunk_references_even_when_file_hash_matches(dual, tmp_path, damage):
    c, api, ps, ids, *_ = dual
    predict(dual)
    activate(dual)
    post(api, "/api/tags/corrections/v2", correction(ps[0], ids[0]))
    drain(c)
    backup = tmp_path / "backup"
    maintenance().backup(c.store, c.settings.data_dir, backup)
    db = backup / "pvi.sqlite3"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "DELETE FROM tag_source_chunks"
            if damage == "chunk"
            else "UPDATE tag_correction_events SET revision=2"
        )
    manifest = json.loads((backup / "manifest.json").read_text())
    manifest["files"]["pvi.sqlite3"] = hashlib.sha256(db.read_bytes()).hexdigest()
    (backup / "manifest.json").write_text(json.dumps(manifest))
    target = tmp_path / "restore"
    with pytest.raises(PVIError) as error:
        maintenance().restore(backup, target)
    assert error.value.code == "BACKUP_CORRUPT"
    assert not (target / "db/pvi.sqlite3").exists()
