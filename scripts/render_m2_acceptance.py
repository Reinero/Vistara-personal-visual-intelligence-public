"""Reconcile the M2 acceptance matrix against executed pytest JUnit evidence."""

import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

from scripts.acceptance_evidence import source_snapshot


def verified_cases(root, evidence, current, junit_bytes):
    if evidence.get("format_version") != 1 or not evidence.get("valid") or evidence.get("exit_code") != 0:
        raise ValueError("Missing or failed acceptance receipt; rerun scripts/run_m2_acceptance.py")
    if (
        evidence["source_snapshot"] != current
        or evidence["junit_sha256"] != hashlib.sha256(junit_bytes).hexdigest()
    ):
        raise ValueError("Stale or changed source/JUnit evidence")
    collection = evidence["collection"]
    if collection["deselected"] != 0:
        raise ValueError("Filtered test run cannot certify acceptance")
    expected = []
    for nodeid in collection["nodeids"]:
        file, *names = nodeid.split("::")
        expected.append(
            (".".join([Path(file).with_suffix("").as_posix().replace("/", "."), *names[:-1]]), names[-1])
        )
    cases = root.findall(".//testcase")
    actual = [(c.attrib["classname"], c.attrib["name"]) for c in cases]
    if (
        not cases
        or len(actual) != len(set(actual))
        or len(expected) != len(set(expected))
        or set(actual) != set(expected)
    ):
        raise ValueError("JUnit does not contain the entire collected parameterized suite")
    if any(root.findall(".//" + tag) for tag in ("failure", "error", "skipped")):
        raise ValueError("Failed or skipped tests cannot certify acceptance")
    return cases


def verify_matrix_targets(matrix, cases):
    required = {f"A{i:02}" for i in range(1, 19)} | {"G03", "G04", "G05", "G06", "G15"}
    identities = [item["id"] for item in matrix["items"]]
    if len(identities) != len(set(identities)) or set(identities) != required:
        raise ValueError("Acceptance roster is incomplete or duplicated")
    for item in matrix["items"]:
        if not item["targets"] and item["id"] not in {"G03", "G05", "G15"}:
            raise ValueError("Delivered scope has no test evidence")
        for target in item["targets"]:
            file, name = target.split("::")
            module = Path(file).with_suffix("").as_posix().replace("/", ".")
            count = sum(
                c.attrib["classname"] == module and c.attrib["name"].split("[")[0] == name for c in cases
            )
            minimum = item["minimum_cases"].get(target)
            if type(minimum) is not int or minimum < 1 or count < minimum:
                raise ValueError(f"Missing required parameter coverage: {target}")


def performance_status(current, directory=Path("docs/reports")):
    from scripts.benchmark_m2_d import evaluate_fixture_gate

    evidence = []
    status = "PASS"
    for assets, labels in ((128, 2), (512, 32), (1024, 128)):
        path = directory / f"M2-D-performance-{assets}-{labels}.json"
        try:
            raw = path.read_bytes()
            value = json.loads(raw)
            if (
                value.get("benchmark_schema_version") != 4
                or value.get("source_sha256") != current["sha256"]
                or value.get("assets") != assets
                or value.get("labels_per_model") != labels
            ):
                return "NOT_VERIFIED", []
            if not evaluate_fixture_gate(value):
                status = "FAIL"
            evidence.append({"file": path.name, "sha256": hashlib.sha256(raw).hexdigest()})
        except (OSError, ValueError, KeyError, TypeError):
            return "NOT_VERIFIED", []
    return status, evidence


def main():
    report = Path("docs/reports/M2-D-acceptance-matrix.json")
    matrix = json.loads(report.read_text(encoding="utf-8"))
    try:
        raw = Path(".pytest_cache/m2-d.xml").read_bytes()
        evidence = json.loads(Path(".pytest_cache/m2-d-evidence.json").read_text(encoding="utf-8"))
        cases = verified_cases(ET.fromstring(raw), evidence, source_snapshot(), raw)
        verify_matrix_targets(matrix, cases)
    except (OSError, ValueError, KeyError, ET.ParseError) as exc:
        for item in matrix["items"]:
            item["engineering_status"] = "NOT_VERIFIED" if item["targets"] else "DEFERRED"
            item.pop("evidence", None)
        matrix["pytest"] = {"status": "NOT_VERIFIED", "reason": str(exc)}
        report.write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        Path("docs/reports/M2-D-acceptance-matrix.md").write_text(
            "# M2-D 验收追踪矩阵\n\nNOT_VERIFIED：" + str(exc) + "\n", encoding="utf-8"
        )
        raise SystemExit(str(exc))
    observed = {}
    for case in cases:
        module = case.attrib["classname"]
        name = case.attrib["name"].split("[")[0]
        observed.setdefault((module, name), []).append(case.find("skipped") is None)
    for item in matrix["items"]:
        if not item["targets"]:
            item["engineering_status"] = "DEFERRED"
            item.pop("evidence", None)
            continue
        counts = []
        for target in item["targets"]:
            file, name = target.split("::")
            states = observed.get((Path(file).with_suffix("").as_posix().replace("/", "."), name), [])
            assert states and all(states), (target, states)
            counts.append({"target": target, "executed_cases": len(states), "passed_cases": sum(states)})
        item["engineering_status"] = "PARTIAL" if item["id"] == "G06" else "PASS"
        item["evidence"] = counts
    matrix["provenance"] = {
        "head": evidence["head"],
        "created_at": evidence["created_at"],
        "source_sha256": evidence["source_snapshot"]["sha256"],
        "junit_sha256": evidence["junit_sha256"],
        "collected_tests": len(evidence["collection"]["nodeids"]),
    }
    matrix["pytest"] = {
        "total": len(cases),
        "passed": sum(c.find("skipped") is None for c in cases),
        "skipped": sum(c.find("skipped") is not None for c in cases),
        "command": "uv run --isolated --extra vision --extra tagger python scripts/run_m2_acceptance.py",
    }
    matrix["quality_gates"] = {
        "real_model_precision_recall": "NOT_RUN",
        "real_gpu_latency": "NOT_RUN",
        "real_model_peak_memory": "NOT_RUN",
        "real_http_latency": "NOT_RUN",
        "100000_asset_capacity": "NOT_RUN",
        "provider_governance": "DEFERRED",
        "preference_gain": "DEFERRED",
    }
    performance, measured = performance_status(evidence["source_snapshot"])
    matrix["quality_gates"]["synthetic_capacity_ladder"] = performance
    matrix["synthetic_performance_evidence"] = measured
    report.write_text(json.dumps(matrix, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# M2-D 验收追踪矩阵",
        "",
        "2026-10-23。基线 `fb79cbd`。由 `scripts/render_m2_acceptance.py` 核对完整收集清单、当前源码摘要及JUnit哈希，不凭函数名出现或旧XML标通过。所有PASS仅指自动优先已交付范围的合成工程验证；真实质量/规模Gate见末表。",
        "",
        "| 编号 | 范围 | 状态 | 可复现测试 | 边界 |",
        "|---|---|---|---|---|",
    ]
    for item in matrix["items"]:
        links = []
        for target in item["targets"]:
            file, name = target.split("::")
            links.append(f"[{name}](../../{file})")
        lines.append(
            f"| {item['id']} | {item['title']} | {item['engineering_status']} | {'<br>'.join(links) or '未交付'} | {item['scope_note']} |"
        )
    lines.extend(["", "## 独立 Gate", "", "| Gate | 状态 |", "|---|---|"])
    lines.extend(f"| {name} | {state} |" for name, state in matrix["quality_gates"].items())
    lines.extend(
        [
            "",
            "同一测试可支持多个验收项，不把重复引用累加为新样本量。参数化实际用例分母见[JSON证据](M2-D-acceptance-matrix.json)。G03/G05/G15延期，G06来源限定部分延期；不宣称旧完整M2/provider业务全部完成。",
            "",
            "并发与前端证据沿完整Playwright回归：`tag-governance-review`（纠错回执）、`zz-collections-review`（范围与未知回执）、`zz-m2c-audit`（动态成员/revision/坏规则恢复）、`zz-conditions-review`（迟到响应）、`zz-hybrid-audit`（实际已应用条件），另保留M1键盘/窄屏及封存工具合成回归。最终运行总数见[综合报告](M2-D-acceptance.md)。",
        ]
    )
    Path("docs/reports/M2-D-acceptance-matrix.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(matrix["pytest"])


if __name__ == "__main__":
    main()
