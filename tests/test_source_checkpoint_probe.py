from pathlib import Path

# ruff: noqa: F811
"""Exercise the production row writer through interrupted publication and restore."""

import pytest
from test_source_sets_d2 import dual, tagged  # noqa: F401
from test_source_sets_d2 import test_multiple_chunks_resume_only_complete_prefix as exercise_retry

from pvi_core.taxonomy.source_publication import SourcePublications


@pytest.mark.parametrize("paged", [False, True])
def test_split_ordinal_checkpoint_through_worker(dual, monkeypatch, tmp_path, paged):
    original = SourcePublications.append_checkpoint
    writes = []

    def observe(self, tx, bid, items):
        original(self, tx, bid, items)
        count = tx.connection.exec_driver_sql(
            "SELECT count FROM tag_source_progress WHERE build_id=?", (bid,)
        ).scalar_one()
        assert count == len(items)
        writes.append((bid, count))

    monkeypatch.setattr(SourcePublications, "append_checkpoint", observe)
    exercise_retry(dual, monkeypatch, tmp_path, paged)
    assert len(writes) > 1
    assert len(set(writes)) == len(writes)


def test_reclaim_keeps_unfinished_build_as_only_owner(dual, monkeypatch):
    import json

    from test_source_sets_d2 import activate, drain, predict

    c, _, _, _, sid, _ = dual
    pub = c.source_sets.pub
    monkeypatch.setattr("pvi_core.workflows.source_sets.STABLE_CHUNK_MIN_ASSETS", 1)
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        old = c.tags.sources.pointer(tx)["projection_id"]
        cid = json.loads(pub.projection_record(tx, old)["data_json"])["chunks"][0]
        pending = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
    job = c.jobs.claim("checkpoint-regression")
    assert job["job_id"] == pending["job_id"]
    with c.store.write() as tx:
        pub.append_checkpoint(tx, pending["build_id"], [cid])
        c.jobs.finish(tx, job["job_id"], job["lease_token"], "FAILED")
    monkeypatch.setattr("pvi_core.workflows.source_sets.STABLE_CHUNK_MIN_ASSETS", 100000)
    with c.store.write() as tx:
        c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
    drain(c)
    with c.store.write() as tx:
        active = c.tags.sources.pointer(tx)["projection_id"]
        assert cid not in json.loads(pub.projection_record(tx, active)["data_json"])["chunks"]
        result = pub.retired_publications(tx, apply=True)
        assert result["retired_projections"] > 0
        assert not pub.projection_header(tx, old)
        assert pub.chunk(tx, cid)
        assert json.loads(pub.build(tx, pending["build_id"])["chunks_json"]) == [cid]


@pytest.mark.parametrize("damage", ["gap", "tail", "swap", "missing_head"])
def test_damaged_row_checkpoint_is_not_a_shorter_prefix(dual, damage):
    from test_source_sets_d2 import activate, predict

    from pvi_core.kernel.types import PVIError
    from pvi_core.taxonomy.adapters import source_checkpoints

    c, _, _, _, sid, _ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        pending = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
        bid = pending["build_id"]
        db = tx.connection.connection.driver_connection
        ids = [row[0] for row in db.execute("SELECT chunk_id FROM tag_source_chunks LIMIT 2")]
        if len(ids) == 1:
            chunk = c.source_sets.pub.chunk(tx, ids[0])
            ids.append(c.source_sets.pub.save_chunk(tx, chunk | {"index": chunk["index"] + 1}))
        assert len(set(ids)) == 2
        for i in range(2):
            c.source_sets.pub.append_checkpoint(tx, bid, ids[: i + 1])
        c.source_sets.pub.append_checkpoint(tx, bid, ids)
        assert source_checkpoints.chunks(db, bid, source_checkpoints.MARK) == ids
        with pytest.raises(PVIError):
            c.source_sets.pub.append_checkpoint(tx, bid, [ids[0], ids[0]])
        if damage in ("gap", "tail"):
            db.execute(
                "DELETE FROM tag_source_progress_parts WHERE build_id=? AND ordinal=?",
                (bid, int(damage == "tail")),
            )
        elif damage == "swap":
            db.execute(
                "UPDATE tag_source_progress_parts SET chunk_id=CASE ordinal WHEN 0 THEN ? ELSE ? END WHERE build_id=?",
                (*reversed(ids), bid),
            )
        else:
            db.execute("DELETE FROM tag_source_progress WHERE build_id=?", (bid,))
        with pytest.raises(PVIError, match="."):
            source_checkpoints.chunks(db, bid, source_checkpoints.MARK)
        with pytest.raises(PVIError):
            c.source_sets.pub.gc(tx, apply=True)


def test_rollback_export_failure_leaves_verified_copy_at_new_schema(dual, tmp_path, monkeypatch):
    import sqlite3

    from alembic.config import Config
    from execution_recipe_fixtures import restore_empty_people_0045
    from test_source_sets_d2 import activate, predict

    from pvi_core.platform.adapters.maintenance import backup
    from pvi_core.taxonomy.adapters.source_checkpoints import REVISION
    from scripts import export_checkpoint_0036 as exporter

    c, _, _, _, sid, _ = dual
    predict(dual)
    activate(dual)
    with c.store.write() as tx:
        request = c.source_sets.queue(tx, c.source_sets.freeze(tx, sid))
        cfg = Config()
        cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
        cfg.attributes["connection"] = tx.connection
        restore_empty_people_0045(cfg, tx.connection)
        exporter.command.downgrade(cfg, REVISION)
    archive = tmp_path / "backup"
    backup(c.store, c.settings.data_dir, archive)
    downgrade = exporter.command.downgrade

    def fail_after_ddl(cfg, target_revision):
        downgrade(cfg, target_revision)
        raise RuntimeError("simulated export interruption")

    monkeypatch.setattr(exporter.command, "downgrade", fail_after_ddl)
    target = tmp_path / "new-copy"
    with pytest.raises(RuntimeError, match="simulated"):
        exporter.export_0036(archive, target)
    for path in (target / "db/pvi.sqlite3", archive / "pvi.sqlite3", c.store.path):
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == REVISION
            assert db.execute(
                "SELECT count FROM tag_source_progress WHERE build_id=?", (request["build_id"],)
            ).fetchone() == (0,)
