from fastapi.testclient import TestClient
from PIL import Image
from test_annotation_workbench import activate, freeze, group_ready
from test_annotations_api import P, grade, post, prepared
from test_visual_search import add, configured

from services.api.app import create_app
from services.worker.main import run_worker


def test_independent_pair_conflicts_can_be_repaired_one_group_at_a_time(tmp_path):
    c = configured(tmp_path)
    libraries = [add(c, tmp_path / color, color)[0] for color in ("red", "blue", "green", "yellow")]
    try:
        with TestClient(create_app(c, "test")) as api:
            api.headers["Authorization"] = "Bearer test"
            pid = post(
                api,
                P,
                {
                    "name": "独立分组冲突",
                    "source": {"library_ids": [v["library_id"] for v in libraries], "count": 4},
                },
                status=202,
            )["project_id"]
            run_worker(c, once=True)
            base = P + "/" + pid
            initial = api.get(base + "/clusters").json()
            groups = initial["items"]
            parts = [{g["members"][0]["asset_id"] for g in groups[start : start + 2]} for start in (0, 2)]
            pairs = api.get(base + "/cluster-candidates").json()["items"]
            selected = [next(p for p in pairs if {p["asset_low"], p["asset_high"]} == part) for part in parts]
            for pair in selected:
                post(
                    api,
                    base + f"/cluster-candidates/{pair['pair_id']}/review",
                    {"expected_pair_revision": 0, "decision": "SAME"},
                )
            for start in (0, 2):
                current = api.get(base + "/clusters").json()
                post(
                    api,
                    base + "/clusters/revise",
                    {
                        "expected_cluster_revision": current["cluster_revision"],
                        "operation": "MERGE",
                        "group_ids": [g["group_id"] for g in groups[start : start + 2]],
                    },
                )
            # Human correction creates two independent, real conflicts. Repair must
            # not require temporarily falsifying either DIFFERENT decision.
            for pair in selected:
                post(
                    api,
                    base + f"/cluster-candidates/{pair['pair_id']}/review",
                    {"expected_pair_revision": 1, "decision": "DIFFERENT"},
                )
            current = api.get(base + "/clusters").json()
            assert current["stats"]["conflicts"] == 2
            left, right = current["items"]
            moving = left["members"][0]["asset_id"]
            target = right["members"][0]["asset_id"]
            cross_pair = next(p for p in pairs if {p["asset_low"], p["asset_high"]} == {moving, target})
            post(
                api,
                base + f"/cluster-candidates/{cross_pair['pair_id']}/review",
                {"expected_pair_revision": 0, "decision": "DIFFERENT"},
            )
            current = api.get(base + "/clusters").json()
            # Resolving one old conflict must not permit introducing a different
            # conflict, even when the aggregate conflict count does not increase.
            post(
                api,
                base + "/clusters/revise",
                {
                    "expected_cluster_revision": current["cluster_revision"],
                    "operation": "MOVE",
                    "asset_ids": [moving],
                    "target_group_id": right["group_id"],
                },
                status=409,
            )
            for remaining in (1, 0):
                group = next(g for g in current["items"] if len(g["members"]) == 2)
                current = post(
                    api,
                    base + "/clusters/revise",
                    {
                        "expected_cluster_revision": current["cluster_revision"],
                        "operation": "SPLIT",
                        "group_id": group["group_id"],
                        "partitions": [[a["asset_id"]] for a in group["members"]],
                    },
                )
                assert current["stats"]["conflicts"] == remaining
            history = api.get(base + "/clusters/history").json()["items"]
            assert (
                len(next(v for v in history if v["cluster_version"] == initial["cluster_version"])["groups"])
                == 4
            )
    finally:
        c.store.engine.dispose()


def test_group_review_reversal_never_rewrites_or_revives_frozen_snapshot(tmp_path):
    c = configured(tmp_path)
    source = tmp_path / "pictures"
    source.mkdir()
    Image.new("RGB", (32, 32), "blue").save(source / "blue.png")
    try:
        with TestClient(create_app(c, "test")) as api:
            api.headers["Authorization"] = "Bearer test"
            pid, _, item, _ = prepared(c, api, source)
            base = P + "/" + pid
            post(api, base + f"/items/{item['item_id']}/judgments", grade(0), status=201)
            activate(api, pid)
            group_ready(c, api, pid)
            snapshot = freeze(api, pid)
            sid = snapshot["snapshot_id"]
            with c.store.read() as tx:
                original_row, original_manifest = c.evaluation.snapshot_data(tx, pid, sid)
            for reviewed in (False, True):
                group = api.get(base + "/clusters").json()["items"][0]
                asset = group["members"][0]
                post(
                    api,
                    base + f"/assets/{asset['asset_id']}/review",
                    {
                        "expected_review_revision": asset["review_revision"],
                        "reviewed": reviewed,
                    },
                )
                assert api.get(base + f"/snapshots/{sid}").json()["validity"] == "STALE"
            current = api.get(base + "/clusters").json()
            post(api, base + "/clusters/confirm", {"expected_cluster_revision": current["cluster_revision"]})
            assert api.get(base + f"/snapshots/{sid}").json()["validity"] == "STALE"
            with c.store.read() as tx:
                row, manifest = c.evaluation.snapshot_data(tx, pid, sid)
                assert row == original_row
                assert manifest == original_manifest
            replacement = freeze(api, pid)
            assert replacement["snapshot_id"] != sid
            assert replacement["validity"] == "CURRENT"
    finally:
        c.store.engine.dispose()
