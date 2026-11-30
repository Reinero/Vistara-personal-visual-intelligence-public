# ruff: noqa: F811
"""P5 persistent provenance/reader compatibility; synthetic outputs, no model execution."""

import copy
import hashlib
import json
import subprocess

import pytest
from test_auto_tags import tagged  # noqa: F401
from test_browse_navigation import nav
from test_layered_renditions import prepare

from pvi_core.bootstrap.container import build
from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.kernel.model_inputs import validate_evidence
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.maintenance import backup, restore
from pvi_core.workflows.confirmed_initialization import ConfirmedInitialization


def identity(case):
    c, _, profile, aid, *_ = case
    fp = profile["fingerprint"]
    with c.store.read() as tx:
        asset = c.assets.detail(tx, aid)
        manifest = c.taggers.manifest(tx, fp)
    return c, asset, fp, manifest


def evidence(asset, fp, manifest):
    p = manifest["preprocess"]
    shape = [1, 3, p["size"], p["size"]] if p["layout"] == "NCHW" else [1, p["size"], p["size"], 3]
    key = {
        "asset_sha256": asset["sha256"],
        "model_fingerprint": fp,
        "preprocess_fingerprint": "c" * 64,
        "dtype": "<f4",
        "layout": p["layout"],
        "shape": shape,
    }
    # These digests are declared synthetic provenance for persistence tests;
    # preprocessing equality is verified separately with real CPU arrays.
    return key | {"format_version": 1, "cache_key": checksum(key), "input_sha256": "d" * 64}


def save_output(case, with_evidence=True):
    c, asset, fp, manifest = identity(case)
    proof = evidence(asset, fp, manifest) if with_evidence else None
    row = c.taggers.prepare_output(asset, fp, manifest, [0.2, 0.9], proof)
    with c.store.write() as tx:
        row = c.taggers.save(tx, row)
    return row, proof


def test_output_v2_preserves_prediction_identity_and_optional_old_output(tagged):
    c, asset, fp, m = identity(tagged)
    row, proof = save_output(tagged)
    with c.store.read() as tx:
        output = c.taggers.validated_output(tx, row, asset, fp)
    assert output["format_version"] == 2 and output["input_provenance"] == proof
    assert output["asset_sha256"] == asset["sha256"] and output["fingerprint"] == fp
    assert row["asset_id"] == asset["asset_id"] and output["scores"] == [0.2, 0.9]
    assert c.store.schema_version() == SCHEMA_HEAD
    # Pure old outputs remain readable; no synthetic provenance is fabricated.
    old = c.taggers.prepare_output(asset, fp, m, [0.2, 0.9])
    with c.store.read() as tx:
        legacy = c.taggers.validated_output(tx, old, asset, fp)
    assert legacy["format_version"] == 1 and "input_provenance" not in legacy


def test_existing_complete_output_is_never_replaced_or_relabelled(tagged):
    c, asset, fp, manifest = identity(tagged)
    old, _ = save_output(tagged, False)
    before = (c.settings.data_dir / old["output_ref"]).read_bytes()
    candidate = c.taggers.prepare_output(asset, fp, manifest, [0.2, 0.9], evidence(asset, fp, manifest))
    with c.store.write() as tx:
        assert c.taggers.save(tx, candidate) == old
    assert (c.settings.data_dir / old["output_ref"]).read_bytes() == before
    with c.store.read() as tx:
        assert c.taggers.validated_output(tx, old, asset, fp)["format_version"] == 1


@pytest.mark.parametrize(
    "bad", ["asset", "model", "shape", "dtype", "layout", "cache_key", "sha", "extra", "bool"]
)
def test_evidence_rejects_cross_input_and_unsafe_shape_before_writing(tagged, bad):
    c, asset, fp, m = identity(tagged)
    value = evidence(asset, fp, m)
    if bad == "asset":
        value["asset_sha256"] = "0" * 64
    elif bad == "model":
        value["model_fingerprint"] = "0" * 64
    elif bad == "shape":
        value["shape"] = [1, 448, 448, 4]
    elif bad == "dtype":
        value["dtype"] = "<f2"
    elif bad == "layout":
        value["layout"] = "NCHW"
    elif bad == "cache_key":
        value["cache_key"] = "0" * 64
    elif bad == "sha":
        value["input_sha256"] = "D" * 64
    elif bad == "extra":
        value["cache_hit"] = True
    else:
        value["format_version"] = True
    with pytest.raises(PVIError) as error:
        c.taggers.prepare_output(asset, fp, m, [0.2, 0.9], value)
    assert error.value.code == "MODEL_INPUT_EVIDENCE_INVALID"
    assert not (c.settings.data_dir / "tag-predictions").exists()


def test_cpu_boundary_shape_is_model_specific_without_runtime_imports(tagged):
    _, asset, fp, m = identity(tagged)
    pixai = copy.deepcopy(m)
    pixai["preprocess"].update(size=1008, layout="NCHW")
    proof = evidence(asset, fp, pixai)
    assert validate_evidence(proof, asset["sha256"], fp, pixai)["shape"] == [1, 3, 1008, 1008]
    with pytest.raises(PVIError):
        validate_evidence(proof, asset["sha256"], fp, m)


def test_manifest4_restores_evidence_without_disposable_inputs_and_prior_reader_rejects(tagged, tmp_path):
    c, asset, fp, _ = identity(tagged)
    row, proof = save_output(tagged)
    cache = c.settings.data_dir / "model-input-cache"
    cache.mkdir()
    (cache / "disposable.bin").write_bytes(b"not part of durable prediction identity")
    destination = tmp_path / "backup-v4"
    backup(c.store, c.settings.data_dir, destination)
    manifest = json.loads((destination / "manifest.json").read_text())
    assert manifest["format_version"] == 4
    assert manifest["schema"]["required_formats"]["prediction_output"] == [
        "tag-prediction-v1",
        "tag-prediction-v2",
    ]
    assert not any("model-input-cache" in path for path in manifest["files"])
    restored = tmp_path / "restored"
    restore(destination, restored)
    fresh = build(c.settings.model_copy(update={"data_dir": restored}))
    try:
        with fresh.store.read() as tx:
            actual = fresh.taggers.cached(tx, asset["sha256"], fp)
            assert actual == row
            assert fresh.taggers.validated_output(tx, actual, asset, fp)["input_provenance"] == proof
    finally:
        fresh.store.engine.dispose()
    prior = subprocess.run(
        ["git", "show", "03f1f14:pvi_core/platform/adapters/maintenance.py"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    namespace = {"__name__": "prior_p5_maintenance"}
    exec(compile(prior, "prior_p5_maintenance", "exec"), namespace)
    with pytest.raises(PVIError) as error:
        namespace["restore"](destination, tmp_path / "old-reader")
    assert error.value.code == "BACKUP_INCOMPATIBLE" and not (tmp_path / "old-reader").exists()


@pytest.mark.parametrize("version", [1, 2, 3])
def test_v2_output_cannot_be_disguised_as_older_backup(tagged, tmp_path, version):
    c = tagged[0]
    save_output(tagged)
    destination = tmp_path / "backup"
    backup(c.store, c.settings.data_dir, destination)
    manifest_path = destination / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["format_version"] = version
    if version == 1:
        manifest["schema"] = SCHEMA_HEAD
    else:
        del manifest["schema"]["required_formats"]["prediction_output"]
        if version == 2:
            del manifest["schema"]["required_formats"]["asset_rendition_job"]
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(PVIError) as error:
        restore(destination, tmp_path / "rejected")
    assert error.value.code == "BACKUP_INCOMPATIBLE" and not (tmp_path / "rejected").exists()


def test_model_evidence_coexists_with_confirmed_and_rendition_jobs(tagged, tmp_path):
    c, api, _, aid, *_ = tagged
    save_output(tagged)
    prepare(api, nav(api, aid)["current"])
    init = ConfirmedInitialization(c.source_sets)
    with c.store.write() as tx:
        ready = init.readiness(tx)
        init.prepare(
            tx,
            dict(
                initialization_schema_version=1,
                mode="CONFIRMED_ONLY",
                expected_context=ready["context"],
                context_checksum=ready["context_checksum"],
            ),
        )
    destination = tmp_path / "mixed"
    backup(c.store, c.settings.data_dir, destination)
    manifest = json.loads((destination / "manifest.json").read_text())
    assert manifest["format_version"] == 12
    assert {"prediction_output", "source_publication_build", "asset_rendition_job", "source_build_progress"} <= set(
        manifest["schema"]["required_formats"]
    )
    restore(destination, tmp_path / "mixed-restored")


@pytest.mark.parametrize("damage", ["version_cloak", "shape", "owner"])
def test_checksum_valid_corrupt_provenance_rejected_by_restore_and_reader(tagged, tmp_path, damage):
    c, asset, fp, _ = identity(tagged)
    row, _ = save_output(tagged)
    output_path = c.settings.data_dir / row["output_ref"]
    output = json.loads(output_path.read_text())
    if damage == "version_cloak":
        output["format_version"] = 1
    elif damage == "shape":
        output["input_provenance"]["shape"] = [1, 3, 1008, 1008]
    else:
        output["input_provenance"]["model_fingerprint"] = "a" * 64
    output_path.write_text(canonical(output))
    row["checksum"] = checksum(output)
    with c.store.write() as tx:
        c.taggers.repo.update(
            tx,
            "tag_prediction_artifacts",
            {"prediction_id": row["prediction_id"]},
            {"checksum": row["checksum"]},
        )
    with c.store.read() as tx, pytest.raises(PVIError):
        c.taggers.validated_output(tx, row, asset, fp)
    with pytest.raises(PVIError) as error:
        backup(c.store, c.settings.data_dir, tmp_path / "bad-backup")
    assert error.value.code == "BACKUP_CORRUPT"
    assert not (tmp_path / "bad-backup" / "manifest.json").exists()


def test_bad_provenance_is_rejected_before_restore_target_creation(tagged, tmp_path):
    c = tagged[0]
    row, _ = save_output(tagged)
    destination = tmp_path / "backup"
    backup(c.store, c.settings.data_dir, destination)
    path = destination / row["output_ref"]
    output = json.loads(path.read_text())
    output["input_provenance"]["shape"] = [1, 448, 448, True]
    path.write_text(canonical(output))
    import sqlite3

    with sqlite3.connect(destination / "pvi.sqlite3") as db:
        db.execute(
            "UPDATE tag_prediction_artifacts SET checksum=? WHERE prediction_id=?",
            (checksum(output), row["prediction_id"]),
        )
    manifest_path = destination / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    for ref in (row["output_ref"], "pvi.sqlite3"):
        manifest["files"][ref] = hashlib.sha256((destination / ref).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(PVIError) as error:
        restore(destination, tmp_path / "bad-target")
    assert error.value.code == "BACKUP_CORRUPT" and not (tmp_path / "bad-target").exists()


@pytest.mark.parametrize("stage", ["backup", "restore"])
def test_consistently_forged_original_hash_cannot_escape_asset_id_binding(tagged, tmp_path, stage):
    import sqlite3

    c, asset, _, _ = identity(tagged)
    row, _ = save_output(tagged)
    package = tmp_path / "forged-source"
    if stage == "restore":
        backup(c.store, c.settings.data_dir, package)
    root = package if stage == "restore" else c.settings.data_dir
    database = package / "pvi.sqlite3" if stage == "restore" else c.store.path
    output_path = root / row["output_ref"]
    output = json.loads(output_path.read_text())
    forged_sha = hashlib.sha256(b"a different generated original identity").hexdigest()
    assert forged_sha != asset["sha256"]
    output["asset_sha256"] = forged_sha
    proof = output["input_provenance"]
    proof["asset_sha256"] = forged_sha
    proof["cache_key"] = checksum(
        {
            k: proof[k]
            for k in (
                "asset_sha256",
                "model_fingerprint",
                "preprocess_fingerprint",
                "dtype",
                "layout",
                "shape",
            )
        }
    )
    output_path.write_text(canonical(output))
    # All local output/proof/row checksums agree, while asset_id still names the
    # original registered asset. Restore must verify that final authority too.
    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE tag_prediction_artifacts SET asset_sha256=?,checksum=? WHERE prediction_id=?",
            (forged_sha, checksum(output), row["prediction_id"]),
        )
    if stage == "restore":
        manifest_path = package / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        for ref in (row["output_ref"], "pvi.sqlite3"):
            manifest["files"][ref] = hashlib.sha256((package / ref).read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(PVIError) as error:
        if stage == "backup":
            backup(c.store, c.settings.data_dir, package)
        else:
            restore(package, tmp_path / "rejected-foreign-original")
    assert error.value.code == "BACKUP_CORRUPT"
    if stage == "backup":
        assert not (package / "manifest.json").exists()
    else:
        assert not (tmp_path / "rejected-foreign-original").exists()
