"""Compare every stable Home page with the formal CLI cursor order."""

import argparse
import hashlib
import io
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from time import perf_counter, sleep
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.response import addinfourl

import httpx
from typer.testing import CliRunner

from pvi_core.bootstrap.container import maintenance, maintenance_store
from pvi_core.platform.config import load_settings
from scripts.capacity_baseline_replay import ensure_current_schema
from services.agent.cli import client as agent_client
from services.cli.main import app
from services.desktop.runtime_controller import RuntimeController, write_profile


class ReplayOpener:
    """Use one bounded persistent connection for the actual CLI handlers in this replay."""

    def __init__(self, client, origin):
        self.client, self.origin = client, origin

    def open(self, request, timeout):
        assert request.full_url.startswith(self.origin + "/")
        headers = Message()
        data = bytearray()
        limit = 8 * 1024**2 + 1
        with self.client.stream(request.get_method(), request.full_url, headers=dict(request.header_items()),
                                content=request.data, timeout=timeout) as response:
            for name, value in response.headers.multi_items():
                headers[name] = value
            for chunk in response.iter_bytes(65536):
                data.extend(chunk[:limit - len(data)])
                if len(data) >= limit:
                    break
        content = io.BytesIO(data)
        if not 200 <= response.status_code < 300:
            raise HTTPError(request.full_url, response.status_code, response.reason_phrase, headers, content)
        return addinfourl(content, headers, request.full_url, response.status_code)


def home_pages(root, client, session):
    headers = {"Origin": session["url"], "Authorization": "Bearer " + session["token"]}
    client.post("/ui-session", headers=headers).raise_for_status()

    def home(offset, version=None):
        params = {"state": json.dumps({"tab": "folders", "offset": offset})}
        if version:
            params["home_view"] = version
        return client.get("/api/pvi/library-items", params=params).raise_for_status().json()

    first = home(0)
    version = first["home_view"]["version"]
    expected = first["total_count"]
    size = first["limit"]
    benchmark = root / "benchmark.json"
    inventory = (
        json.loads(benchmark.read_bytes())
        if benchmark.exists()
        else {"baseline_assets": 10001, "new_assets": 120}
    )
    assert expected == inventory["baseline_assets"] + inventory["new_assets"]
    assert not first["home_view"]["updating"]
    all_home = [item["id"] for item in first["items"]]
    offsets = range(size, expected, size)
    with ThreadPoolExecutor(max_workers=4) as pool:
        for offset, page in zip(
            offsets, pool.map(lambda offset: home(offset, version), offsets), strict=True
        ):
            assert page["offset"] == offset and page["total_count"] == expected
            assert page["home_view"]["version"] == version
            all_home.extend(item["id"] for item in page["items"])
    return all_home, expected, len(offsets) + 1


def check(root: Path):
    session = json.loads((root / "data/runtime/session.json").read_bytes())
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)
    with httpx.Client(base_url=session["url"], trust_env=False, timeout=30, limits=limits) as client:
        for attempt in range(3):
            try:
                all_home, expected, pages = home_pages(root, client, session)
                break
            except httpx.HTTPStatusError as exc:
                error = exc.response.json()
                if exc.response.status_code != 409 or error.get("code") != "HOME_VIEW_STALE" or attempt == 2:
                    raise
                print("Catalog opened a new revision; checking all pages of the new view", flush=True)
    runner = CliRunner()
    payload = root / "cli-home-query.json"
    rule = {"limit": 200}
    cli = []
    profile = root / "local.toml"
    with httpx.Client(trust_env=False, limits=httpx.Limits(max_connections=1, max_keepalive_connections=1)) as client:
        agent = agent_client(profile)
        opener = ReplayOpener(client, session["url"])
        agent.opener = opener
        agent.runtime = RuntimeController(read_opener=opener)
        with patch("services.agent.cli.client", return_value=agent):
            while True:
                payload.write_text(json.dumps({"body": rule}), encoding="utf8")
                response = runner.invoke(
                    app, ["agent", "call", "search", "--config", str(profile), "--input", str(payload)]
                )
                if response.exception and not isinstance(response.exception, SystemExit):
                    raise response.exception
                assert response.exit_code == 0, response.stdout
                page = json.loads(response.stdout)["result"]
                cli.extend(item["asset_id"] for item in page["items"])
                cursor = page["next_cursor"]
                if not cursor:
                    break
                rule["cursor"] = cursor
    assert cli == all_home
    assert len(cli) == len(set(cli)) == expected
    proof = {
        "count": len(cli),
        "home_pages": pages,
        "cli_pages": (expected + 199) // 200,
        "ordered_id_sha256": hashlib.sha256("\n".join(cli).encode()).hexdigest(),
    }
    (root / "home-cli.json").write_text(json.dumps(proof, indent=2), encoding="utf8")
    print("Home and CLI ordered assets:", expected, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--restore-to", type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    profile = root / "local.toml"
    restore_report = None
    if args.restore_to:
        target = args.restore_to.resolve()
        target.mkdir()
        settings = load_settings(profile)
        store = maintenance_store(settings)
        service = maintenance()
        started = perf_counter()
        try:
            backup = service.backup(store, settings.data_dir, target / "backup")
        finally:
            store.engine.dispose()
        backed_up = perf_counter()
        copied = settings.model_copy(update={"data_dir": target / "data"})
        service.restore(target / "backup", copied.data_dir)
        restore_report = {
            "files": backup["file_count"],
            "backup_seconds": backed_up - started,
            "restore_seconds": perf_counter() - backed_up,
        }
        (target / "restore-timings.json").write_text(json.dumps(restore_report, indent=2), encoding="utf8")
        for name in ("benchmark.json", "home-cli.json"):
            if (root / name).is_file():
                shutil.copyfile(root / name, target / ("before-" + name if name == "home-cli.json" else name))
        root = target
        profile = write_profile(copied, root / "local.toml")
        restored_at = perf_counter()
        ensure_current_schema(profile)
        restore_report["schema_check_and_migration_seconds"] = perf_counter() - restored_at
    runtime = RuntimeController()
    try:
        runtime.start(profile)
        settings = load_settings(profile)
        ready = perf_counter() + 30
        while perf_counter() < ready:
            observed = runtime.probe(settings)
            if observed and observed["status"].get("worker_online"):
                break
            sleep(0.25)
        else:
            raise RuntimeError("Worker did not settle after reopening the test catalog")
        check(root)
    finally:
        runtime.stop(load_settings(profile))
    if restore_report is not None:
        reference = root / "before-home-cli.json"
        proof = json.loads((root / "home-cli.json").read_bytes())
        if reference.is_file():
            assert json.loads(reference.read_bytes()) == proof
        (root / "restore-proof.json").write_text(
            json.dumps(restore_report | proof, indent=2), encoding="utf8"
        )
