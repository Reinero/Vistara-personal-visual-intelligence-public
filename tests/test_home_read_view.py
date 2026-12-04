from shutil import copyfile

import pytest
from PIL import Image
from sqlalchemy import text

from pvi_core.workflows.catalog_query import CatalogQuery
from test_auto_tags import tagged  # noqa: F401
from test_source_sets_d2 import activate, dual, predict  # noqa: F401


def revisions(container):
    with container.store.read() as tx:
        return dict(tx.connection.execute(text("SELECT name,value FROM revisions")).all())


@pytest.mark.parametrize("is_copy", [True, False])
@pytest.mark.parametrize("operation", ["first", "filtered", "offset"])
def test_additive_file_write_hits_legacy_postcheck(dual, monkeypatch, tmp_path, is_copy, operation):
    container, api, profiles, _, _, _ = dual
    predict(dual)
    activate(dual)
    root = tmp_path / "incoming"
    root.mkdir()
    with container.store.write() as tx:
        original = container.assets.libraries(tx)[0]
        incoming = container.assets.register(tx, str(root), "incoming")
    path = root / "test.png"
    if is_copy:
        copyfile(tmp_path / "images/one.png", path)
    else:
        Image.new("RGB", (34, 29), "violet").save(path)
    info = container.assets.inspect(path, root)
    execute = CatalogQuery.execute

    def include_write(workflow, tx, body):
        page = execute(workflow, tx, body)
        with container.store.write() as writer:
            container.assets.record(writer, incoming["library_id"], path, info, "test")
        return page

    rule = {"limit": 2}
    if operation == "filtered":
        rule["filter_query"] = "raw_tag:test_shape"
        rule["prediction_scope"] = {"selection": "FIXED_SOURCES",
                                    "source_ids": [profiles[0]["model_source_id"]], "support": "ANY"}
    if operation == "offset":
        rule["page_offset"] = 2
    endpoint = "/api/browse/query"
    initial = api.post(endpoint, json=rule)
    assert initial.status_code == 200, initial.text
    before = revisions(container)
    monkeypatch.setattr(CatalogQuery, "execute", include_write)
    failed = api.post(endpoint, json=rule)
    after = revisions(container)
    monkeypatch.setattr(CatalogQuery, "execute", execute)
    assert failed.status_code == 409 and failed.json()["error"]["code"] == "QUERY_CONTEXT_CHANGED"
    expected = {"catalog": 1, "catalog_append": 1}
    if not is_copy:
        expected["sidebar_visible"] = 1
    assert {key: val - before.get(key, 0) for key, val in after.items() if before.get(key, 0) != val} == expected
    assert api.post(endpoint, json=rule).status_code == 200
    if initial.json()["next_cursor"] and operation != "offset":
        stale = api.post(endpoint, json={**rule, "cursor": initial.json()["next_cursor"]})
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "CURSOR_STALE"
    with container.store.read() as tx:
        assert container.assets.library(tx, original["library_id"])["revision"] == original["revision"]


def test_read_view_keeps_pages_and_discards_revoked_files(dual, tmp_path):
    container, api, profiles, ids, _, _ = dual
    predict(dual)
    activate(dual)
    root = tmp_path / "incoming"
    root.mkdir()
    with container.store.write() as tx:
        original = container.assets.libraries(tx)[0]
        incoming = container.assets.register(tx, str(root), "incoming")
        job = container.workflows.queue(tx, incoming["library_id"], catalog_only=True)
    first = api.post("/api/browse/home", json={"limit": 2}).json()
    view = first["home_view"]["version"]
    assert first["home_view"]["updating"]
    path = root / "new.png"
    Image.new("RGB", (32, 33), "violet").save(path)
    info = container.assets.inspect(path, root)
    with container.store.write() as tx:
        new_id = container.assets.record(tx, incoming["library_id"], path, info, "test")
    following = api.post("/api/browse/home", params={"view": view}, json={"limit": 2, "page_offset": 2}).json()
    combined = [item["asset_id"] for item in first["items"] + following["items"]]
    assert len(set(combined)) == 4 and set(combined) == set(ids)
    assert first["home_view"] == following["home_view"]
    assert api.post("/api/browse/query", json={"limit": 2}).json()["total_count"] == 5
    with container.store.write() as tx:
        container.assets.set_enabled(tx, original["library_id"], False, original["revision"])
    stale = api.get("/api/browse/home-view", params={"view": view})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "HOME_VIEW_STALE"
    replacement = api.post("/api/browse/home", json={"limit": 2}).json()
    assert [item["asset_id"] for item in replacement["items"]] == [new_id]
    with container.store.write() as tx:
        tx.connection.execute(text("UPDATE jobs SET state='CANCELLED' WHERE job_id=:id"), {"id": job["job_id"]})
    assert api.post("/api/browse/home", json={"limit": 2}).json()["home_view"]["updating"] is False


def test_incoming_collection_warms_independently_of_existing_library(client, container, source, tmp_path):
    incoming_root = tmp_path / "incoming"
    incoming_root.mkdir()
    with container.store.write() as tx:
        existing = container.assets.register(tx, str(source), "Existing")
        incoming = container.assets.register(tx, str(incoming_root), "Incoming")
    for offset, (folder, library) in enumerate(((source, existing), (incoming_root, incoming))):
        folder.mkdir(exist_ok=True)
        if offset:
            with container.store.write() as tx:
                container.workflows.queue(tx, incoming["library_id"], catalog_only=True)
            ordinary = client.post("/api/browse/home", json={"limit": 42}).json()
            initial = client.post(
                "/api/browse/home?bootstrap=true",
                json={"limit": 42, "filters": {"library_ids": [library["library_id"]]}},
            ).json()
            assert ordinary["total_count"] >= 42
            assert initial["total_count"] == 0 and initial["home_view"]["warming"]
        for n in range(42):
            source_file = folder / f"generated-{n}.png"
            Image.new("RGB", (16, 16), (n + 50 * offset, 33, 54)).save(source_file)
            info = container.assets.inspect(source_file, folder)
            with container.store.write() as tx:
                container.assets.record(tx, library["library_id"], source_file, info, "test")
    fresh = client.post(
        "/api/browse/home?bootstrap=true",
        json={"limit": 42, "filters": {"library_ids": [incoming["library_id"]]}},
    ).json()
    assert len(fresh["items"]) == 42 and not fresh["home_view"]["warming"]
    assert fresh["home_view"]["version"] != initial["home_view"]["version"]
    assert client.get("/api/browse/home-view", params={"view": initial["home_view"]["version"]}).status_code == 409
    assert client.get("/api/browse/home-view", params={"view": ordinary["home_view"]["version"]}).status_code == 200
    assert client.get("/api/browse/home-view", params={"view": fresh["home_view"]["version"]}).status_code == 200


def test_copy_can_change_file_choice_and_folder_membership(dual, tmp_path):
    container, api, *_ = dual
    root = tmp_path / "0-incoming"
    root.mkdir()
    path = root / "alternate-name.png"
    copyfile(tmp_path / "images/one.png", path)
    info = container.assets.inspect(path, root)
    with container.store.write() as tx:
        incoming = container.assets.register(tx, str(root), "incoming")
    endpoint = "/api/browse/query"
    before = api.post(endpoint, json={}).json()
    assert api.post(endpoint, json={"filters": {"library_ids": [incoming["library_id"]]}}).json()["total_count"] == 0
    with container.store.write() as tx:
        identity = container.assets.record(tx, incoming["library_id"], path, info, "test")
    after = api.post(endpoint, json={}).json()
    assert [row["asset_id"] for row in before["items"]] == [row["asset_id"] for row in after["items"]]
    old_file = next(row for row in before["items"] if row["asset_id"] == identity)
    new_file = next(row for row in after["items"] if row["asset_id"] == identity)
    assert old_file["display_name"] == "one.png" and new_file["display_name"] == "alternate-name.png"
    scoped = api.post(endpoint, json={"filters": {"library_ids": [incoming["library_id"]]}}).json()
    assert [row["asset_id"] for row in scoped["items"]] == [identity]


def test_first_home_read_can_retry_after_live_change(client, container, monkeypatch):
    execute = CatalogQuery.execute

    def change_capability(workflow, tx, body, **kwargs):
        page = execute(workflow, tx, body, **kwargs)
        with container.store.write() as writer:
            container.store.bump(writer, "capability")
        return page

    monkeypatch.setattr(CatalogQuery, "execute", change_capability)
    reply = client.post("/api/browse/home", json={})
    assert reply.status_code == 409 and reply.json()["error"]["code"] == "QUERY_CONTEXT_CHANGED"


def test_view_expiry_is_enforced_before_background_timer(client, container, tmp_path, monkeypatch):
    import services.api.home_read_view as module

    root = tmp_path / "incoming-expiry"
    root.mkdir()
    with container.store.write() as tx:
        incoming = container.assets.register(tx, str(root), "incoming")
        container.workflows.queue(tx, incoming["library_id"], catalog_only=True)
    clock = 100
    monkeypatch.setattr(module, "monotonic", lambda: clock)
    first = client.post("/api/browse/home", json={}).json()["home_view"]
    clock += module.HomeReadView.lifetime
    stale = client.get("/api/browse/home-view", params={"view": first["version"]})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "HOME_VIEW_STALE"
    next_page = client.post("/api/browse/home", json={}).json()["home_view"]
    assert next_page["updating"] and next_page["version"] != first["version"]


def test_initial_home_refreshes_short_page_then_holds_full_snapshot(dual, tmp_path):
    container, api, *_ = dual
    root = tmp_path / "bootstrap"
    root.mkdir()
    with container.store.write() as tx:
        incoming = container.assets.register(tx, str(root), "initial")
        container.workflows.queue(tx, incoming["library_id"], catalog_only=True)

    def add(number):
        path = root / f"{number}.png"
        Image.new("RGB", (32, 30), (number, number, 90)).save(path)
        info = container.assets.inspect(path, root, warm_display=False)
        with container.store.write() as tx:
            return container.assets.record(tx, incoming["library_id"], path, info, "bootstrap")

    endpoint = "/api/browse/home?bootstrap=true"
    first = api.post(endpoint, json={"limit": 42}).json()
    assert first["home_view"]["warming"]
    inserted = add(1)
    second = api.post(endpoint, json={"limit": 42}).json()
    assert second["home_view"]["version"] != first["home_view"]["version"]
    assert inserted in {item["asset_id"] for item in second["items"]}
    for n in range(2, 45):
        add(n)
    full = api.post(endpoint, json={"limit": 42}).json()
    assert len(full["items"]) == 42
    assert not full["home_view"]["warming"]
    added_after = add(50)
    held = api.post(endpoint, json={"limit": 42}).json()
    assert held["home_view"] == full["home_view"]
    assert added_after not in {item["asset_id"] for item in held["items"]}

@pytest.mark.parametrize("pinned", [False, True])
def test_home_uses_published_labels_during_background_prediction(dual, monkeypatch, tmp_path, pinned):
    container, api, *_ = dual
    predict(dual)
    activate(dual)
    if pinned:
        root = tmp_path / "prediction-overlap"
        root.mkdir()
        with container.store.write() as tx:
            library = container.assets.register(tx, str(root), "Incoming")
            container.workflows.queue(tx, library["library_id"], catalog_only=True)

    endpoint = "/api/browse/home?bootstrap=true&explanations=false"
    rule = {
        "filters": {"sort_keys": ["modified_desc"]},
        "filter_query": "raw_tag:test_shape",
        "prediction_scope": {"selection": "ALL_ACTIVE", "support": "ANY", "source_ids": []},
        "limit": 2,
        "page_offset": 0,
    }
    baseline = api.post(endpoint, json=rule)
    assert baseline.status_code == 200, baseline.text
    execute = CatalogQuery.execute

    def advance_unpublished_predictions(workflow, tx, body, **kwargs):
        page = execute(workflow, tx, body, **kwargs)
        with container.store.write() as writer:
            container.store.bump(writer, "prediction")
        return page

    monkeypatch.setattr(CatalogQuery, "execute", advance_unpublished_predictions)
    first = api.post(endpoint, json=rule)
    assert first.status_code == 200, first.text
    assert first.json() == baseline.json()
    view = first.json()["home_view"]["version"]
    second = api.post("/api/browse/home", params={"view": view}, json=rule | {"page_offset": 2})
    assert second.status_code == 200, second.text
    assert set(item["asset_id"] for item in first.json()["items"]).isdisjoint(
        item["asset_id"] for item in second.json()["items"]
    )
    with container.store.write() as tx:
        if pinned:
            tx.connection.execute(text("UPDATE tag_source_chunks SET data_json='{}'"))
        else:
            container.store.bump(tx, "taxonomy")
    stale = api.get("/api/browse/home-view", params={"view": view})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "HOME_VIEW_STALE"
