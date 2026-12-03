"""Exercise the Windows desktop bridge across processes with isolated libraries."""
import hashlib
import json
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import psutil
import pytest
from PIL import Image, ImageDraw

from pvi_core.platform.adapters.database import SCHEMA_HEAD
from pvi_core.platform.config import Settings
from services.desktop.runtime_controller import RuntimeController, write_profile
from test_entry_independent_review import old_library

ROOT = Path(__file__).resolve().parents[1]


def bridge(config, action="prepare", response=""):
    result = subprocess.run(
        [sys.executable, "-m", "services.desktop.bridge", action, "--config", str(config)],
        cwd=ROOT, text=True, input=response, capture_output=True, timeout=60, check=True,
    )
    return [json.loads(line) for line in result.stdout.splitlines()]


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(origin, path, token, *, payload=None, site=None):
    headers = {"Authorization": "Bearer " + token}
    if site:
        headers["Origin"] = site
    if payload is not None:
        headers["Content-Type"] = "application/json"
    args = {"data": json.dumps(payload).encode()} if payload is not None else {}
    if path == "/api/collections/local" or path.endswith("/retry"):
        headers["Idempotency-Key"] = "g2-busy-fixture-" + path.rsplit("/", 1)[-1]
    req = Request(origin + path, method="POST", headers=headers, **args)
    try:
        with build_opener(ProxyHandler({})).open(req, timeout=10) as res:
            return res.status, res.headers
    except HTTPError as exc:
        return exc.code, exc.headers


def credentials(descriptor):
    parsed = urlsplit(descriptor["url"])
    assert parsed.path == "/session"
    return f"{parsed.scheme}://{parsed.netloc}", parsed.fragment.removeprefix("ticket=")


def wait_for(check, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.05)
    pytest.fail("Timed out waiting for isolated runtime condition")


def test_real_concurrent_bridge_epoch_replay_expiration_and_busy_stop(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    settings = Settings(data_dir=tmp_path / "catalog", api={"port": port()},
                        modules={"taxonomy": True, "collections": True})
    config = write_profile(settings, tmp_path / "project.toml")
    ctl = RuntimeController()
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            desktop, browser, expires = list(pool.map(lambda _: bridge(config)[-1], range(3)))
        assert {row["state"] for row in (desktop, browser, expires)} == {"READY"}
        assert len({row["epoch"] for row in (desktop, browser, expires)}) == 1
        assert len({row["url"] for row in (desktop, browser, expires)}) == 3
        epoch = desktop["epoch"]
        runtime = settings.data_dir / "runtime/session.json"
        identity = json.loads(runtime.read_text())
        bearer = identity["token"]
        origin, ticket = credentials(desktop)
        assert bearer not in desktop["url"]
        assert request(origin, "/api/runtime/ui-ticket", ticket, payload={"epoch": epoch})[0] == 401
        assert request(origin, "/api/runtime/ui-ticket", bearer, payload={"epoch": "other"})[0] == 409
        assert request(origin, "/ui-session", bearer, site=origin)[0] == 403
        assert request(origin, "/ui-session", ticket, site="http://127.0.0.1:1")[0] == 403

        # Simultaneous redemption has exactly one winner.
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: request(origin, "/ui-session", ticket, site=origin), range(2)))
        assert sorted(row[0] for row in outcomes) == [204, 403]
        _, headers = next(row for row in outcomes if row[0] == 204)
        code, alternate = request(origin, "/ui-session", credentials(browser)[1], site=origin)
        assert code == 204 and alternate["Set-Cookie"] != headers["Set-Cookie"]
        assert "HttpOnly" in headers["Set-Cookie"] and "SameSite=strict" in headers["Set-Cookie"]
        assert json.loads(runtime.read_text())["pid"] == identity["pid"]
        wait_for(lambda: bridge(config, "status")[-1].get("worker_online"))
        workers = [child for child in psutil.Process(identity["pid"]).children()
                   if "services.worker.entry" in child.cmdline()]
        assert len(workers) == 1

        # Let an actual 30-second ticket expire against the real Core clock.
        time.sleep(expires["expires_in"] + .2)
        assert request(origin, "/ui-session", credentials(expires)[1], site=origin)[0] == 403
        previous = bridge(config)[-1]
        assert ctl.stop(settings)["state"] == "STOPPED"
        started = bridge(config)[-1]
        assert started["epoch"] != epoch
        assert request(origin, "/ui-session", credentials(previous)[1], site=origin)[0] == 403
        bearer = json.loads(runtime.read_text())["token"]

        source = tmp_path / "originals"
        source.mkdir()
        for i in range(180):
            image = Image.new("RGB", (1024, 768), (i, 71, 120))
            ImageDraw.Draw(image).text((12, 20), str(i), fill="white")
            image.save(source / f"{i:03}.jpg")
        digest = {p.name: hashlib.sha256(p.read_bytes()).digest() for p in source.iterdir()}
        assert request(origin, "/api/collections/local", bearer,
                       payload={"root": str(source), "display_name": "Busy stop"})[0] == 202
        with sqlite3.connect(settings.data_dir / "db/pvi.sqlite3") as db:
            wait_for(lambda: db.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='workflows.library_ingest' AND state='RUNNING'"
            ).fetchone()[0])
            before_stop = db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            start = time.monotonic()
            # Test the bridge receipt separately from the eventual lock release.
            assert bridge(config, "stop")[-1]["state"] == "STOP_REQUESTED"
            accepted = round(time.monotonic() - start, 3)
            wait_for(lambda: bridge(config, "status")[-1]["state"] == "STOPPED")
            stopped = round(time.monotonic() - start, 3)
            kept = db.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            job_id, outcome = db.execute(
                "SELECT job_id, state FROM jobs WHERE kind='workflows.library_ingest'"
            ).fetchone()
            assert kept >= before_stop
            recovered = bridge(config)[-1]
            assert recovered["state"] == "READY" and recovered["epoch"] != started["epoch"]
            if outcome == "CANCELLED":
                bearer = json.loads(runtime.read_text())["token"]
                assert request(origin, f"/api/jobs/{job_id}/retry", bearer, payload={})[0] == 202
            wait_for(lambda: db.execute(
                "SELECT state FROM jobs WHERE kind='workflows.library_ingest' "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()[0] == "SUCCEEDED", 140)
            assert db.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == len(digest)
        assert all(hashlib.sha256((source / name).read_bytes()).digest() == value
                   for name, value in digest.items())
        print(f"Three launchers shared one Core; real TTL {expires['expires_in']}s; "
              f"busy receipt {accepted}s, lock release {stopped}s, "
              f"assets before/after stop {before_stop}/{kept}, result {outcome}, recovered {len(digest)}")
    finally:
        ctl.stop(settings)


def test_real_bridge_upgrade_cancel_then_backup_and_confirm(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    settings, _, source = old_library(tmp_path)
    settings.api.port = port()
    config = write_profile(settings, tmp_path / "upgrade.toml")
    target = settings.data_dir / "db/pvi.sqlite3"
    before = hashlib.sha256(target.read_bytes()).digest()
    ctl = RuntimeController()
    try:
        cancelled = bridge(config, response='{"confirm":false}\n')
        assert [row["state"] for row in cancelled] == ["UPGRADE_REQUIRED", "CANCELLED"]
        assert hashlib.sha256(target.read_bytes()).digest() == before
        assert ctl.probe(settings) is None
        approved = bridge(config, response='{"confirm":true}\n')
        assert [row["state"] for row in approved] == ["UPGRADE_REQUIRED", "READY"]
        backups = list(tmp_path.glob("PVI-backup-before-update-*"))
        assert len(backups) == 1
        from pvi_core.bootstrap.container import maintenance
        _, revision = maintenance().inspect_backup(backups[0])
        assert revision == "0017_read_integrity"
        with sqlite3.connect(target) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == SCHEMA_HEAD
        assert (source / "untouched.bin").read_bytes() == b"synthetic original"
        print(f"Upgrade cancelled unchanged; accepted upgrade verified {revision} backup -> {SCHEMA_HEAD}")
    finally:
        ctl.stop(settings)

def test_runtime_panel_reports_only_actionable_import_and_retries_once(container, client, source):
    activity = "/api/runtime/activity"
    assert client.get(activity, headers={"Authorization": ""}).status_code == 401
    created = client.post("/api/collections/local", json={"root": str(source), "display_name": "测试合集"},
                          headers={"Idempotency-Key": "desktop-import"})
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    epoch = container.store.begin_epoch()
    assert client.get(activity).json()["active"] == 1
    with container.store.write() as tx:
        container.jobs.cancel(tx, job_id)
    assert client.get(activity).json() == {
        "epoch": epoch, "active": 0,
        "retryable": [{"job_id": job_id, "state": "CANCELLED", "collection": "测试合集", "operation": None}],
    }
    endpoint = f"/api/jobs/{job_id}/retry"
    key = {"Idempotency-Key": "desktop-retry-" + job_id}
    assert client.post(endpoint, json={"desktop_epoch": "stale"}, headers=key).status_code == 409
    queued = client.post(endpoint, json={"desktop_epoch": epoch}, headers=key)
    assert queued.status_code == 202
    assert client.post(endpoint, json={"desktop_epoch": epoch}, headers=key).json() == queued.json()
    assert client.get(activity).json() == {"epoch": epoch, "active": 1, "retryable": []}



def test_runtime_panel_retry_updates_formal_collection_receipt(container, client, source):
    path = "/api/collections/lifecycle"
    selection = {"action": "add", "root": str(source)}
    preview = client.post(path + "/preview", json=selection).json()["preview"]
    created = client.post(path + "/confirm", json={**selection, "preview": preview},
                          headers={"Idempotency-Key": "formal-import"})
    assert created.status_code == 200
    payload = created.json()
    job = payload["job_id"]
    operation = payload["operation_id"]
    with container.store.write() as tx:
        container.jobs.cancel(tx, job)
    assert client.get("/api/runtime/activity").json()["retryable"][0]["operation"] == operation
    headers = {"Idempotency-Key": "desktop-retry-" + job}
    body = {"desktop_epoch": container.store.begin_epoch()}
    assert client.post(f"/api/jobs/{job}/retry", json=body, headers=headers).status_code == 409
    endpoint = "/api/runtime/retry-collection"
    payload = {**body, "job_id": job}
    assert client.post(endpoint, json={**payload, "desktop_epoch": "stale"}, headers=headers).status_code == 409
    response = client.post(endpoint, json=payload, headers=headers)
    assert response.status_code == 200
    new_job = response.json()["job_id"]
    assert new_job != job
    assert client.post(endpoint, json=payload, headers=headers).json() == response.json()
    assert client.get(f"{path}/{operation}").json()["job_id"] == new_job
    assert client.get("/api/runtime/activity").json()["retryable"] == []


def test_data_location_switches_profile_after_verifying_copy(container, client, tmp_path, source):
    from contextlib import closing
    import sqlite3
    from pvi_core.platform.config import load_settings
    from services.desktop.maintenance import relocate_data
    from services.desktop.runtime_controller import write_profile
    from pvi_core.kernel.types import PVIError
    import pytest

    settings = container.settings
    with container.store.write() as tx:
        container.assets.register(tx, str(source), "测试合集")
        container.jobs.set_background_paused(tx, True)
    initial = client.get("/api/collections/data-location").json()
    assert initial["root"] == str(settings.data_dir)
    assert not initial["can_relocate"]
    expected = settings.data_dir / "staging" / "checkpoint.bin"
    expected.write_bytes(b"testing transfer")
    profile = write_profile(settings, settings.data_dir / "config" / "local.toml")
    container.store.engine.dispose()
    with pytest.raises(PVIError) as error:
        relocate_data(settings, profile, source / "new")
    assert error.value.code == "MAINTENANCE_TARGET_OVERLAP"
    assert load_settings(profile).data_dir == settings.data_dir
    target = relocate_data(settings, profile, tmp_path / "ssd-data")
    assert load_settings(profile).data_dir == target
    assert (target / "staging/checkpoint.bin").read_bytes() == expected.read_bytes()
    assert (settings.data_dir / "db/pvi.sqlite3").is_file()
    with closing(sqlite3.connect(target / "db/pvi.sqlite3")) as verified:
        assert verified.execute("SELECT display_name FROM libraries").fetchone() == ("测试合集",)
        assert verified.execute("SELECT value FROM app_state WHERE name='background-paused'").fetchone() == ("1",)


def test_relocation_reopens_original_if_new_runtime_fails(container, tmp_path, monkeypatch):
    from pvi_core.kernel.types import PVIError
    from pvi_core.platform.config import load_settings
    from services.desktop.maintenance import relocate_data, restart_after_relocation
    from services.desktop.runtime_controller import RuntimeController, write_profile

    original = container.settings
    profile = write_profile(original, tmp_path / "launch.toml")
    container.store.engine.dispose()
    target = relocate_data(original, profile, tmp_path / "copied")
    attempted = []

    def start(self, path):
        root = load_settings(path).data_dir
        attempted.append(root)
        if root == target:
            raise PVIError("START_FAILED", "test", 409)
        return {"url": "http://127.0.0.1/"}

    monkeypatch.setattr(RuntimeController, "start", start)
    monkeypatch.setattr(RuntimeController, "core_session", lambda self, settings: None)
    assert restart_after_relocation(profile, original, True)["url"] == "http://127.0.0.1/"
    assert attempted == [target, original.data_dir]
    assert load_settings(profile).data_dir == original.data_dir
    assert (target / "db/pvi.sqlite3").is_file()
