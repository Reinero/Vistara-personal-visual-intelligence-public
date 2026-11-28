"""Local test provenance: source snapshot and complete pytest collection (not a signed attestation)."""

import hashlib
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def source_snapshot(root=ROOT):
    paths = []
    for folder in ("pvi_core", "services", "migrations", "tests", "scripts"):
        paths.extend((root / folder).rglob("*.py"))
    paths += [
        root / "pyproject.toml",
        root / "uv.lock",
        root / "docs/modules/tagging/Automated_Tagging_Contract.md",
        root / "docs/modules/engineering/Engineering_Contracts.md",
    ]
    files = {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(set(paths))
        if p.is_file()
    }
    matrix_path = root / "docs/reports/M2-D-acceptance-matrix.json"
    matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
    contract = [
        {key: item[key] for key in ("id", "title", "targets", "scope_note", "minimum_cases")}
        for item in matrix["items"]
    ]
    raw = json.dumps(
        {"files": files, "matrix_contract": contract}, sort_keys=True, ensure_ascii=False
    ).encode()
    return {"sha256": hashlib.sha256(raw).hexdigest(), "files": files, "matrix_contract": contract}


_deselected = 0


def pytest_deselected(items):
    global _deselected
    _deselected += len(items)


def pytest_collection_finish(session):
    destination = os.environ.get("PVI_ACCEPTANCE_COLLECTION")
    if destination:
        Path(destination).write_text(
            json.dumps(
                {"nodeids": [item.nodeid for item in session.items], "deselected": _deselected},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
