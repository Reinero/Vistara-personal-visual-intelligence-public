# ruff: noqa: F811
import pytest
from PIL import Image
from test_annotations_api import post
from test_auto_tags import queue, selection, tagged  # noqa: F401

from pvi_core.kernel.tag_types import canonical, checksum
from services.worker.main import run_worker


def test_retry_cannot_bypass_another_active_overlapping_run(tagged):
    c, api, p, aid, *_ = tagged
    first, _ = queue(tagged)
    post(api, f"/api/jobs/{first['job_id']}/cancel", {})
    s = api.post(
        "/api/tags/predictions/preview-selection",
        json={"profile_id": p["profile_id"], "asset_ids": [aid], "include_hidden": True},
    ).json()
    other = post(
        api,
        "/api/tags/prediction-runs",
        {
            "selection_id": s["selection_id"],
            "profile_id": p["profile_id"],
            "expected_catalog_revision": s["catalog_revision"],
        },
        status=202,
    )
    post(api, f"/api/jobs/{first['job_id']}/retry", {}, status=409)
    assert api.get("/api/jobs/" + other["job_id"]).json()["state"] == "QUEUED"


def test_prediction_assignment_cannot_read_another_asset_output(tagged):
    c, api, p, aid, source, _ = tagged
    queue(tagged)
    run_worker(c, once=True)
    Image.new("RGB", (25, 25), "red").save(source / "second.png")
    with c.store.write() as tx:
        lib = c.assets.libraries(tx)[0]
        c.workflows.queue(tx, lib["library_id"], True)
    run_worker(c, once=True)
    other = next(a["asset_id"] for a in api.get("/api/assets").json()["items"] if a["asset_id"] != aid)
    with c.store.write() as tx:
        prediction = c.tags.assignment_view(tx, p["profile_id"], aid)[0]["prediction_id"]
        c.tags.assignment(tx, p["profile_id"], other, "READY", prediction_id=prediction)
    assert api.get(f"/api/assets/{other}/tags?profile_id={p['profile_id']}").status_code == 409


@pytest.mark.parametrize("corruption", ["short", "not_object"])
def test_corrupt_cached_output_is_rejected_before_ready(tagged, corruption):
    c, api, p, aid, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    with c.store.write() as tx:
        row = c.taggers.repo.rows(tx, "tag_prediction_artifacts")[0]
        out = c.taggers.output(row)
        bad = {**out, "scores": [0.2]} if corruption == "short" else []
        (c.settings.data_dir / row["output_ref"]).write_text(canonical(bad), encoding="utf-8")
        c.taggers.repo.update(
            tx,
            "tag_prediction_artifacts",
            {"prediction_id": row["prediction_id"]},
            {"checksum": checksum(bad)},
        )
    revised = post(
        api,
        "/api/tags/prediction-profiles",
        {
            "tagger_fingerprint": p["fingerprint"],
            "vocabulary_pack_version": "synthetic-v1",
            "policy": {
                "thresholds": {"general": 0.1},
                "enabled_categories": ["general"],
                "mutual_exclusions": [],
                "margin": 0,
            },
        },
        status=201,
    )
    run, _ = queue((c, api, revised, aid, *tagged[4:]))
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "FAILED"
    assert api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").status_code == 409


def test_registration_parses_the_same_bytes_that_were_hashed(tagged, monkeypatch):
    import json

    import pvi_core.vision.tagging as module
    from pvi_core.kernel.types import PVIError

    c, _, _, _, _, path = tagged
    data = json.loads(path.read_text())
    data["revision"] = "race"
    path.write_text(json.dumps(data))
    original = module.file_hash

    def change_after_hash(file):
        result = original(file)
        if file.name == "labels.json":
            labels = json.loads(file.read_text())
            labels.reverse()
            file.write_text(json.dumps(labels))
        return result

    monkeypatch.setattr(module, "file_hash", change_after_hash)
    with pytest.raises(PVIError):
        c.taggers.register(path)
    with c.store.read() as tx:
        assert len(c.taggers.repo.rows(tx, "tagger_manifests")) == 1


def test_manifest_fingerprint_binds_label_order(tagged):
    c, api, p, aid, *_ = tagged
    queue(tagged)
    run_worker(c, once=True)
    with c.store.write() as tx:
        row = c.taggers.repo.rows(tx, "tagger_manifests")[0]
        from pvi_core.kernel.tag_types import checked

        manifest = checked(row["manifest_json"], row["checksum"])
        manifest["label_data"].reverse()
        c.taggers.repo.update(
            tx,
            "tagger_manifests",
            {"fingerprint": row["fingerprint"]},
            {"manifest_json": canonical(manifest), "checksum": checksum(manifest)},
        )
    assert api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").status_code == 409
    models = api.get("/api/tags/predictors")
    assert models.status_code == 200 and models.json()["items"][0]["available"] is False
    assert models.json()["items"][0]["reason_code"] == "MODEL_MANIFEST_CHANGED"
    assert api.get("/api/tags/prediction-runs").status_code == 200


def test_legacy_observation_must_match_preserved_payload(tagged):
    c, api, _, aid, source, _ = tagged
    (source / "one.xmp").write_text(
        '<x xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><dc:subject><rdf:Bag><rdf:li>original</rdf:li></rdf:Bag></dc:subject></x>',
        encoding="utf-8",
    )
    queue(tagged, False)
    run_worker(c, once=True)
    with c.store.write() as tx:
        row = c.tags.repo.rows(tx, "tag_raw_observations")[0]
        c.tags.repo.update(
            tx,
            "tag_raw_observations",
            {"observation_id": row["observation_id"]},
            {"raw_tag": "not-in-evidence"},
        )
    assert api.get(f"/api/assets/{aid}/tags").status_code == 409


def test_recovered_success_checkpoint_revalidates_its_artifact(tagged):
    import time

    from sqlalchemy import text

    c, api, p, aid, *_ = tagged
    run, _ = queue(tagged)
    run_worker(c, once=True)
    # Simulate the durable SUCCEEDED item before a crash which prevented terminal job commit.
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE jobs SET state='RUNNING',lease_until=:expired WHERE job_id=:jid"),
            {"expired": time.time() - 1, "jid": run["job_id"]},
        )
        row = c.taggers.repo.rows(tx, "tag_prediction_artifacts")[0]
        (c.settings.data_dir / row["output_ref"]).write_text("broken", encoding="utf-8")
    run_worker(c, once=True)
    assert api.get("/api/tags/prediction-runs/" + run["run_id"]).json()["state"] == "FAILED"
    assert api.get(f"/api/assets/{aid}/tags?profile_id={p['profile_id']}").json()["coverage"] == "FAILED"
