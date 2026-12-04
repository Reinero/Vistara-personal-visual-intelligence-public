import hashlib
import json
import os

import pytest
from test_local_browse import browse, setup

from pvi_core.assets.adapters.file_mutations import checked_rename, identity
from pvi_core.kernel.types import PVIError
from services.api.folder_rename import recover_interrupted_folder_rename


@pytest.mark.skipif(os.name != "nt", reason="Windows handle rename")
def test_unicode_rename_roundtrip_and_conflict(tmp_path):
    source = tmp_path / "原图.jpg"
    source.write_bytes(b"fixture")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    token = identity(source)
    for length in range(1, 12):
        target = source.with_name("图" * length + "😀.jpg")
        checked_rename(source, target, token, digest)
        assert target.is_file() and identity(target) == token
        checked_rename(target, source, token, digest)
    occupied = source.with_name("已有.jpg")
    occupied.write_bytes(b"another image")
    with pytest.raises(PVIError):
        checked_rename(source, occupied, token, digest)
    assert occupied.read_bytes() == b"another image" and source.read_bytes() == b"fixture"


def test_collection_display_name_is_metadata_even_during_ingest(container, client, source):
    original = source / "blue.png"
    contents = original.read_bytes()
    lib = setup(container, client, source)
    item = browse(client)["items"][0]
    endpoint = f"/api/libraries/{lib['library_id']}/display-name"
    with container.store.write() as tx:
        container.workflows.queue(tx, lib["library_id"], catalog_only=True)

    body = {"display_name": "  新合集 / 标签: 01  ", "expected_name": lib["display_name"]}
    result = client.post(endpoint, json=body, headers={"Idempotency-Key": "display-name"})
    assert result.status_code == 200, result.text
    assert result.json()["display_name"] == "新合集 / 标签: 01"
    assert client.post(endpoint, json=body, headers={"Idempotency-Key": "display-name"}).json() == result.json()
    assert client.post(endpoint, json=body, headers={"Idempotency-Key": "stale-name"}).status_code == 409
    current = client.get("/api/libraries").json()["items"][0]
    assert current == lib | {"display_name": "新合集 / 标签: 01"}
    assert original.read_bytes() == contents
    assert browse(client)["items"][0] == item
    assert client.post(
        f"/api/libraries/{lib['library_id']}/folder-rename", json={}, headers={"Idempotency-Key": "legacy"}
    ).status_code == 405


@pytest.mark.skipif(os.name != "nt", reason="Windows directory handle rename")
def test_legacy_folder_journal_is_recovered(container, source):
    current = source / "原目录"
    current.mkdir()
    interrupted = source / "未提交"
    token = identity(current)
    journal = container.settings.data_dir / "runtime/folder-rename.json"
    journal.write_text(json.dumps({"source": str(current), "target": str(interrupted), "identity": token,
                                   "route": "/api/libraries/old/folder-rename", "operation": "interrupted"}),
                       encoding="utf-8")
    current.rename(interrupted)
    recover_interrupted_folder_rename(container)
    assert not journal.exists() and not interrupted.exists()
    assert identity(current) == token
