import hashlib
import xml.etree.ElementTree as ET
from copy import deepcopy

import pytest

from scripts.render_m2_acceptance import verified_cases


def sample():
    raw = b'<testsuites><testsuite><testcase classname="tests.test_sample" name="test_modes[a]"/><testcase classname="tests.test_sample" name="test_modes[b]"/></testsuite></testsuites>'
    current = {"sha256": "synthetic-current"}
    evidence = {
        "format_version": 1,
        "valid": True,
        "exit_code": 0,
        "source_snapshot": current,
        "junit_sha256": hashlib.sha256(raw).hexdigest(),
        "collection": {
            "nodeids": ["tests/test_sample.py::test_modes[a]", "tests/test_sample.py::test_modes[b]"],
            "deselected": 0,
        },
    }
    return raw, evidence, current


def test_complete_parameterized_evidence_is_required():
    raw, evidence, current = sample()
    assert len(verified_cases(ET.fromstring(raw), evidence, current, raw)) == 2
    truncated = raw.replace(b'<testcase classname="tests.test_sample" name="test_modes[b]"/>', b"")
    evidence["junit_sha256"] = hashlib.sha256(truncated).hexdigest()
    with pytest.raises(ValueError, match="entire collected"):
        verified_cases(ET.fromstring(truncated), evidence, current, truncated)


@pytest.mark.parametrize(
    "change",
    [
        lambda e: e.update(valid=False),
        lambda e: e.update(exit_code=1),
        lambda e: e.update(source_snapshot={"sha256": "old-source"}),
        lambda e: e.update(junit_sha256="old-xml"),
        lambda e: e["collection"].update(deselected=1),
        lambda e: e["collection"]["nodeids"].append(e["collection"]["nodeids"][0]),
    ],
)
def test_failed_stale_filtered_or_duplicate_evidence_rejected(change):
    raw, evidence, current = sample()
    evidence = deepcopy(evidence)
    change(evidence)
    with pytest.raises(ValueError):
        verified_cases(ET.fromstring(raw), evidence, current, raw)


@pytest.mark.parametrize("result", ["failure", "error", "skipped"])
def test_nonpass_case_is_never_converted_to_acceptance(result):
    raw, evidence, current = sample()
    raw = raw.replace(b'name="test_modes[b]"/>', f'name="test_modes[b]"><{result}/></testcase>'.encode())
    evidence["junit_sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ValueError):
        verified_cases(ET.fromstring(raw), evidence, current, raw)


def test_known_module_matrix_cannot_shrink_to_one_passing_parameter():
    from scripts.render_m2_acceptance import verify_matrix_targets

    raw, _, _ = sample()
    items = [
        {
            "id": key,
            "targets": ["tests/test_sample.py::test_modes"],
            "minimum_cases": {"tests/test_sample.py::test_modes": 2},
        }
        for key in [*[f"A{i:02}" for i in range(1, 19)], "G03", "G04", "G05", "G06", "G15"]
    ]
    cases = ET.fromstring(raw).findall(".//testcase")
    verify_matrix_targets({"items": items}, cases)
    with pytest.raises(ValueError, match="parameter coverage"):
        verify_matrix_targets({"items": items}, cases[:1])
    with pytest.raises(ValueError, match="roster"):
        verify_matrix_targets({"items": items[:-1]}, cases)


def test_render_failure_clears_previously_passed_matrix(tmp_path, monkeypatch):
    import json

    import scripts.render_m2_acceptance as renderer

    raw, evidence, current = sample()
    folder = tmp_path / "docs/reports"
    folder.mkdir(parents=True)
    cache = tmp_path / ".pytest_cache"
    cache.mkdir()
    matrix = {
        "items": [
            {
                "id": "A01",
                "targets": ["tests/test_sample.py::test_modes"],
                "engineering_status": "PASS",
                "evidence": [{"passed_cases": 2}],
            }
        ]
    }
    (folder / "M2-D-acceptance-matrix.json").write_text(json.dumps(matrix))
    (cache / "m2-d.xml").write_bytes(raw)
    evidence["source_snapshot"] = {"sha256": "stale"}
    (cache / "m2-d-evidence.json").write_text(json.dumps(evidence))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(renderer, "source_snapshot", lambda: current)
    with pytest.raises(SystemExit):
        renderer.main()
    result = json.loads((folder / "M2-D-acceptance-matrix.json").read_text())
    assert result["items"][0]["engineering_status"] == "NOT_VERIFIED"
    assert "evidence" not in result["items"][0]
    assert "NOT_VERIFIED" in (folder / "M2-D-acceptance-matrix.md").read_text(encoding="utf-8")


def test_performance_evidence_must_match_source_and_recompute_gate(tmp_path):
    import json

    from test_m2_performance_audit import measured_report

    from scripts.render_m2_acceptance import performance_status

    for assets, labels in ((128, 2), (512, 32), (1024, 128)):
        report = measured_report() | {
            "benchmark_schema_version": 4,
            "source_sha256": "current",
            "assets": assets,
            "labels_per_model": labels,
            "within_3s_for_this_fixture_only": True,
        }
        (tmp_path / f"M2-D-performance-{assets}-{labels}.json").write_text(json.dumps(report))
    assert performance_status({"sha256": "current"}, tmp_path)[0] == "PASS"
    assert performance_status({"sha256": "changed"}, tmp_path)[0] == "NOT_VERIFIED"
    path = tmp_path / "M2-D-performance-1024-128.json"
    report = json.loads(path.read_text())
    report["worker_errors"] = ["failure"]
    path.write_text(json.dumps(report))
    assert performance_status({"sha256": "current"}, tmp_path)[0] == "FAIL"
