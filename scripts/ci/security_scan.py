"""VSM-001. Keep raw OSV status separate from release decisions."""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from datetime import date, datetime, timezone
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import unquote, urlparse

LOCKS = ["uv.lock", "apps/client/package-lock.json", "prototype/tauri/Cargo.lock"]
POLICY = Path("scripts/ci/security_policy.json")


def normalize(name):
    return re.sub("[-_.]+", "-", name).lower()


def wheel_identity(stream, digest):
    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
        raise ValueError("wheel digest mismatch")
    with zipfile.ZipFile(stream) as wheel:
        meta, = [i for i in wheel.infolist() if i.filename.endswith(".dist-info/METADATA")]
        if meta.file_size > 4_000_000:
            raise ValueError("unexpected metadata size")
        headers = BytesParser().parsebytes(wheel.read(meta))
        return normalize(headers["Name"]), headers["Version"]


def inventory(folder, installed=None):
    lock = Path("configs/pixai-windows.lock")
    values = {}
    if installed:
        from importlib.metadata import distributions
        receipt = json.loads((installed / "ready.json").read_bytes())
        if receipt["lock_sha256"] != hashlib.sha256(lock.read_bytes()).hexdigest():
            raise ValueError("different installed lock")
        records = {normalize(r.name): r for r in distributions(path=[str(installed / "runtime/Lib/site-packages")])}
    for line in lock.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, spec = line.split(" @ ")
        url, digest = spec.split(" --hash=sha256:")
        if urlparse(url).netloc not in {"files.pythonhosted.org", "download-r2.pytorch.org"} or not url.startswith("https://"):
            raise ValueError("unexpected wheel URL")
        if installed:
            record = records[normalize(name)]
            if unquote(json.loads(record.read_text("direct_url.json"))["url"]) != unquote(url):
                raise ValueError("wheel origin mismatch")
            package, version = normalize(record.name), record.version
        else:
            with tempfile.TemporaryFile() as stream, urllib.request.urlopen(url, timeout=120) as response:
                while chunk := response.read(1024 * 1024):
                    stream.write(chunk)
                stream.seek(0)
                package, version = wheel_identity(stream, digest)
        if (package != normalize(name) or package in values or not re.fullmatch(r"[a-z0-9.-]+", package)
                or not re.fullmatch(r"[a-zA-Z0-9.+_-]+", version)
                or version != unquote(url.split("/")[-1]).split("-")[1]):
            raise ValueError("wheel identity mismatch")
        values[package] = {"version": version, "sha256": digest, "upstream": version.split("+")[0]}
    if not {"torch", "torchvision", "transformers"} <= values.keys() or (installed and set(records) != values.keys()):
        raise ValueError("incomplete PixAI inventory")
    (folder / "inventory.json").write_text(json.dumps(values, indent=2))
    for field in ("version", "upstream"):
        target = folder / field / "requirements.txt"
        target.parent.mkdir(exist_ok=True)
        target.write_text("".join(f"{n}=={v[field]}\n" for n, v in values.items()))


def findings(data):
    return {"/".join([p["package"]["ecosystem"], p["package"]["name"], p["package"]["version"], v["id"]])
            for s in data["results"] for p in s["packages"] for v in p["vulnerabilities"]}


def verify_review_scope(policy):
    """Changes to the reviewed build and model paths require re-evaluation."""
    if not policy["reviewed_files"]:
        raise ValueError("missing review scope")
    for name, expected in policy["reviewed_files"].items():
        path = Path(name)
        if not path.exists() and path.parent == Path("scripts/public_delivery"):
            public_name = {"public-ci.yml": "public-verify.yml", "release.yml": "release.yml"}[path.name]
            path = Path(".github/workflows") / public_name
        digest = hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        if digest != expected:
            raise ValueError(f"review scope changed: {name}")


def assess(current, policy, today):
    known = set(policy["known"])
    accepted = set()
    expired = set()
    for key, item in policy["accepted"].items():
        if key not in known or not all(item[k].strip() for k in ("platform", "reachability", "reason", "mitigation")):
            raise ValueError("invalid exception")
        if key in current:
            (expired if date.fromisoformat(item["until"]) <= today else accepted).add(key)
    return {"new": sorted(current - known), "accepted": sorted(accepted), "expired": sorted(expired),
            "open": sorted((known & current) - accepted - expired), "absent": sorted(known - current)}


def run(exe, folder, installed=None):
    import traceback

    folder.mkdir(exist_ok=False)
    errors, codes, current = {}, {}, set()
    jobs = {"locks": LOCKS}
    policy = {}
    try:
        policy = json.loads(POLICY.read_bytes())
        verify_review_scope(policy)
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        errors["policy"] = traceback.format_exc()
    try:
        inventory(folder, installed)
        for field in ("version", "upstream"):
            jobs[field] = [str(folder / field / "requirements.txt")]
    except Exception:
        errors["inventory"] = traceback.format_exc()
    for name, inputs in jobs.items():
        target = folder / ("osv-results.json" if name == "locks" else name + ".json")
        try:
            with (folder / (name + ".log")).open("wb") as log:
                result = subprocess.run([exe, "scan", "source", "--format=json", "--output-file=" + str(target),
                                         *([] if name == "locks" else ["--no-resolve"]),
                                         *["--lockfile=" + f for f in inputs]], stdout=log, stderr=subprocess.STDOUT,
                                        timeout=480, check=False)
            code = codes[name] = result.returncode
            if code not in (0, 1):
                errors[name] = {128: "no packages", 129: "API/network", 130: "configuration"}.get(code, "scanner")
                continue
            messages = (folder / (name + ".log")).read_text(errors="replace")
            if ("Error during extraction" in messages or any(
                not re.search(r"Scanned .*" + re.escape(Path(f).name) + r" file and found [1-9]\d* packages", messages)
                for f in inputs
            )):
                raise ValueError("incomplete scan, inspect extraction log")
            if name == "locks":
                for path in inputs:
                    count = policy["package_counts"][path]
                    if type(count) is not int or count < 1:
                        raise ValueError(f"invalid coverage policy: {path}")
                    pattern = r"Scanned .*" + re.escape(Path(path).name) + rf" file and found {count} packages"
                    if not re.search(pattern, messages):
                        raise ValueError(f"unexpected package coverage: {path}")
            if name != "locks":
                size = len((folder / name / "requirements.txt").read_text().splitlines())
                if f"found {size} packages" not in messages:
                    raise ValueError("incomplete wheel coverage")
            hits = findings(json.loads(target.read_bytes()))
            if bool(hits) != bool(code):
                raise ValueError("inconsistent result")
            current.update(hits)
        except Exception:
            errors[name] = traceback.format_exc()
    try:
        if "policy" in errors:
            raise ValueError("invalid review scope")
        report = assess(current, policy, datetime.now(timezone.utc).date())
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        errors.setdefault("policy", traceback.format_exc())
        report = {"unassessed": sorted(current)}
    report.update(errors=errors, exit_codes=codes, metadata_source="installed" if installed else "verified wheels")
    (folder / "assessment.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report))
    return 2 if errors else int(any(report[k] for k in ("new", "expired", "open")))


if __name__ == "__main__":
    sys.exit(run(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]) if len(sys.argv) == 4 else None))
