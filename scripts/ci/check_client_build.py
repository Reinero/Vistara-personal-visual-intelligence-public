"""Compare the clean client build with every committed WebUI asset."""
import re
import subprocess
from pathlib import Path


def normalize(name, data):
    if name in {"LICENSE.md", "img/vistara.svg"}:
        return data.replace(b"\r\n", b"\n")
    if name == "js/app.min.js":
        pattern = rb'buildDate:"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT"'
        data, count = re.subn(pattern, b'buildDate:"<UTC>"', data)
        if count != 1:
            raise ValueError("Expected one UTC build timestamp")
    return data


def main():
    root = Path("services/webui/public")
    tracked = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "HEAD", root]).decode().splitlines()
    expected = {Path(path).relative_to(root).as_posix() for path in tracked}
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    if not expected or actual != expected:
        raise SystemExit(f"Client file list differs: {sorted(actual ^ expected)}")
    for name in sorted(expected):
        blob = subprocess.check_output(["git", "show", f"HEAD:{root.as_posix()}/{name}"])
        if normalize(name, blob) != normalize(name, (root / name).read_bytes()):
            raise SystemExit(f"Client content differs: {name}")
    print(f"Matched {len(expected)} tracked client assets")


if __name__ == "__main__":
    main()
