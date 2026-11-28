# ruff: noqa: F811
import json

import pytest
from test_auto_tags import tagged  # noqa: F401
from test_model_sources_d1 import legacy_fixture, snapshot
from test_tag_projection import projected  # noqa: F401

from pvi_core.kernel.tag_types import canonical, checksum


@pytest.mark.parametrize("revision", [-1, "broken"])
def test_matching_but_invalid_pointer_revisions_are_rejected(tagged, revision):
    c, api, *_ = tagged
    with c.store.write() as tx:
        for table in ["tag_active", "tag_source_active"]:
            c.tags.repo.update(tx, table, {"singleton": 1}, {"activation_revision": revision})
    response = api.get("/api/tags/source-set-state")
    assert response.status_code == 503 and response.json()["error"]["code"] == "SOURCE_SET_INVALID"


def test_invalid_source_revision_returns_structured_error(tagged):
    c, api, p, *_ = tagged
    with c.store.write() as tx:
        c.tags.repo.update(
            tx, "tag_model_sources", {"source_id": p["model_source_id"]}, {"revision": "broken"}
        )
    response = api.get("/api/tags/model-sources")
    assert response.status_code == 409 and response.json()["error"]["code"] == "SOURCE_BINDING_INVALID"


@pytest.mark.parametrize("version", [True, 2])
def test_migration_does_not_accept_unreadable_legacy_projection_version(projected, version):
    case, _ = projected
    c = case[0]
    legacy_fixture(c.store)
    with c.store.write() as tx:
        row = c.tags.repo.rows(tx, "tag_projections")[0]
        data = json.loads(row["data_json"])
        data["format_version"] = version
        c.tags.repo.update(
            tx,
            "tag_projections",
            {"projection_id": row["projection_id"]},
            {"data_json": canonical(data), "checksum": checksum(data)},
        )
    before = snapshot(c.store)
    with pytest.raises(RuntimeError, match="SOURCE_MIGRATION_INVALID"):
        c.store.initialize()
    assert snapshot(c.store) == before and c.store.schema_version() == "0013_tag_review"


@pytest.mark.parametrize("damage", ["empty", "threshold", "enabled", "margin", "group"])
def test_migration_checks_policy_semantics_not_only_checksum(tagged, damage):
    c, _, p, *_ = tagged
    legacy_fixture(c.store)
    policy = dict(p["policy"])
    if damage == "empty":
        policy = {}
    elif damage == "threshold":
        policy["thresholds"] = {"general": -1}
    elif damage == "enabled":
        policy["enabled_categories"] = ["meta"]
    elif damage == "margin":
        policy["margin"] = True
    else:
        policy["mutual_exclusions"] = [["not-a-label", "other"]]
    with c.store.write() as tx:
        c.tags.repo.update(
            tx,
            "tag_prediction_profiles",
            {"profile_id": p["profile_id"]},
            {"policy_json": canonical(policy), "checksum": checksum(policy)},
        )
    before = snapshot(c.store)
    with pytest.raises(RuntimeError, match="SOURCE_MIGRATION_INVALID"):
        c.store.initialize()
    assert snapshot(c.store) == before and c.store.schema_version() == "0013_tag_review"


@pytest.mark.parametrize("state", ["REVOKED", "ARCHIVED"])
def test_unavailable_source_cannot_be_served_as_active(projected, state):
    case, _ = projected
    c, api, p, *_ = case
    with c.store.write() as tx:
        c.tags.repo.update(tx, "tag_model_sources", {"source_id": p["model_source_id"]}, {"state": state})
    response = api.get("/api/tags/source-set-state")
    assert (
        response.status_code == 200
        and not response.json()["valid"]
        and response.json()["reason_code"] == "SOURCE_SET_INVALID"
    )


def test_corrupt_registry_sort_key_is_controlled(tagged):
    c, api, p, *_ = tagged
    with c.store.write() as tx:
        c.tags.repo.update(
            tx, "tag_model_sources", {"source_id": p["model_source_id"]}, {"source_key": b"bad-key"}
        )
    response = api.get("/api/tags/model-sources")
    assert response.status_code == 409 and response.json()["error"]["code"] == "SOURCE_BINDING_INVALID"


@pytest.mark.parametrize("field", ["format_version", "aggregation_version"])
def test_boolean_source_set_versions_are_not_integer_versions(projected, field):
    from pvi_core.kernel.model_sources import singleton_definition

    case, _ = projected
    c, api, p, *_ = case
    d = singleton_definition(p["model_source_id"], p["profile_id"])
    d[field] = True
    identity = checksum(d)
    with c.store.write() as tx:
        c.tags.repo.insert(
            tx,
            "tag_source_sets",
            dict(
                source_set_id=identity,
                definition_json=canonical(d),
                checksum=identity,
                created_at="synthetic",
            ),
        )
        c.tags.repo.update(tx, "tag_source_active", {"singleton": 1}, {"source_set_id": identity})
    response = api.get("/api/tags/source-set-state")
    assert response.status_code == 503 and response.json()["error"]["code"] == "SOURCE_SET_INVALID"


def test_owner_publish_rejects_wrong_projection_before_writing(projected):
    from test_annotations_api import post

    from pvi_core.kernel.types import PVIError

    case, _ = projected
    c, api, p, *_ = case
    other = post(
        api,
        "/api/tags/prediction-profiles",
        dict(
            tagger_fingerprint=p["fingerprint"],
            vocabulary_pack_version=p["vocabulary_version"],
            policy=p["policy"],
        ),
        status=201,
    )
    with c.store.read() as tx:
        before = c.tags.sources.state(tx)
    with pytest.raises(PVIError) as exc:
        with c.store.write() as tx:
            c.tags.sources.publish_singleton(
                tx, other["profile_id"], before["projection_id"], before["activation_revision"] + 1
            )
    assert exc.value.code == "SOURCE_POINTER_MISMATCH"
    with c.store.read() as tx:
        assert c.tags.sources.state(tx) == before


def test_parallel_profile_creation_has_one_source_and_distinct_bindings(tagged):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    c, api, p, _, _, path = tagged
    manifest = json.loads(path.read_text())
    manifest["tagger_id"] = "parallel-synthetic"
    manifest["revision"] = "p"
    path.write_text(json.dumps(manifest))
    model = c.taggers.register(path)
    barrier = Barrier(2)

    def create(key):
        barrier.wait(timeout=10)
        return api.post(
            "/api/tags/prediction-profiles",
            headers={"Idempotency-Key": key},
            json=dict(
                tagger_fingerprint=model["fingerprint"],
                vocabulary_pack_version=p["vocabulary_version"],
                policy=p["policy"],
            ),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(create, ["tab-a", "tab-b"]))
    assert [r.status_code for r in responses] == [201, 201]
    profiles = [r.json() for r in responses]
    assert (
        len({r["profile_id"] for r in profiles}) == 2 and len({r["model_source_id"] for r in profiles}) == 1
    )
    rows = api.get("/api/tags/model-sources").json()["items"]
    assert len([r for r in rows if r["model_family_key"] == "parallel-synthetic"]) == 1


def test_recomputed_link_checksum_cannot_rebind_to_another_family(tagged):
    c, api, p, _, _, path = tagged
    model = json.loads(path.read_text())
    model["tagger_id"] = "foreign-synthetic-family"
    model["revision"] = "foreign"
    path.write_text(json.dumps(model))
    registered = c.taggers.register(path)
    with c.store.write() as tx:
        manifest = c.taggers.manifest(tx, registered["fingerprint"])
        other = c.tags.sources.ensure(tx, manifest)
        row = c.tags.repo.rows(tx, "tag_profile_source_links", profile_id=p["profile_id"])[0]
        row["source_id"] = other["source_id"]
        row["checksum"] = checksum({k: v for k, v in row.items() if k != "checksum"})
        c.tags.repo.update(tx, "tag_profile_source_links", {"profile_id": p["profile_id"]}, row)
    response = api.get("/api/tags/prediction-profiles/" + p["profile_id"])
    assert response.status_code == 409 and response.json()["error"]["code"] == "SOURCE_BINDING_INVALID"


def test_source_state_does_not_mark_corrupt_projection_valid(projected):
    case, _ = projected
    c, api, *_ = case
    with c.store.write() as tx:
        current = c.tags.sources.active(tx)
        c.tags.repo.update(
            tx,
            "tag_projections",
            {"projection_id": current["projection_id"]},
            {"data_json": "{}", "checksum": checksum({})},
        )
    response = api.get("/api/tags/source-set-state")
    assert response.status_code == 200
    assert response.json()["valid"] is False and response.json()["reason_code"] == "TAG_ARTIFACT_INVALID"


@pytest.mark.parametrize("enabled", [True, False])
def test_bad_optional_source_state_does_not_break_library_capabilities(tagged, enabled):
    c, api, p, *_ = tagged
    with c.store.write() as tx:
        c.tags.repo.update(tx, "tag_source_active", {"singleton": 1}, {"activation_revision": -1})
    c.tags.enabled = enabled
    response = api.get("/api/capabilities")
    assert response.status_code == 200
    caps = response.json()["features"]
    assert caps["library"]["available"] is True
    assert caps["search.tags"]["available"] is False
    assert caps["search.tags"]["reason_code"] == ("SOURCE_SET_INVALID" if enabled else "CAPABILITY_DISABLED")
    assert api.get("/api/assets").status_code == 200
