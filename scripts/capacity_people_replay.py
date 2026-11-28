"""Verify real CPU people scans, manual edits and independent restore on a small local trial."""

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import text

from pvi_core.bootstrap.container import build, maintenance
from pvi_core.people.ann import build_candidates
from pvi_core.people.catalog import current
from pvi_core.platform.config import Settings
from services.api.app import create_app
from services.worker.main import run_worker


def call(client, endpoint, data=None, status=200):
    response = (
        client.get(endpoint)
        if data is None
        else client.post(endpoint, json=data, headers={"Idempotency-Key": uuid4().hex})
    )
    if response.status_code != status:
        raise RuntimeError(
            f"{endpoint}: {response.status_code}; {response.json().get('error', {}).get('code')}"
        )
    return response.json()


def ingest(c, folder, images):
    folder.mkdir()
    for i, image in enumerate(images):
        shutil.copyfile(image, folder / (str(i) + image.suffix))
    with c.store.write() as tx:
        library = c.assets.register(tx, str(folder), "People fixture")
        c.workflows.queue(tx, library["library_id"], catalog_only=True)
    run_worker(c, once=True)
    return library["library_id"]


def run(folder, images, config, ann_only=False):
    folder.mkdir()
    os.environ["PVI_PEOPLE_CONFIG"] = str(config.resolve())
    settings = Settings(data_dir=folder / "data")
    c = build(settings, initialize=True)
    first = ingest(c, folder / "first", images[:1])
    second = ingest(c, folder / "second", images[1:])
    token = uuid4().hex
    report = {"source_digests": [hashlib.sha256(p.read_bytes()).hexdigest() for p in images]}
    with TestClient(create_app(c, token), headers={"Authorization": "Bearer " + token}) as client:
        for stage, library in (("initial", first), ("incremental", second)):
            started = perf_counter()
            call(client, "/api/people/scan", {"library": library}, status=202)
            run_worker(c, once=True)
            people = call(client, "/api/people")
            if people["job"]["state"] != "SUCCEEDED":
                raise RuntimeError(str(people["job"]["error"]))
            report[stage] = {"counts": people["job"]["counts"], "seconds": perf_counter() - started}
            if stage == "initial":
                group = people["groups"][0]
                saved = call(
                    client,
                    "/api/people/edit",
                    dict(
                        version=people["version"],
                        action="save-group",
                        group=group["key"],
                        name="容量演练",
                    ),
                )
                identity = saved["group"]
                members = group["items"]
                if ann_only:
                    generation = build_candidates(c.store, settings.data_dir)
                    with c.store.write() as tx:
                        saved_state = current(tx)
                        # This isolated fixture models a ledger without an all-pairs matrix.
                        tx.connection.execute(text("UPDATE people_index SET distances=X''"))
        if ann_only:
            assert people["indexed_page"]
            neighbors = call(client, "/api/people/neighbors?face=" + members[0])
            assert neighbors["generation"] == generation["generation"]
            assert neighbors["delta"] == report["incremental"]["counts"]["faces"]
            with c.store.read() as tx:
                assert current(tx) == saved_state
                assert (
                    tx.connection.execute(text("SELECT length(distances) FROM people_index")).scalar_one()
                    == 0
                )
            report["incremental"]["candidate_delta"] = neighbors["delta"]
        else:
            assert any(g["key"] == identity and g["items"] == members for g in people["groups"])
        assert client.get("/api/people/portrait/" + members[0]).status_code == 200
    service = maintenance()
    backup = service.backup(c.store, settings.data_dir, folder / "backup")
    c.store.engine.dispose()
    restored = settings.model_copy(update={"data_dir": folder / "restored"})
    service.restore(folder / "backup", restored.data_dir)
    reopened = build(restored)
    try:
        with TestClient(create_app(reopened, token), headers={"Authorization": "Bearer " + token}) as client:
            people = call(client, "/api/people")
            if ann_only:
                assert people["indexed_page"]
                assert call(client, "/api/people/neighbors?face=" + members[0]) == neighbors
                with reopened.store.read() as tx:
                    assert current(tx) == saved_state
                report.update(
                    restored_files=backup["file_count"],
                    restored_candidates_equal=True,
                    restored_manual_state_equal=True,
                )
            else:
                assert any(g["key"] == identity and g["items"] == members for g in people["groups"])
                call(client, "/api/people/edit", dict(version=people["version"], action="undo"))
                assert all(not group["saved"] for group in call(client, "/api/people")["groups"])
                report.update(restored_files=backup["file_count"], restore_and_undo=True)
    finally:
        reopened.store.engine.dispose()
    (folder / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ann-only", action="store_true")
    parser.add_argument("images", nargs="+", type=Path)
    args = parser.parse_args()
    if not 2 <= len(args.images) <= 32 or not all(image.is_file() for image in args.images):
        parser.error("Provide 2–32 existing authorized trial images")
    run(args.folder.resolve(), args.images, args.config, args.ann_only)
