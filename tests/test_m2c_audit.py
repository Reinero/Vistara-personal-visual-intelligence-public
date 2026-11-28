# ruff: noqa: F811
import pytest
from sqlalchemy import text
from test_auto_tags import tagged  # noqa: F401
from test_collections_hybrid import create_album
from test_tag_projection import projected  # noqa: F401

from pvi_core.kernel.tag_types import canonical, checksum


def rewrite_definition(c, album, change):
    value = {
        **album["definition"],
        "_resolved_concept_ids": album["resolved_concept_ids"],
        "_resolved_concept_bindings": album["resolved_concept_bindings"],
    }
    change(value)
    with c.store.write() as tx:
        tx.connection.execute(
            text("UPDATE albums SET definition_json=:data,checksum=:checksum WHERE album_id=:id"),
            {"data": canonical(value), "checksum": checksum(value), "id": album["album_id"]},
        )


@pytest.mark.parametrize(
    "change",
    [
        lambda v: v.pop("include_hidden"),
        lambda v: v.update(version=99),
        lambda v: v.update(library_scope={"mode": "FIXED_IDS", "ids": []}),
        lambda v: v.update(filter_expression={"ast_version": 1, "tag_source": None, "root": None}),
        lambda v: v.update(top_k=10),
    ],
)
def test_invalid_durable_album_never_executes_or_advertises_available(projected, change):
    case, _ = projected
    c, api, *_ = case
    album, _ = create_album(case)
    rewrite_definition(c, album, change)
    path = f"/api/albums/{album['album_id']}"
    metadata = api.get(path)
    assert metadata.status_code == 200
    assert metadata.json()["execution_available"] is False
    assert metadata.json()["reason_code"] == "QUERY_INVALID"
    response = api.get(path + "/items")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "QUERY_INVALID"


def test_saved_concept_references_cannot_silently_rebind(projected):
    case, _ = projected
    c, api, *_ = case
    album, _ = create_album(case)
    rewrite_definition(c, album, lambda v: v.update(_resolved_concept_ids=["retired-concept-id"]))
    path = f"/api/albums/{album['album_id']}"
    assert api.get(path).json()["reason_code"] == "QUERY_INVALID"
    assert api.get(path + "/items").json()["error"]["code"] == "QUERY_INVALID"


def test_malformed_album_metadata_is_controlled_not_internal_error(projected):
    case, _ = projected
    c, api, *_ = case
    album, _ = create_album(case)
    rewrite_definition(c, album, lambda v: v.pop("name"))
    for path in ("/api/albums", f"/api/albums/{album['album_id']}", f"/api/albums/{album['album_id']}/items"):
        response = api.get(path)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "TAG_ARTIFACT_INVALID"


def test_concept_slug_binding_survives_rename_and_rejects_drift(projected):
    from test_annotations_api import post

    case, concept = projected
    c, api, *_ = case
    album, _ = create_album(case)
    path = f"/api/albums/{album['album_id']}"
    assert album["resolved_concept_bindings"] == {"test_shape": concept["concept_id"]}
    renamed = post(api, path + "/update", {"expected_revision": 1, "name": "renamed"})
    assert renamed["resolved_concept_bindings"] == album["resolved_concept_bindings"]
    rewrite_definition(
        c, renamed, lambda v: v.update(_resolved_concept_bindings={"changed-slug": concept["concept_id"]})
    )
    assert api.get(path + "/items").json()["error"]["code"] == "QUERY_INVALID"
