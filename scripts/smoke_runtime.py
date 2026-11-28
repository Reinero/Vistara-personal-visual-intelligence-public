"""Exercise the real CLI supervisor, hidden worker and authenticated HTTP API."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from PIL import Image


def main():
    base = Path(tempfile.mkdtemp(prefix="pvi-runtime-smoke-"))
    source, data = base / "source", base / "data"
    source.mkdir()
    Image.new("RGB", (60, 80), "blue").save(source / "test.png")
    (source / "video.mp4").write_bytes(b"unsupported")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    config = base / "local.toml"
    config.write_text(
        f"config_version=1\ndata_dir={json.dumps(data.as_posix())}\n[api]\nport={port}\n", encoding="utf-8"
    )
    command = [sys.executable, "-m", "services.cli.main"]
    subprocess.run([*command, "init", "--config", str(config)], capture_output=True, check=True)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = None
    saved = None
    results = {}
    try:
        for attempt in range(2):
            process = subprocess.Popen(
                [*command, "start", "--config", str(config)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
            deadline = time.time() + 20
            while time.time() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(process.stderr.read().decode(errors="replace"))
                try:
                    if httpx.get(url + "/api/health", trust_env=False).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
            else:
                raise RuntimeError("Startup timeout")
            session = json.loads((data / "runtime" / "session.json").read_text(encoding="utf-8"))
            with httpx.Client(
                base_url=url,
                trust_env=False,
                headers={"Authorization": f"Bearer {session['token']}"},
                timeout=10,
            ) as api:
                body = {"root": str(source), "display_name": "Runtime test"}
                registered = api.post(
                    "/api/libraries", json=body, headers={"Idempotency-Key": "same-across-restart"}
                )
                assert registered.status_code == 201, registered.text
                if saved:
                    assert registered.json() == saved
                    results["idempotency_survives_token_rotation"] = True
                else:
                    saved = registered.json()
                    task = api.post(
                        "/api/libraries/scan",
                        json={"library_id": saved["library_id"]},
                        headers={"Idempotency-Key": "scan"},
                    )
                    assert task.status_code == 202, task.text
                    job_id = task.json()["job_id"]
                    for _ in range(80):
                        job = api.get(f"/api/jobs/{job_id}").json()
                        if job["state"] in {"SUCCEEDED", "PARTIAL", "FAILED"}:
                            break
                        time.sleep(0.25)
                    assert job["state"] == "SUCCEEDED", job
                    assert job["checkpoint"]["succeeded"] == 1
                    assert job["checkpoint"]["skipped"] == 1
                    assert api.get("/api/capabilities").json()["worker_online"]
                    assert api.get("/").status_code == 200
                    results["cli_start_worker_scan_and_ui"] = True
            subprocess.run(
                [*command, "stop", "--config", str(config)], capture_output=True, check=True, timeout=50
            )
            process.wait(timeout=10)
            assert process.returncode == 0
            process = None
        results["graceful_stop"] = True
        results["status"] = "PASS"
        Path("docs/reports/M1-runtime-smoke.json").write_text(
            json.dumps(results, indent=2) + "\n", encoding="utf-8"
        )
        print(json.dumps(results))
    finally:
        if process and process.poll() is None:
            (data / "runtime" / "stop.request").touch()
            try:
                process.wait(timeout=35)
            except subprocess.TimeoutExpired:
                process.terminate()


if __name__ == "__main__":
    main()
