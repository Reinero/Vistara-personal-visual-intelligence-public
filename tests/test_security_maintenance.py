import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from datetime import date
from types import SimpleNamespace

import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.vision.adapters import transformers_encoder as encoder
from scripts.ci.security_scan import assess, wheel_identity


@pytest.mark.parametrize("kind", ["siglip", "chinese-clip"])
def test_model_input_boundary(tmp_path, monkeypatch, kind):
    weights = "pytorch_model.bin" if kind == "chinese-clip" else "model.safetensors"
    files = {name: hashlib.sha256(b"fixture").hexdigest() for name in encoder.APPROVED_FILES[kind]}
    for name in files:
        (tmp_path / name).write_bytes(b"fixture")
    manifest = tmp_path / "pvi-model.json"
    manifest.write_text(json.dumps({"kind": kind, "files": files}))
    with pytest.raises(PVIError):
        encoder.approved_manifest(tmp_path)
    monkeypatch.setitem(encoder.APPROVED_FILES, kind, files)
    extra = tmp_path / "extra"
    extra.mkdir()
    with pytest.raises(PVIError):
        encoder.approved_manifest(tmp_path)
    extra.rmdir()
    checked = encoder.approved_manifest(tmp_path)
    for name in ("config.json", weights):
        (tmp_path / name).write_bytes(b"changed")
        with pytest.raises(PVIError), encoder.verified_inputs(tmp_path, checked):
            pytest.fail("Changed file reached loader")
        (tmp_path / name).write_bytes(b"fixture")
    calls = []

    def load(path, **kwargs):
        calls.append(path)
        assert path != tmp_path and kwargs["local_files_only"] and not kwargs["trust_remote_code"]
        (tmp_path / weights).write_bytes(b"changed")
        assert (path / weights).read_bytes() == b"fixture"
        if "weights_only" in kwargs:
            assert kwargs["weights_only"] and kwargs["use_safetensors"] == (kind == "siglip")
        assert len(calls) == 2
        raise RuntimeError("mock loader stopped")

    def processor(path, **kwargs):
        assert kwargs["local_files_only"] and not kwargs["trust_remote_code"]
        calls.append(path)
        (tmp_path / weights).write_bytes(b"changed")

    model = SimpleNamespace(from_pretrained=load)
    prep = SimpleNamespace(from_pretrained=processor)
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(set_num_threads=lambda n: None))
    monkeypatch.setitem(sys.modules, "transformers", SimpleNamespace(
        ChineseCLIPModel=model, ChineseCLIPProcessor=prep, SiglipModel=model, SiglipProcessor=prep))
    with pytest.raises(RuntimeError, match="mock loader stopped"):
        encoder.TransformersEncoder(str(tmp_path))
    assert calls[0] == calls[1] and not calls[0].exists()


def test_wheel_digest_and_cuda():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("torch.dist-info/METADATA", "Name: torch\nVersion: 2.7.1+cu128\n")
    raw = data.getvalue()
    assert wheel_identity(io.BytesIO(raw), hashlib.sha256(raw).hexdigest()) == ("torch", "2.7.1+cu128")
    with pytest.raises(ValueError):
        wheel_identity(io.BytesIO(raw), "0" * 64)


def test_interrupted_encoder_reclaims_only_abandoned_stages(tmp_path):
    child = """
import os, sys
from pathlib import Path
from tempfile import TemporaryDirectory
with TemporaryDirectory(prefix=f'pvi-encoder-v1-{os.getpid()}-', dir=sys.argv[1]) as name:
    root = Path(name)
    (root / '.vistara-stage').touch()
    (root / 'pytorch_model.bin').write_bytes(b'interrupted')
    os._exit(17)
"""
    assert subprocess.run([sys.executable, "-c", child, str(tmp_path)]).returncode == 17
    dead, = tmp_path.iterdir()
    protected = [
        tmp_path / f"pvi-encoder-v1-{os.getpid()}-12345678",
        tmp_path / "pvi-encoder-v1-99999999-12345678",
        tmp_path / "pvi-encoder-v1-99999999-abcdefgh",
    ]
    for folder in protected:
        folder.mkdir()
        (folder / "config.json").touch()
    (protected[0] / ".vistara-stage").touch()
    (protected[1] / ".vistara-stage").touch()
    (protected[1] / "unrelated").touch()
    encoder._reclaim_staging(tmp_path)
    assert not dead.exists()
    assert all((folder / "config.json").exists() for folder in protected)


@pytest.mark.skipif(os.name != "nt", reason="Windows interpreter bootstrap")
def test_people_decoder_uses_host_packages(tmp_path):
    from services.worker.people_scan import people_command

    command, env = people_command(sys.executable, tmp_path, "detect")
    command[command.index("pvi_core.people.infer") - 1] = str(tmp_path)
    command[command.index("pvi_core.people.infer")] = "probe"
    (tmp_path / "probe.py").write_text("import PIL, filelock; print(PIL.__file__, filelock.__file__)")
    import filelock
    import PIL

    result = subprocess.run(command, cwd=tmp_path, env=env, input=b"1", capture_output=True, check=True)
    assert result.stdout.decode().strip() == f"{PIL.__file__} {filelock.__file__}"


@pytest.mark.skipif(os.name != "nt", reason="Windows interpreter bootstrap")
@pytest.mark.parametrize("missing", ["PIL", "filelock"])
def test_people_missing_host_package_never_imports_legacy_copy(tmp_path, missing):
    from services.worker.people_scan import people_command

    command, env = people_command(sys.executable, tmp_path, "detect")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / (missing + ".py")).write_text("open('fallback', 'w').close()")
    env["PYTHONPATH"] = str(legacy)
    host = tmp_path / "host"
    host.mkdir()
    if missing == "PIL":
        (host / "filelock.py").write_text("__version__='4.5.1'")
    command[4:6] = [str(host), str(legacy)]
    result = subprocess.run(command, cwd=tmp_path, env=env, input=b"1", capture_output=True)
    assert result.returncode != 0 and not (tmp_path / "fallback").exists()
    assert json.loads((tmp_path / "failure.json").read_bytes())["code"] == "PEOPLE_HOST_PACKAGES"


def test_expiration_and_version_change():
    entry = dict(platform="Windows", reason="Unix", reachability="excluded", mitigation="target check",
                 until="2027-01-15")
    policy = dict(known=["a/1", "b/1"], accepted={"a/1": entry})
    result = assess({"a/1", "a/2", "b/1"}, policy, date(2027, 1, 15))
    assert result["expired"] == ["a/1"] and result["new"] == ["a/2"] and result["open"] == ["b/1"]
    assert assess({"a/1"}, policy, date(2027, 1, 14))["accepted"] == ["a/1"]

@pytest.mark.parametrize("status,expected", [(129, "API/network"), (130, "configuration"), (127, "scanner")])
def test_gate_preserves_failures(tmp_path, monkeypatch, status, expected):
    from scripts.ci import security_scan as scan

    def fail(command, **kwargs):
        kwargs["stdout"].write(b"error details")
        return SimpleNamespace(returncode=status)

    monkeypatch.setattr(scan, "inventory", lambda *args: None)
    monkeypatch.setattr(scan.subprocess, "run", fail)
    output = tmp_path / "reports"
    assert scan.run("scanner", output) == 2
    report = json.loads((output / "assessment.json").read_text())
    assert report["errors"]["locks"] == expected
    assert (output / "locks.log").read_bytes() == b"error details"


def test_missing_wheel_evidence_blocks_gate(tmp_path, monkeypatch):
    from scripts.ci import security_scan as scan

    def incomplete(*args):
        raise ValueError("digest mismatch")

    monkeypatch.setattr(scan, "inventory", incomplete)
    monkeypatch.setattr(scan.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    output = tmp_path / "reports"
    assert scan.run("scanner", output) == 2
    report = json.loads((output / "assessment.json").read_text())
    assert "digest mismatch" in report["errors"]["inventory"]
    assert "incomplete scan" in report["errors"]["locks"]


@pytest.mark.parametrize("outcome,exit_code", [
    ("clean", 0), ("accepted", 0), ("expired", 1), ("open", 1), ("new", 1),
    ("incomplete", 2), ("changed", 2), ("malformed", 2),
])
def test_release_gate_retains_raw_output_and_fails_closed(tmp_path, monkeypatch, outcome, exit_code):
    from pathlib import Path

    from scripts.ci import security_scan as scan

    monkeypatch.chdir(tmp_path)
    Path("context").write_bytes(b"reviewed")
    policy = {"known": ["npm/sample/1/GHSA-test"], "accepted": {},
              "package_counts": dict.fromkeys(scan.LOCKS, 1),
              "reviewed_files": {"context": hashlib.sha256(b"reviewed").hexdigest()}}
    if outcome == "new":
        policy["known"] = []
    elif outcome != "open":
        policy["accepted"]["npm/sample/1/GHSA-test"] = dict(
            platform="fixture", reachability="excluded", reason="fixture", mitigation="guard",
            until="2000-01-01" if outcome == "expired" else "2099-01-01",
        )
    if outcome == "changed":
        Path("context").write_bytes(b"changed")
    monkeypatch.setattr(scan, "POLICY", Path("policy.json"))
    scan.POLICY.write_text(json.dumps(policy))

    def inventory(folder, installed):
        for kind in ("upstream", "version"):
            (folder / kind).mkdir()
            (folder / kind / "requirements.txt").write_text("sample==1\n")

    def execute(cmd, stdout, **kwargs):
        for arg in cmd:
            if arg.startswith("--output-file="):
                dest = Path(arg.split("=", 1)[1])
            if arg.startswith("--lockfile=") and not (outcome == "incomplete" and "Cargo" in arg):
                stdout.write(f"Scanned {arg[11:]} file and found 1 packages\n".encode())
        hit = {"package": {"name": "sample", "ecosystem": "npm", "version": "1"},
               "vulnerabilities": [{"id": "GHSA-test"}]}
        raw = {"results": [] if outcome == "clean" else [{"packages": [hit]}]}
        dest.write_text("{" if outcome == "malformed" else json.dumps(raw))
        return SimpleNamespace(returncode=int(outcome != "clean"))

    monkeypatch.setattr(scan, "inventory", inventory)
    monkeypatch.setattr(scan.subprocess, "run", execute)
    output = tmp_path / "reports"
    assert scan.run("scanner", output) == exit_code
    result = json.loads((output / "assessment.json").read_text())
    assert len(result["exit_codes"]) == 3
    if outcome == "accepted":
        assert result["accepted"] == policy["known"]
        assert set(result["exit_codes"].values()) == {1}
        assert "GHSA-test" in (output / "osv-results.json").read_text()
    if exit_code == 2:
        assert result["errors"]
