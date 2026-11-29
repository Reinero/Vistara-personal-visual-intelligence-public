import json

import pytest
from sqlalchemy import text
from test_auto_tags import queue, tagged  # noqa: F401

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.prediction_maintenance import pack_predictions, unpack_predictions
from services.worker.main import run_worker


def output(container):
    with container.store.read() as tx:
        row = dict(tx.connection.execute(text("SELECT * FROM tag_prediction_artifacts")).mappings().one())
    return row, container.taggers.output(row)


def test_prediction_pack_v7_restore_and_loose_rollback(tagged, tmp_path):  # noqa: F811
    pytest.importorskip("zstandard")
    c, _, profile, asset_id, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    before, expected = output(c)
    stats = pack_predictions(c.store, c.settings.data_dir, 16)
    assert stats["predictions"] == 1
    packed, decoded = output(c)
    assert packed["output_ref"] != before["output_ref"]
    assert packed | {"output_ref": before["output_ref"]} == before
    assert decoded == expected
    assert (c.settings.data_dir / before["output_ref"]).exists()

    with c.store.write() as tx:
        manifest = c.taggers.manifest(tx, profile["fingerprint"])
        changed = c.tags.create_profile(
            tx,
            dict(
                tagger_fingerprint=profile["fingerprint"],
                vocabulary_pack_version=profile["vocabulary_version"],
                policy=profile["policy"] | {"thresholds": {"general": 1.0}},
            ),
            manifest,
        )
        member = {"source_id": changed["model_source_id"], "profile_id": changed["profile_id"]}
        source = c.source_sets.create(
            tx,
            dict(
                format_version=1,
                aggregation_version=1,
                members=[member],
                conflict_groups=[],
            ),
        )
        frozen = c.source_sets.freeze(tx, source["source_set_id"], activate=True)
        publish = c.source_sets.queue(tx, frozen)
    run_worker(c, once=True)
    with c.store.read() as tx:
        assert c.jobs.get(tx, publish["job_id"])["state"] == "SUCCEEDED"
        publication = c.tag_governance.projection(tx)["data"]
        view = publication["source_views"][member["source_id"]]["assets"][asset_id]
        assert view["ready"] and not view["predicted"]

    service = maintenance()
    backup = tmp_path / "packed-backup"
    service.backup(c.store, c.settings.data_dir, backup)
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf8"))
    assert manifest["format_version"] == 7
    restored = c.settings.model_copy(update={"data_dir": tmp_path / "restored"})
    service.restore(backup, restored.data_dir)
    reopened = build(restored)
    try:
        assert output(reopened) == (packed, expected)
        assert unpack_predictions(reopened.store, restored.data_dir) == {"predictions": 1}
        assert output(reopened) == (before, expected)
        loose_backup = tmp_path / "loose-backup"
        service.backup(reopened.store, restored.data_dir, loose_backup)
        loose_manifest = json.loads((loose_backup / "manifest.json").read_text(encoding="utf8"))
        assert loose_manifest["format_version"] <= 6
        assert not any("pack-v1/" in name for name in loose_manifest["files"])
    finally:
        reopened.store.engine.dispose()
    shard = next(backup.glob("tag-predictions/pack-v1/*/*.zst"))
    with shard.open("r+b") as stream:
        first = stream.read(1)[0]
        stream.seek(0)
        stream.write(bytes([first ^ 255]))
    with pytest.raises(PVIError) as exc:
        service.inspect_backup(backup)
    assert exc.value.code == "BACKUP_CORRUPT"

def test_online_frame_is_lossless_and_rejects_damage(tmp_path):
    import hashlib

    from pvi_core.vision.adapters.prediction_pack import encode_output, read_frame

    raw = b'{"scores":[' + b"0.125," * 8000 + b"1]}"
    digest = hashlib.sha256(raw).hexdigest()
    frame, suffix = encode_output(raw)
    assert suffix == ".json.zst" and len(frame) < len(raw)
    path = tmp_path / (digest + suffix)
    path.write_bytes(frame)
    assert read_frame(path, digest) == raw
    path.write_bytes(frame[:-1])
    with pytest.raises(ValueError):
        read_frame(path, digest)
