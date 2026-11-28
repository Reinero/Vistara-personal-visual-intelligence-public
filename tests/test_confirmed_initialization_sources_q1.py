# ruff: noqa: F401, F811
"""AI05 negative boundaries only: synthetic registered source fixtures."""

from uuid import uuid4

import pytest
from test_annotations_api import post
from test_auto_tags import tagged
from test_confirmed_initialization_q1 import PATH, body, read
from test_source_sets_d2 import drain, dual


@pytest.mark.parametrize("count", [1, 2])
def test_ai05_existing_sources_cannot_be_replaced_by_confirmed_initialization(dual, count):
    c, api, profiles, assets, sid, definition = dual
    initial = read(api)
    assert (
        initial["mode"] == "NO_ACTIVE_SOURCE" and initial["available_actions"]["prepare_confirmed"]["allowed"]
    )
    if count == 1:
        definition = dict(definition, members=definition["members"][:1])
        sid = post(api, "/api/tags/source-sets", definition, status=201)["source_set_id"]
    preview = post(api, f"/api/tags/source-sets/{sid}/preview", {"asset_ids": assets})
    post(
        api,
        f"/api/tags/source-sets/{sid}/activate",
        {
            "selection_id": preview["selection_id"],
            "expected_activation_revision": 0,
            "expected_projection_id": None,
            "confirm_partial": True,
        },
        status=202,
    )
    drain(c)
    ready = read(api)
    assert ready["mode"] == "SOURCE_SET_ACTIVE" and len(ready["members"]) == count
    original = ready["projection_id"]
    r = api.post(PATH, json=body(api), headers={"Idempotency-Key": str(uuid4())})
    assert r.status_code == 409 and r.json()["error"]["code"] == "INIT_SOURCE_MANAGED"
    assert read(api)["projection_id"] == original
