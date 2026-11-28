# ruff: noqa: F811
"""Readiness never equates inventory, hashes, inference and publication."""

import hashlib
import io
import json
import sqlite3
import threading
from pathlib import Path

import pytest
from test_agent_transports import connected, gateway  # noqa: F401
from test_auto_tags import tagged  # noqa: F401
from test_source_sets_d2 import activate, dual, predict  # noqa: F401
from typer.testing import CliRunner

from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import load_settings
from pvi_core.workflows.backend_readiness import BackendReadiness
from services.agent import cli
from services.agent.client import AgentClient
from services.agent.diagnostics import inspect_configuration, load_agent_settings
from services.desktop.runtime_controller import write_profile


@pytest.fixture(autouse=True)
def isolated_agent_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("PVI_CONFIG", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))


def test_metadata_without_models_is_read_only_and_basic_catalogue_remains_ready(
    container, client, monkeypatch
):
    monkeypatch.setattr(container.tagging, "factory", lambda *a: pytest.fail("No inference"))
    before = container.store.path.read_bytes()
    report = client.get("/api/backend/readiness").json()
    assert report["catalogue"]["ready"]
    assert report["inventory"]["models"] is None  # disabled is not empty inventory
    assert report["tagging"]["reason_code"] == "CAPABILITY_DISABLED"
    assert report["tagging"]["verification"] == "NOT_RUN"
    assert client.post("/api/backend/readiness/check", json={}).json()["tagging"]["ready"] is False
    assert client.get("/api/backend/readiness", headers={"Authorization": ""}).status_code == 401
    assert container.store.path.read_bytes() == before


def active(dual, monkeypatch):
    c, api, *_ = dual
    predict(dual)
    activate(dual)
    monkeypatch.setattr(c.store, "worker_online", lambda: True)
    monkeypatch.setattr(c.tagging, "factory", lambda *a: pytest.fail("Readiness must not load models"))
    return c, api


def test_active_models_need_explicit_check_and_do_not_run_inference(dual, monkeypatch):
    c, api = active(dual, monkeypatch)
    with monkeypatch.context() as scoped:
        scoped.setattr(c.taggers, "verify", lambda *a: pytest.fail("GET cannot hash weights"))
        meta = api.get("/api/backend/readiness").json()
    assert meta["tagging"]["request_available"] and not meta["tagging"]["ready"]
    assert meta["tagging"]["reason_code"] == "MODEL_CHECK_REQUIRED"
    checked = api.post("/api/backend/readiness/check", json={}).json()
    assert checked["tagging"]["ready"]
    assert checked["tagging"]["verification"] == "PASS"
    assert checked["tagging"]["models_verified"] and not checked["tagging"]["inference_tested"]


def test_explicit_readiness_reports_device_decision_and_blocks_unregistered_recipe(dual, monkeypatch):
    from pvi_core.vision import device_policy

    c, api = active(dual, monkeypatch)
    monkeypatch.setattr(c.tagging, "device_check", lambda m: device_policy.check_device(c.settings.model_device_policy, m))
    c.settings.model_device_policy = "CPU_ONLY"
    checked = api.post("/api/backend/readiness/check", json={}).json()["tagging"]
    assert checked["ready"] and len(checked["device_plans"]) == 2
    assert all(p["gpu_candidate"] is None and p["registered_device"] == "cpu" for p in checked["device_plans"])

    c.settings.model_device_policy = "GPU_ONLY"
    monkeypatch.setattr(device_policy, "gpu_available", lambda _: True)
    checked = api.post("/api/backend/readiness/check", json={}).json()["tagging"]
    assert not checked["ready"] and checked["reason_code"] == "MODEL_EXECUTION_RECIPE_REQUIRED"
    assert checked["device_rejection"]["selected_device"] == "gpu"


def test_missing_or_changed_active_weights_never_report_ready(dual, monkeypatch):
    c, api = active(dual, monkeypatch)
    with c.store.read() as tx:
        context = c.ingest_tagging.context(tx, True)
        manifest = c.taggers.manifest(tx, context["members"][0]["fingerprint"])
    Path(manifest["weights"]["path"]).write_bytes(b"changed synthetic weights")
    report = api.post("/api/backend/readiness/check", json={}).json()
    assert not report["tagging"]["ready"]
    assert report["tagging"]["verification"] == "FAIL"
    assert report["tagging"]["reason_code"] == "MODEL_MANIFEST_CHANGED"
    assert report["tagging"]["failed_model_fingerprint"] == context["members"][0]["fingerprint"]
    assert not report["tagging"]["models_verified"]


def test_corrupt_inventory_is_not_reported_as_no_models(dual, monkeypatch):
    c, api = active(dual, monkeypatch)

    def invalid(tx):
        raise PVIError("PROFILE_CORRUPT", "synthetic damaged profile", 409)

    monkeypatch.setattr(c.tags, "profiles", invalid)
    report = api.get("/api/backend/readiness").json()
    assert report["catalogue"]["ready"]
    assert report["inventory"]["profiles"] is None
    assert report["inventory"]["reason_code"] == "PROFILE_CORRUPT"


def test_status_and_readiness_do_not_hold_a_connection_while_borrowing_another(container, client):
    from sqlalchemy import create_engine

    original = container.store.engine
    limited = create_engine(
        f"sqlite:///{container.store.path.as_posix()}",
        connect_args={"check_same_thread": False},
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.2,
    )
    container.store.engine = limited
    try:
        for path in ("/api/runtime/status", "/api/backend/readiness"):
            response = client.get(path)
            assert response.status_code == 200, response.text
    finally:
        container.store.engine = original
        limited.dispose()


def test_context_change_during_verification_requires_fresh_check(dual, monkeypatch):
    c, api = active(dual, monkeypatch)
    original = c.ingest_tagging.preflight

    def changed(expected):
        original(expected)
        with c.store.write() as tx:
            c.store.bump(tx, "capability")

    monkeypatch.setattr(c.ingest_tagging, "preflight", changed)
    report = api.post("/api/backend/readiness/check", json={}).json()
    assert report["tagging"]["verification"] == "STALE"
    assert report["tagging"]["reason_code"] == "READINESS_CONTEXT_CHANGED"
    assert not report["tagging"]["ready"]


def test_worker_loss_does_not_discard_a_successful_artifact_check(dual, monkeypatch):
    c, api = active(dual, monkeypatch)
    original = c.ingest_tagging.preflight

    def offline(expected):
        original(expected)
        monkeypatch.setattr(c.store, "worker_online", lambda: False)

    monkeypatch.setattr(c.ingest_tagging, "preflight", offline)
    report = api.post("/api/backend/readiness/check", json={}).json()
    assert report["tagging"]["verification"] == "PASS"
    assert report["tagging"]["models_verified"] and not report["tagging"]["ready"]
    assert report["tagging"]["reason_code"] == "WORKER_OFFLINE"


def test_model_ready_does_not_hide_explicit_batch_auto_conflict(dual, monkeypatch):
    c, api = active(dual, monkeypatch)
    monkeypatch.setattr(c.tag_governance, "settings", lambda tx: {"auto_process_new": True})
    report = api.post("/api/backend/readiness/check", json={}).json()
    assert report["tagging"]["ready"]
    assert not report["batch_tagging"]["ready"]
    assert report["batch_tagging"]["reason_code"] == "AUTO_PROCESS_CONFLICT"


def test_parallel_checks_are_bounded(dual, monkeypatch):
    c, _ = active(dual, monkeypatch)
    entered, release = threading.Event(), threading.Event()
    original = c.ingest_tagging.preflight

    def held(expected):
        entered.set()
        assert release.wait(5)
        original(expected)

    monkeypatch.setattr(c.ingest_tagging, "preflight", held)
    results = []
    thread = threading.Thread(target=lambda: results.append(BackendReadiness(c).report(True)))
    thread.start()
    try:
        assert entered.wait(3)
        second = BackendReadiness(c).report(True)
        assert second["tagging"]["verification"] == "BUSY"
        assert not second["tagging"]["ready"]
    finally:
        release.set()
        thread.join(5)
    assert results[0]["tagging"]["verification"] == "PASS"


def test_import_conflict_and_projection_failure_are_independent(container, client, monkeypatch):
    monkeypatch.setattr(container.store, "worker_online", lambda: True)
    monkeypatch.setattr(container.tag_governance, "settings", lambda tx: {"auto_process_new": True})
    report = client.get("/api/backend/readiness").json()
    assert report["catalogue"]["ready"]
    assert report["import"]["reason_code"] == "AUTO_PROCESS_CONFLICT"
    assert report["batch_tagging"]["next_actions"] == report["tagging"]["next_actions"]
    assert not report["tag_search"]["ready"]


def test_offline_diagnosis_never_creates_or_migrates_data(tmp_path):
    from pvi_core.platform.config import Settings

    settings = Settings(data_dir=tmp_path / "new")
    report = AgentClient(settings).diagnose()
    assert report["state"] == "NOT_INITIALIZED" and not settings.data_dir.exists()
    settings.data_dir.mkdir()
    (settings.data_dir / "photo.png").write_bytes(b"keep")
    assert AgentClient(settings).diagnose()["state"] == "NOT_INITIALIZED_NONEMPTY"
    assert (settings.data_dir / "photo.png").read_bytes() == b"keep"


def test_legacy_config_is_identified_without_migration(tmp_path):
    from test_entry_independent_review import old_library

    settings, _, _ = old_library(tmp_path)
    before = hashlib.sha256((settings.data_dir / "db/pvi.sqlite3").read_bytes()).hexdigest()
    assert inspect_configuration(settings)["state"] == "MIGRATION_REQUIRED"
    assert hashlib.sha256((settings.data_dir / "db/pvi.sqlite3").read_bytes()).hexdigest() == before


def test_cli_init_preserves_current_library_and_refuses_implicit_upgrade(tmp_path):
    from test_entry_independent_review import old_library

    from services.cli.main import app

    settings, profile, _ = old_library(tmp_path)
    database = settings.data_dir / "db/pvi.sqlite3"
    original = database.read_bytes()
    result = CliRunner().invoke(app, ["init", "--config", str(profile)])
    assert result.exit_code != 0
    assert database.read_bytes() == original


def test_cli_init_accepts_config_only_storage_and_repeat_is_read_only(tmp_path, monkeypatch):
    from pvi_core.platform.config import Settings
    from services.cli.main import app

    settings = Settings(data_dir=tmp_path / "data")
    profile = write_profile(settings, settings.data_dir / "config/local.toml")
    monkeypatch.setenv("PVI_CONFIG", str(profile))
    assert inspect_configuration(settings)["state"] == "NOT_INITIALIZED"
    result = CliRunner().invoke(app, ["init"])
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["already_initialized"] is False
    database = settings.data_dir / "db/pvi.sqlite3"
    before = database.read_bytes()
    repeated = CliRunner().invoke(app, ["init"])
    assert repeated.exit_code == 0
    assert json.loads(repeated.stdout)["already_initialized"] is True
    assert database.read_bytes() == before


def test_cli_init_does_not_add_runtime_files_to_an_image_directory(tmp_path):
    from pvi_core.platform.config import Settings
    from services.cli.main import app

    settings = Settings(data_dir=tmp_path / "photos")
    settings.data_dir.mkdir()
    original = settings.data_dir / "photo.png"
    original.write_bytes(b"original")
    profile = write_profile(settings, tmp_path / "profile.toml")
    result = CliRunner().invoke(app, ["init", "--config", str(profile)])
    assert result.exit_code != 0
    assert list(settings.data_dir.iterdir()) == [original]
    assert original.read_bytes() == b"original"


@pytest.mark.parametrize("version,state", [("future", "VERSION_UNSUPPORTED"), ("bad", "DATABASE_INVALID")])
def test_bad_or_future_database_is_not_misreported_as_empty(tmp_path, version, state):
    from pvi_core.platform.config import Settings

    settings = Settings(data_dir=tmp_path / "data")
    (settings.data_dir / "db").mkdir(parents=True)
    with sqlite3.connect(settings.data_dir / "db/pvi.sqlite3") as db:
        if version == "future":
            db.execute("CREATE TABLE alembic_version(version_num TEXT)")
            db.execute("INSERT INTO alembic_version VALUES('9999_future')")
    assert inspect_configuration(settings)["state"] == state


def test_config_priority_and_friendly_errors_without_input_echo(container, tmp_path, monkeypatch):
    first = write_profile(container.settings, tmp_path / "first.toml")
    second_settings = container.settings.model_copy(deep=True)
    second_settings.api.port += 1
    second = write_profile(second_settings, tmp_path / "second.toml")
    monkeypatch.setenv("PVI_CONFIG", str(first))
    assert load_agent_settings().api.port == container.settings.api.port
    assert load_settings().api.port == load_agent_settings().api.port
    assert load_agent_settings(second).api.port == second_settings.api.port
    assert load_settings(second).api.port == load_agent_settings(second).api.port
    monkeypatch.setenv("PVI_CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("PVI_CONFIG", "$PVI_CONFIG_ROOT/first.toml")
    assert load_settings().api.port == load_agent_settings().api.port
    assert cli.client().settings.api.port == container.settings.api.port
    invalid = tmp_path / "invalid.toml"
    invalid.write_text('data_dir = "invalid"\nunknown_secret = "DO_NOT_ECHO"\n')
    response = CliRunner().invoke(cli.app, ["doctor", "--config", str(invalid)])
    assert response.exit_code == 1
    assert json.loads(response.stdout)["error"]["code"] == "AGENT_CONFIG_INVALID"
    assert "DO_NOT_ECHO" not in response.stdout


def test_doctor_matches_running_configuration_and_requirements(container, client, monkeypatch):
    gateway = connected(container, client, monkeypatch)
    monkeypatch.setattr(cli, "client", lambda config: gateway)
    assert gateway.diagnose()["state"] == "READY"
    assert CliRunner().invoke(cli.app, ["doctor"]).exit_code == 0
    assert CliRunner().invoke(cli.app, ["doctor", "--require", "tagging"]).exit_code == 1
    gateway.settings.modules.collections = True
    assert gateway.diagnose()["state"] == "CONFIG_DIFFERS"


def test_unreadable_directory_is_a_diagnostic_not_a_traceback(container, monkeypatch):
    def denied(path):
        raise PermissionError("synthetic inaccessible directory")

    monkeypatch.setattr("services.agent.diagnostics.has_link", denied)
    assert AgentClient(container.settings).diagnose()["state"] == "DATA_PATH_UNREADABLE"


def test_old_or_malformed_backend_readiness_is_explicit(container, client, monkeypatch):
    gateway = connected(container, client, monkeypatch)
    monkeypatch.setattr(gateway, "call", lambda *a, **kw: {"readiness_version": 0})
    assert gateway.diagnose()["state"] == "BACKEND_PROTOCOL_INVALID"

    def old(*a, **kw):
        raise PVIError("API_ERROR", "not found", 404)

    monkeypatch.setattr(gateway, "call", old)
    assert gateway.diagnose()["state"] == "BACKEND_API_UNSUPPORTED"


def test_agent_configures_profile_predicts_and_publishes_before_tag_search(tagged, monkeypatch):
    from test_source_sets_d2 import drain

    from services.worker.main import run_worker

    c, api, _, asset, *_ = tagged
    gateway = connected(c, api, monkeypatch)
    model = gateway.call("predictors")["items"][0]
    gateway.call(
        "create_vocabulary",
        body={
            "version": "agent-setup",
            "namespace": "agent-setup",
            "label_manifest_hash": model["label_manifest_hash"],
            "mappings": {},
        },
        operation_key="agent-vocabulary",
    )
    profile = gateway.call(
        "create_profile",
        body={
            "tagger_fingerprint": model["fingerprint"],
            "vocabulary_pack_version": "agent-setup",
            "policy": {
                "thresholds": {"general": 0.5},
                "enabled_categories": ["general"],
                "mutual_exclusions": [],
                "margin": 0,
            },
        },
        operation_key="agent-profile",
    )
    selection = gateway.call(
        "preview_prediction",
        body={
            "profile_id": profile["profile_id"],
            "asset_ids": [asset],
            "include_hidden": False,
        },
    )
    prediction = gateway.call(
        "predict",
        body={
            "profile_id": profile["profile_id"],
            "selection_id": selection["selection_id"],
            "expected_catalog_revision": selection["catalog_revision"],
        },
        operation_key="agent-predict",
    )
    run_worker(c, once=True)
    assert gateway.call("prediction", path={"run_id": prediction["run_id"]})["state"] == "SUCCEEDED"
    sources = gateway.call(
        "create_source_set",
        body={
            "format_version": 1,
            "aggregation_version": 1,
            "conflict_groups": [],
            "members": [{"source_id": profile["model_source_id"], "profile_id": profile["profile_id"]}],
        },
        operation_key="agent-source-set",
    )
    path = {"source_set_id": sources["source_set_id"]}
    preview = gateway.call("preview_source_set", path=path, body={"asset_ids": [asset]})
    published = gateway.call(
        "activate_source_set",
        path=path,
        body={
            "selection_id": preview["selection_id"],
            "expected_activation_revision": preview["activation_revision"],
            "expected_projection_id": preview["expected_projection_id"],
            "confirm_partial": False,
        },
        operation_key="agent-publish",
    )
    drain(c)
    assert gateway.call("job", path={"job_id": published["job_id"]})["state"] == "SUCCEEDED"
    found = gateway.call(
        "search",
        body={
            "filters": {},
            "filter_query": "raw_tag:test_shape",
            "query_schema_version": 3,
            "label_scope": "EFFECTIVE",
            "prediction_scope": {"selection": "ALL_ACTIVE", "source_ids": [], "support": "ANY"},
        },
    )
    assert found["total_count"] == 1


@pytest.mark.parametrize(
    "operation,expected", [("register_library", "RESULT_UNKNOWN"), ("libraries", "AGENT_RESPONSE_TOO_LARGE")]
)
def test_oversized_success_is_unknown_for_writes(gateway, operation, expected):
    class Large:
        def open(self, *a, **k):
            return io.BytesIO(b" " * (8 * 1024**2 + 1))

    gateway.opener = Large()
    with pytest.raises(PVIError) as caught:
        gateway.call(operation, operation_key="preserved")
    assert caught.value.code == expected
    if operation == "register_library":
        assert caught.value.details["operation_key"] == "preserved"
