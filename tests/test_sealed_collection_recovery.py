# ruff: noqa: F811
from test_annotations_api import grade, post
from test_retrieval_plans import plans  # noqa: F401
from test_sealed_access import sealed  # noqa: F401
from test_sealed_collection import confirm, freeze, ready

from pvi_core.evaluation.sealed_collection import PlanAnnotations


def test_confirmation_retract_stales_snapshot_without_rewriting_queries(sealed):
    c, api, _, root, q, item = ready(sealed)
    query_hash = api.get(root).json()["project"]["query_set_hash"]
    confirm(api, root, q)
    assert api.get(root).json()["project"]["query_set_hash"] == query_hash
    post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=201)
    snap = freeze(api, root)
    with c.store.read() as tx:
        raw = c.annotations.one(tx, "queries", query_version=q["query_version"])
    confirm(api, root, q, "RETRACT", 1)
    assert api.get(root).json()["project"]["state"] == "SEALED_READY"
    confirm(api, root, q, "CONFIRM", 2)
    assert api.get(root + f"/snapshots/{snap['snapshot_id']}").json()["validity"] == "STALE"
    with c.store.read() as tx:
        assert c.annotations.one(tx, "queries", query_version=q["query_version"]) == raw


def test_missing_preview_never_creates_grade(sealed):
    c, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)
    with c.store.read() as tx:
        ref = c.assets.detail(tx, item["asset_id"])["thumbnail_ref"]
    (c.settings.data_dir / "thumbnails" / ref).unlink()
    post(api, root + f"/items/{item['item_id']}/judgments", grade(0), status=409)
    assert api.get(root).json()["project"]["progress"]["unjudged"] == 1


def test_backup_restores_plan_collection_and_receipts(sealed, tmp_path):
    from pvi_core.bootstrap.container import build, maintenance

    c, api, plan, root, q, item = ready(sealed)
    confirm(api, root, q)
    post(api, root + f"/items/{item['item_id']}/judgments", grade(0), "backup-grade", 201)
    snap = freeze(api, root)
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "collection-backup")
    maintenance().restore(tmp_path / "collection-backup", tmp_path / "collection-restored")
    restored = build(c.settings.model_copy(update={"data_dir": tmp_path / "collection-restored"}))
    scoped = PlanAnnotations(restored.sealed_access, plan["plan_id"])
    with restored.store.read() as tx:
        pid = scoped.context(tx)["project_id"]
        assert scoped.queries(tx, pid)[0]["human_confirmed"]
        assert scoped.item(tx, pid, item["item_id"])["grade"] == 2
        assert scoped.snapshot(tx, pid, snap["snapshot_id"])["checksum"] == snap["checksum"]
    receipt = restored.store.resolve(
        "POST", root + f"/items/{item['item_id']}/judgments", "backup-grade", authorize=scoped.context
    )
    assert receipt["state"] == "FOUND"
    restored.store.engine.dispose()


def test_snapshot_schema_upgrade_preserves_existing_development_rows(tmp_path):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    from pvi_core.platform.adapters.database import Database

    store = Database(tmp_path / "legacy-snapshots")
    store.path.parent.mkdir(parents=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "migrations"))
    with store.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0007_sealed_access")
        conn.execute(
            text(
                "INSERT INTO annotation_projects(project_id,name,purpose,state,source_json,source_catalog_revision,pool_hash,protocol_version,query_set_hash,created_at,updated_at) VALUES('p','legacy','DEVELOPMENT','ACTIVE','{}',1,'pool','protocol','queries','before','before')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO annotation_snapshots VALUES('s','p','DEVELOPMENT',1,2,3,:body,'old-checksum','before')"
            ),
            {"body": '{"sentinel":true}'},
        )
    with store.read() as tx:
        before = list(tx.connection.exec_driver_sql("SELECT * FROM annotation_snapshots").mappings())
    store.initialize()
    with store.read() as tx:
        assert list(tx.connection.exec_driver_sql("SELECT * FROM annotation_snapshots").mappings()) == before
        assert tx.connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []
    store.engine.dispose()


def test_missing_item_row_cannot_shrink_fixed_denominator(sealed):
    from sqlalchemy import text

    c, api, _, root, q, item = ready(sealed)
    confirm(api, root, q)
    with c.store.write() as tx:
        tx.connection.execute(text("DELETE FROM annotation_items WHERE item_id=:i"), {"i": item["item_id"]})
    project = api.get(root).json()["project"]
    assert project["progress"]["total"] == 1 and project["progress"]["unjudged"] == 1
    post(
        api, root + "/snapshots", {"expected_annotation_revision": project["annotation_revision"]}, status=409
    )
