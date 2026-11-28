"""Rehearse visibility, replacement, retirement, alias and publication changes on a restored catalog."""

import argparse
import json
from pathlib import Path
from time import monotonic, perf_counter, sleep
from uuid import uuid4

import httpx
from PIL import Image
from sqlalchemy import text

from pvi_core.bootstrap.container import maintenance, maintenance_store
from pvi_core.platform.config import load_settings
from scripts.capacity_baseline_replay import ensure_current_schema
from services.desktop.runtime_controller import RuntimeController, write_profile


def run(backup, seed_profile, target, port, resume=False):
    images = target / "fixture-images"
    if resume:
        profile = target / "local.toml"
        settings = load_settings(profile)
        report = json.loads((target / "result.json").read_bytes())
        assert settings.data_dir == target / "data"
        assert [entry["action"] for entry in report["changes"]] == [
            "add", "hide_fixture_row", "restore_visibility", "rescan_replacement", "retire_collection",
        ]
    else:
        target.mkdir()
        original = load_settings(seed_profile)
        settings = original.model_copy(update={
            "data_dir": target / "data", "api": original.api.model_copy(update={"port": port}),
        })
        maintenance().restore(backup, settings.data_dir)
        profile = write_profile(settings, target / "local.toml")
        ensure_current_schema(profile)
        images.mkdir()
        for index in range(2):
            Image.new("RGB", (17, 19), (121, 84, index)).save(images / f"probe-{index}.png")
        report = {"changes": []}
    runtime = RuntimeController()

    def save():
        (target / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")

    try:
        runtime.start(profile)
        session = json.loads((settings.data_dir / "runtime/session.json").read_bytes())
        with httpx.Client(base_url=session["url"], timeout=40, trust_env=False,
                          headers={"Authorization": "Bearer " + session["token"]}) as client:
            client.post("/ui-session", headers={"Origin": session["url"]}).raise_for_status()

            def write(path, body):
                return client.post(path, json=body, headers={"Idempotency-Key": uuid4().hex}).raise_for_status().json()

            def wait(identity):
                if not identity:
                    return
                deadline = monotonic() + 240
                while monotonic() < deadline:
                    task = client.get(f"/api/jobs/{identity}").raise_for_status().json()
                    if task["state"] not in {"QUEUED", "RUNNING"}:
                        assert task["state"] == "SUCCEEDED", task.get("error")
                        return
                    sleep(0.3)
                raise RuntimeError("Isolated scope-change job did not settle within the observation window")

            def collection(body):
                root = "/api/collections/lifecycle"
                preview = client.post(root + "/preview", json=body).raise_for_status().json()
                result = write(root + "/confirm", body | {"preview": preview["preview"]})
                wait(result.get("job_id"))
                wait(result.get("projection_job"))
                return result

            def home():
                deadline = monotonic() + 30
                while True:
                    response = client.get("/api/pvi/library-items", params={"state": '{"tab":"folders"}'})
                    if response.status_code == 200:
                        return response.json()
                    failure = response.json()
                    if (response.status_code != 409 or failure.get("code") not in {"HOME_VIEW_STALE", "QUERY_CONTEXT_CHANGED"}
                            or monotonic() >= deadline):
                        raise RuntimeError(f"Failed to open a settled Home view: {response.status_code} {failure}")
                    sleep(0.25)

            def measure(name, action, count):
                prior = home()["home_view"]["version"]
                started = perf_counter()
                result = action()
                stale = client.get("/api/pvi/home-view", params={"view": prior})
                assert stale.status_code == 409 and stale.json().get("code") == "HOME_VIEW_STALE", stale.text
                visible = home()["total_count"]
                assert visible == count
                report["changes"].append(dict(action=name, status=stale.status_code, visible_assets=visible,
                                              seconds=perf_counter() - started))
                save()
                return result

            baseline = home()["total_count"]
            if not resume:
                report["baseline"] = baseline
                measure("add", lambda: collection({"action": "add", "root": str(images), "display_name": "Capacity fixture"}),
                        baseline + 2)
                listing = client.get("/api/libraries").raise_for_status().json()["items"]
                library = next(row["library_id"] for row in listing if row["display_name"] == "Capacity fixture")
                store = maintenance_store(settings)
                try:
                    def visibility(hidden):
                        with store.write() as tx:
                            identity = tx.connection.execute(text(
                                "SELECT asset_id FROM asset_files WHERE library_id=:id AND normalized_path LIKE '%probe-0.png'"
                            ), {"id": library}).scalar_one()
                            tx.connection.execute(text("UPDATE asset_visibility SET hidden=:hidden WHERE asset_id=:id"),
                                                  {"hidden": hidden, "id": identity})
                            store.bump(tx)

                    measure("hide_fixture_row", lambda: visibility(True), baseline + 1)
                    measure("restore_visibility", lambda: visibility(False), baseline + 2)
                finally:
                    store.engine.dispose()

                Image.new("RGB", (17, 19), (121, 84, 9)).save(images / "probe-0.png")
                measure("rescan_replacement", lambda: collection({"action": "rescan", "library_id": library}), baseline + 2)
                measure("retire_collection", lambda: collection({"action": "remove", "library_id": library}), baseline)
            else:
                assert report["baseline"] == baseline
            assert (images / "probe-0.png").is_file() and (images / "probe-1.png").is_file()

            concepts = client.get("/api/tags/concepts", params={"limit": 1}).raise_for_status().json()["items"]
            if not concepts:
                created = write("/api/tags/concepts", {"canonical_name": "容量演练概念", "slug": "capacity_scope_probe"})
                wait((created.get("rebuild") or {}).get("job_id"))
                concepts = [created]
            concept = concepts[0]
            context = client.get("/api/tags/user-aliases", params={"limit": 1}).raise_for_status().json()
            alias = {"alias": "容量演练别名", "concept_id": concept["concept_id"],
                     "expected_revision": context["revision"], "expected_taxonomy_revision": context["taxonomy_revision"]}
            measure("alias", lambda: write("/api/tags/user-aliases", alias), baseline)
            measure("publication", lambda: wait(write("/api/tags/projections/rebuild", {})["job_id"]), baseline)
    finally:
        runtime.stop(settings)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup", type=Path)
    parser.add_argument("profile", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--port", type=int, default=48931)
    parser.add_argument("--resume", action="store_true", help="Continue alias and publication after verified retirement")
    args = parser.parse_args()
    run(args.backup.resolve(), args.profile.resolve(), args.target.resolve(), args.port, args.resume)
