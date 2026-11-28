"""Create an isolated, empty backend with generated images and an existing local model.

Run with the chosen model runtime Python. Does not import images, infer, publish,
or execute an agent; those operations must be performed by the external host.
"""

import argparse
import hashlib
import importlib.metadata
import json
import platform
import socket
from pathlib import Path

from PIL import Image, ImageDraw

from pvi_core.bootstrap.container import build
from pvi_core.platform.config import Settings
from services.desktop.runtime_controller import write_profile


def prepare(destination, manifest):
    destination = Path(destination).absolute()
    manifest = Path(manifest).resolve(strict=True)
    # Never repurpose an existing directory or seed a user library.
    destination.mkdir(parents=True, exist_ok=False)
    source = destination / "generated-images"
    source.mkdir()
    images = []
    for number, color in enumerate(["skyblue", "navy", "orange"]):
        path = source / f"scene-{number}.png"
        image = Image.new("RGB", (320, 240), color)
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 170, 320, 240), fill="forestgreen")
        draw.ellipse((210, 20, 270, 80), fill="yellow")
        draw.polygon([(20, 190), (110, 70 + number * 15), (190, 190)], fill="gray")
        image.save(path)
        images.append({"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(
        data_dir=destination / "data",
        api={"port": port},
        modules={
            "taxonomy": True,
            "vision_tagger": True,
            "collections": True,
            "evaluation_annotation": False,
            "evaluation_compute": False,
        },
    )
    config = write_profile(settings, destination / "backend.toml")
    c = build(settings, initialize=True)
    try:
        model = c.taggers.register(manifest)
        with c.store.read() as tx:
            assert c.assets.libraries(tx) == []
        evidence = {
            "format_version": 1,
            "state": "PREPARED_NOT_ACCEPTED",
            "config": str(config),
            "source": str(source),
            "sample_count": len(images),
            "samples": images,
            "model": model,
            "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "python": platform.python_version(),
            "dependencies": {
                name: importlib.metadata.version(name) for name in ["onnxruntime", "numpy", "Pillow"]
            },
            "schema": c.store.schema_version(),
            "business_writes_by_host": False,
        }
    finally:
        c.store.engine.dispose()
    (destination / "environment.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.destination, args.manifest), ensure_ascii=False))
