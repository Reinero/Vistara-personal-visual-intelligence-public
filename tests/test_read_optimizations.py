# ruff: noqa: F811
import random

import pytest
from test_auto_tags import tagged  # noqa: F401
from test_multi_source_queries_d3 import scope
from test_source_sets_d2 import activate, dual, predict  # noqa: F401

from pvi_core.kernel.tag_types import canonical
from pvi_core.taxonomy.candidate_counts import CandidateCounts
from pvi_core.taxonomy.governance import TagGovernance
from pvi_core.taxonomy.multi_source_query import prepare


@pytest.mark.parametrize("support", ["ANY", "ALL"])
def test_exact_candidate_bitsets_match_three_valued_oracle(support):
    rng = random.Random(42)
    concepts = [
        dict(concept_id=f"c{i}", slug=f"c{i}", display_name=f"c{i}", aliases=[], type="general")
        for i in range(3)
    ]
    assets = [dict(asset_id=str(i)) for i in range(30)]
    empty = TagGovernance.compile(
        dict(
            profile=None,
            model=None,
            vocabulary=None,
            assets=assets,
            concepts=concepts,
            corrections=[],
            prediction_revision=0,
        ),
        {},
    )
    sources = {}
    for sid in ("s1", "s2"):
        labels = [
            dict(label_id=str(i), name=f"tag{i // 2}", category="general" if i % 2 else "disabled")
            for i in range(6)
        ]
        if sid == "s2":
            labels = labels[:4]
        mapping = {label["label_id"]: f"c{int(label['label_id']) // 2}" for label in labels}
        rows = {}
        for asset in assets:
            row = {
                **empty["assets"][asset["asset_id"]],
                "ready": rng.choice([True, False]),
                "predicted": [],
                "suppressed": [],
            }
            for label in labels:
                if row["ready"] and label["category"] == "general" and rng.random() < 0.4:
                    row["predicted"].append(
                        dict(
                            label_id=label["label_id"],
                            raw_tag=label["name"],
                            category=label["category"],
                            concept_id=mapping[label["label_id"]],
                        )
                    )
            if rng.random() < 0.5:
                row["suppressed"].append(
                    canonical(dict(namespace="synthetic", raw_category="general", raw_tag="tag1"))
                )
            if rng.random() < 0.3:
                row["suppressed"].append(canonical({"concept_id": "c2"}))
                row["predicted"] = [t for t in row["predicted"] if t["concept_id"] != "c2"]
            rows[asset["asset_id"]] = row
        sources[sid] = {
            **empty,
            "assets": rows,
            "labels": labels,
            "namespace": "synthetic",
            "vocabulary": {"mappings": mapping},
            "profile": {"policy": {"enabled_categories": ["general"]}},
        }
    empty["assets"]["0"]["confirmed"] = [canonical({"concept_id": "c0"})]
    data = prepare(
        {**empty, "source_views": sources, "conflict_groups": [["c0", "c1"]]},
        ["s1", "s2"],
        scope(support=support),
    )
    g = object.__new__(TagGovernance)
    context = g.match_context(data)
    index = CandidateCounts(data, assets)
    for mode in ("EFFECTIVE", "PREDICTED", "CONFIRMED"):
        for field, values in (
            ("raw_tag", ["tag0", "tag1", "tag2", "outside"]),
            ("canonical", ["c0", "c1", "c2"]),
        ):
            for value in values:
                expression = {"root": dict(kind="predicate", field=field, value=value)}
                truth = [g.match(data, a, expression, mode, context) for a in assets]
                actual = index.count(field, value, mode)
                assert actual[0] == sum(t is True for t in truth)
                assert actual[2] == sum(t is None for t in truth)
        for expression in (
            {"root": {"kind": "not", "child": {"kind": "predicate", "field": "raw_tag", "value": "outside"}}},
            {
                "root": {
                    "kind": "group",
                    "op": "AND",
                    "children": [
                        {"kind": "predicate", "field": "canonical", "value": "c0"},
                        {"kind": "not", "child": {"kind": "predicate", "field": "raw_tag", "value": "tag2"}},
                    ],
                }
            },
        ):
            true, false = index.expression(expression["root"], mode)
            truth = [g.match(data, a, expression, mode, context) for a in assets]
            assert true.bit_count() == sum(v is True for v in truth)
            assert false.bit_count() == sum(v is False for v in truth)


def test_hybrid_reads_publication_owner_once_per_request(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    calls = []
    original = c.source_sets.pub.read

    def counted(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(c.source_sets.pub, "read", counted)
    body = dict(
        query_schema_version=3,
        label_scope="PREDICTED",
        prediction_scope=scope(),
        filter_query="raw_tag:test_shape",
        tag_query="NOT raw_tag:blue_sky",
    )
    assert api.post("/api/search/hybrid", json=body).status_code == 200
    assert len(calls) == 1
    assert api.post("/api/search/hybrid", json=body).status_code == 200
    assert len(calls) == 2


def test_validated_generation_reuse_invalidates_on_external_sql(dual, monkeypatch):
    import sqlite3

    from pvi_core.kernel.types import PVIError

    c, api, *_ = dual
    predict(dual)
    activate(dual)
    chunks = []
    original = c.source_sets.pub.chunk

    def counted(*args):
        chunks.append(1)
        return original(*args)

    c.source_sets.pub._validated = None
    monkeypatch.setattr(c.source_sets.pub, "chunk", counted)
    with c.store.read() as tx:
        c.tag_governance.projection(tx)
    count = len(chunks)
    with c.store.read() as tx:
        c.tag_governance.projection(tx)
    assert len(chunks) == count and count > 0
    with sqlite3.connect(c.store.path) as connection:
        connection.execute(
            "UPDATE tag_source_chunks SET checksum='corrupt' WHERE chunk_id=(SELECT chunk_id FROM tag_source_chunks LIMIT 1)"
        )
    with c.store.read() as tx, pytest.raises(PVIError):
        c.tag_governance.projection(tx)
    assert len(chunks) > count


def test_offline_formats_share_one_backup_restore_registration(dual, tmp_path, monkeypatch):
    from pvi_core.bootstrap.container import maintenance

    c, *_ = dual
    operations = maintenance()
    paths = []
    monkeypatch.setitem(
        operations.DATABASE_VALIDATORS, "synthetic_new_format", lambda path: paths.append(path)
    )
    operations.backup(c.store, c.settings.data_dir, tmp_path / "backup")
    operations.restore(tmp_path / "backup", tmp_path / "restored")
    assert len(paths) == 2


def test_backup_rejects_missing_cache_invalidation_trigger(dual, tmp_path):
    from sqlalchemy import text

    from pvi_core.bootstrap.container import maintenance
    from pvi_core.kernel.types import PVIError

    c, *_ = dual
    with c.store.write() as tx:
        tx.connection.execute(text("DROP TRIGGER read_integrity_tag_source_chunks_update"))
    with pytest.raises(PVIError) as error:
        maintenance().backup(c.store, c.settings.data_dir, tmp_path / "bad")
    assert error.value.code == "BACKUP_CORRUPT"


def test_schema16_backup_migration_keeps_source_events(dual, tmp_path):
    from source_correction_fixtures import remove_read_integrity
    from sqlalchemy import text
    from test_annotations_api import post
    from test_source_corrections_d4 import correction

    from pvi_core.bootstrap.container import build, maintenance
    from pvi_core.platform.adapters.database import Database
    from pvi_core.platform.config import Settings

    c, api, profiles, ids, *_ = dual
    saved = post(api, "/api/tags/corrections/v2", correction(profiles[0], ids[0]))
    from execution_recipe_fixtures import revert_fixture_prediction_table

    revert_fixture_prediction_table(c.store)
    with c.store.write() as tx:
        remove_read_integrity(tx.connection)
        tx.connection.execute(text("UPDATE alembic_version SET version_num='0016_source_corrections'"))
    maintenance().backup(c.store, c.settings.data_dir, tmp_path / "backup16")
    maintenance().restore(tmp_path / "backup16", tmp_path / "restored")
    store = Database(tmp_path / "restored")
    store.initialize()
    store.engine.dispose()
    restored = build(Settings(data_dir=tmp_path / "restored", modules={"taxonomy": True}))
    try:
        with restored.store.read() as tx:
            events = restored.tag_governance.history(tx, ids[0], all_scopes=True)
            assert events[0]["event_id"] == saved["event_id"] and events[0]["scope"] == "SOURCE"
            assert restored.tags.repo.read_integrity(tx) == 0
    finally:
        restored.store.engine.dispose()
