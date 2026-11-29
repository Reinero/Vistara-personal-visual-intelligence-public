"""Verify Home scrolling and thumbnail density through the isolated desktop entry."""
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

from pvi_core.bootstrap.container import build
from scripts.verify_collection_browser import fixture, start
from services.desktop.runtime_controller import RuntimeController
from services.worker.main import run_worker


def main():
    with tempfile.TemporaryDirectory(prefix="pvi-gallery-scroll-") as temp:
        root = Path(temp)
        settings, config = fixture(root)
        for index in range(90):
            Image.new("RGB", ((64, 32) if index % 2 else (32, 64)), (index, 10, 30)).save(root / "Q" / f"{index}.png")
        container = build(settings)
        with container.store.write() as tx:
            library = next(row for row in container.assets.libraries(tx) if row["display_name"] == "Q")
            container.workflows.queue(tx, library["library_id"], catalog_only=True)
        run_worker(container, once=True)
        container.store.engine.dispose()
        (root / "desktop").mkdir()
        try:
            start(settings, config, root)
            subprocess.run(
                ["node", "tests/szuru_gallery_scroll.cjs", str(root / "data/runtime/session.json")],
                check=True,
                timeout=80,
            )
        finally:
            RuntimeController().stop(settings)


if __name__ == "__main__":
    main()
