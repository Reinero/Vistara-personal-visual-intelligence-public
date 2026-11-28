"""Differential replay and worst-case AVL depth, independent of production order logic."""

import hashlib
import math
import random

import pytest

from pvi_core.kernel.manual_albums import replay
from pvi_core.kernel.manual_order import MAX_ORDINAL, ManualOrder
from pvi_core.kernel.tag_types import canonical, checksum
from pvi_core.kernel.types import PVIError


def row(event):
    return event | {"data_json": canonical(event), "checksum": checksum(event)}


@pytest.mark.parametrize("seed", range(8))
def test_mixed_history_matches_naive_reference_at_many_prefixes(seed):
    rng = random.Random(seed)
    rows, expected, counts = [], {}, []
    state, name = "ACTIVE", "initial"
    moves = 0

    def record(kind, extra, version=1):
        event = {
            "format_version": version,
            "event_id": f"event-{len(rows) + 1}",
            "album_id": "album",
            "revision": len(rows) + 1,
            "previous_event_id": rows[-1]["event_id"] if rows else None,
            "kind": kind,
            "created_at": "2026-11-01T00:00:00+00:00",
        } | extra
        rows.append(row(event))
        return event

    record("CREATE", {"name": name})
    counts.append(0)
    universe = [f"asset-{n}" for n in range(48)]
    for step in range(800):
        if state == "ARCHIVED":
            record("RESTORE", {"old_state": "ARCHIVED", "new_state": "ACTIVE"})
            state = "ACTIVE"
        else:
            action = rng.choice(["ADD", "ADD", "REMOVE", "MOVE", "MOVE", "MOVE", "RENAME", "ARCHIVE"])
            if action == "ADD" and len(expected) < len(universe):
                asset = rng.choice([a for a in universe if a not in expected])
                ordinal = max((m["ordinal"] for m in expected.values()), default=-1) + 1
                sha = hashlib.sha256(asset.encode()).hexdigest()
                event = record(
                    "ADD",
                    {
                        "asset_id": asset,
                        "sha256": sha,
                        "old_ordinal": None,
                        "new_ordinal": ordinal,
                        "member_batch_id": "batch",
                        "attempt_id": "attempt",
                    },
                )
                expected[asset] = {
                    "asset_id": asset,
                    "sha256": sha,
                    "ordinal": ordinal,
                    "last_event_id": event["event_id"],
                }
            elif action == "REMOVE" and expected:
                asset = rng.choice(list(expected))
                member = expected.pop(asset)
                record(
                    "REMOVE",
                    {
                        "asset_id": asset,
                        "sha256": member["sha256"],
                        "old_ordinal": member["ordinal"],
                        "new_ordinal": None,
                        "member_batch_id": "batch",
                        "attempt_id": "attempt",
                    },
                )
            elif action == "MOVE" and len(expected) > 1:
                before = sorted(expected, key=lambda a: expected[a]["ordinal"])
                moving, target = rng.choice(before), rng.choice(before + [None])
                if moving == target:
                    continue
                after = [a for a in before if a != moving]
                after.insert(len(after) if target is None else after.index(target), moving)
                if after == before:
                    continue
                moves += 1
                if moves % 7 == 0:
                    event = record(
                        "MOVE",
                        {
                            "before": [{"asset_id": a, "ordinal": expected[a]["ordinal"]} for a in before],
                            "after": [{"asset_id": a, "ordinal": n} for n, a in enumerate(after)],
                        },
                    )
                else:
                    event = record(
                        "MOVE",
                        {
                            "action": "MOVE",
                            "asset_id": moving,
                            "before_asset_id": target,
                            "old_ordinal": expected[moving]["ordinal"],
                            "old_target_ordinal": expected[target]["ordinal"] if target is not None else None,
                        },
                        2,
                    )
                for ordinal, asset in enumerate(after):
                    expected[asset].update(ordinal=ordinal, last_event_id=event["event_id"])
            elif action == "RENAME":
                new_name = f"name-{step}"
                record("RENAME", {"old_name": name, "new_name": new_name})
                name = new_name
            elif action == "ARCHIVE":
                record("ARCHIVE", {"old_state": "ACTIVE", "new_state": "ARCHIVED"})
                state = "ARCHIVED"
            else:
                continue
        counts.append(len(expected))
        if step % 31 == 0:
            actual = replay(rows)
            assert actual["members"] == expected
            assert actual["member_counts"] == counts
            assert actual["album"]["name"] == name and actual["album"]["state"] == state
    assert replay(rows)["members"] == expected
    assert moves > 25


def assert_balanced(order):
    seen = set()

    def visit(node, parent):
        if node is None:
            return 0, 0
        assert node.parent is parent and node.asset_id not in seen
        assert order.nodes[node.asset_id] is node
        seen.add(node.asset_id)
        left_size, left_height = visit(node.left, node)
        right_size, right_height = visit(node.right, node)
        assert abs(left_height - right_height) <= 1
        assert node.size == left_size + right_size + 1
        assert node.height == max(left_height, right_height) + 1
        return node.size, node.height

    size, height = visit(order.root, None)
    assert size == len(order.nodes)
    assert height <= 2 * math.ceil(math.log2(size + 1)) if size else height == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_sorted_identifiers_and_arbitrary_moves_keep_deterministic_logarithmic_depth(reverse):
    order = ManualOrder()
    ids = [f"asset-{n:05d}" for n in range(10000)]
    if reverse:
        ids.reverse()
    expected = []
    for ordinal, asset in enumerate(ids):
        order.append(asset, ordinal)
        expected.append(asset)
    assert_balanced(order)
    for asset in ids[::3]:
        order.remove(asset, order.ordinal(asset))
        expected.remove(asset)
    assert_balanced(order)
    for asset in ids[::3]:
        order.append(asset, order.maximum() + 1)
        expected.append(asset)
    rng = random.Random(431 if reverse else 430)
    for iteration in range(1000):
        moving, target = rng.choice(expected), rng.choice(expected + [None])
        if moving == target:
            continue
        after = [asset for asset in expected if asset != moving]
        after.insert(len(after) if target is None else after.index(target), moving)
        if after == expected:
            continue
        order.move(moving, target, order.ordinal(moving), order.ordinal(target) if target else None)
        expected = after
        assert order.root.height <= 2 * math.ceil(math.log2(len(order) + 1))
        if iteration % 100 == 0:
            assert list(order.items()) == list(zip(expected, range(len(expected))))
            assert_balanced(order)
    assert list(order.items()) == list(zip(expected, range(len(expected))))
    assert_balanced(order)


def test_sparse_overflow_normalize_and_empty_reuse():
    order = ManualOrder()
    order.append("a", 0)
    order.append("b", 1)
    # A valid sparse parent state at the integer boundary, without constructing
    # 2**63 historical ADD events. This is only an in-memory structure fixture.
    order.nodes["a"].ordinal = MAX_ORDINAL - 1
    order.nodes["b"].ordinal = MAX_ORDINAL
    with pytest.raises(PVIError):
        order.append("overflow", MAX_ORDINAL + 1)
    order.normalize()
    assert list(order.items()) == [("a", 0), ("b", 1)]
    with pytest.raises(PVIError):
        order.normalize()
    order.remove("a", 0)
    order.append("c", 2)
    order.move("c", "b", 2, 1)
    assert list(order.items()) == [("c", 0), ("b", 1)]
    order.remove("c", 0)
    order.remove("b", 1)
    order.append("again", 0)
    assert list(order.items()) == [("again", 0)]
    assert_balanced(order)
