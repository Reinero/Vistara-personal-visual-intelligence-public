"""Run the complete synthetic backend suite and bind its evidence to current sources."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

from scripts.acceptance_evidence import ROOT, source_snapshot


def main():
    cache = ROOT / ".pytest_cache"
    cache.mkdir(exist_ok=True)
    receipt = cache / "m2-d-evidence.json"
    collected = cache / "m2-d-collected.json"
    xml = cache / "m2-d.xml"
    receipt.unlink(missing_ok=True)
    collected.unlink(missing_ok=True)
    before = source_snapshot()
    command = [
        sys.executable,
        "-m",
        "pytest",
        "tests",
        "-p",
        "scripts.acceptance_evidence",
        f"--junitxml={xml}",
    ]
    env = {**os.environ, "PVI_ACCEPTANCE_COLLECTION": str(collected), "PYTEST_ADDOPTS": ""}
    # No -k/-m/path filter is accepted by this runner.
    run = subprocess.run(command, cwd=ROOT, env=env)
    after = source_snapshot()
    collection = (
        json.loads(collected.read_text(encoding="utf-8"))
        if collected.exists()
        else {"nodeids": [], "deselected": -1}
    )
    valid = (
        run.returncode == 0
        and before == after
        and collection["deselected"] == 0
        and bool(collection["nodeids"])
    )
    evidence = {
        "format_version": 1,
        "valid": valid,
        "exit_code": run.returncode,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "source_snapshot": before,
        "collection": collection,
        "junit_sha256": hashlib.sha256(xml.read_bytes()).hexdigest() if xml.exists() else None,
        "command": command[1:],
    }
    receipt.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not valid:
        raise SystemExit("Acceptance evidence is incomplete or sources changed during testing")
    print("Acceptance receipt saved; render the matrix without changing code.")


if __name__ == "__main__":
    main()
