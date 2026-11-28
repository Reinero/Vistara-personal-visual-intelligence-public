"""Capacity harness must not turn partial samples or launcher RSS into a pass."""

import json
import subprocess
import sys
import time

import psutil
import pytest

from scripts.benchmark_manual_scale import distribution, guarded_root, stop_tree, tree_rss_mib


def test_p95_requires_100_samples_and_six_failures_prove_failure():
    assert distribution([1] * 99, 2)["status"] == "NOT_COMPLETED"
    assert distribution([1] * 95 + [3] * 5, 2)["status"] == "PASS"
    failed = distribution([3] * 6, 2)
    assert failed["status"] == "FAIL_P95_EARLY" and not failed["p95_is_full_sample"]
    probe = distribution([1] * 5, 2, requested=5)
    assert probe["status"] == "PREFLIGHT_ONLY" and not probe["p95_is_full_sample"]


def test_worker_refuses_nonfresh_root_and_unknown_marker(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    fresh = tmp_path / "pvi-manual-scale-test"
    fresh.mkdir()
    marker = fresh / "synthetic-scale-marker.json"
    marker.write_text(json.dumps({"synthetic_only": True, "case": "SMOKE"}))
    assert guarded_root(fresh)[0] == fresh
    marker.write_text(json.dumps({"synthetic_only": False, "case": "SMOKE"}))
    with pytest.raises(AssertionError):
        guarded_root(fresh)
    unrelated = tmp_path / "real-library"
    unrelated.mkdir()
    with pytest.raises(AssertionError):
        guarded_root(unrelated)


def test_watchdog_accounts_for_interpreter_and_terminates_owned_tree():
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; data=bytearray(48*1024*1024); time.sleep(60)"]
    )
    owner = psutil.Process(child.pid)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and tree_rss_mib(owner) < 50:
            time.sleep(0.025)
        descendants = owner.children(recursive=True)
        rss = tree_rss_mib(owner)
        assert rss >= 48
        if descendants:  # Windows venv launcher / interpreter split.
            assert rss > owner.memory_info().rss / 1024**2 + 40
        pids = [process.pid for process in [owner, *descendants]]
        stop_tree(owner)
        child.wait(timeout=5)
        assert not any(psutil.pid_exists(pid) for pid in pids)
    finally:
        if child.poll() is None:
            stop_tree(owner)


@pytest.mark.parametrize(
    "case", ["empty", "missing_cursor", "duplicate_page", "truncated", "invented_cursor"]
)
def test_list_page_checks_reject_false_empty_or_repeated_pages(case):
    from scripts.benchmark_manual_scale import validate_list_page

    all_ids = {str(n) for n in range(10)}
    first_ids = {str(n) for n in range(5)}
    page = {"items": [{"album_id": str(n)} for n in range(5)], "next_cursor": "next"}
    previous = None
    if case == "empty":
        page = {"items": [], "next_cursor": None}
    elif case == "missing_cursor":
        page["next_cursor"] = None
    elif case == "duplicate_page":
        previous = first_ids
        page["next_cursor"] = None
    elif case == "truncated":
        page["items"].pop()
    else:
        all_ids = {"0"}
        page = {"items": [{"album_id": "0"}], "next_cursor": "invented"}
    with pytest.raises(AssertionError):
        validate_list_page(page, all_ids, previous_ids=previous)


def test_exact_list_first_and_second_pages_cover_fixture_once():
    from scripts.benchmark_manual_scale import validate_list_page

    all_ids = {str(n) for n in range(10)}
    first = validate_list_page(
        {"items": [{"album_id": str(n)} for n in range(5)], "next_cursor": "next"}, all_ids
    )
    second = validate_list_page(
        {"items": [{"album_id": str(n)} for n in range(5, 10)], "next_cursor": None},
        all_ids,
        previous_ids=first,
    )
    assert first.isdisjoint(second) and first | second == all_ids
    assert validate_list_page({"items": [{"album_id": "only"}], "next_cursor": None}, {"only"}) == {"only"}
