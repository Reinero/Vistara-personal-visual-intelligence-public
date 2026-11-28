"""Exercise people file moves through the formal desktop client in a temporary store."""

import argparse
import hashlib
import subprocess
import tempfile
from pathlib import Path

from scripts.verify_collection_browser import fixture, start
from services.desktop.runtime_controller import RuntimeController


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="pvi-people-move-") as temporary:
        root = Path(temporary)
        settings, config = fixture(root)
        (root / "desktop").mkdir()
        group = root / "P/A"
        original = {file.name: hashlib.sha256(file.read_bytes()).digest() for file in group.glob("*.png")}
        (group / "挑选").mkdir()
        controller = RuntimeController()
        try:
            start(settings, config, root)
            result = subprocess.run(
                ["node", "tests/szuru_people_move.cjs", str(root), str(output)],
                capture_output=True,
                encoding="utf-8",
                timeout=140,
            )
            log = result.stdout + result.stderr
            (output / "browser.txt").write_text(log, encoding="utf-8")
            print(log, end="")
            result.check_returncode()
            moved = {
                file.name: hashlib.sha256(file.read_bytes()).digest()
                for file in (group / "整组").glob("*.png")
            }
            assert original == moved
        finally:
            if controller.probe(settings):
                controller.stop(settings)


if __name__ == "__main__":
    main()
