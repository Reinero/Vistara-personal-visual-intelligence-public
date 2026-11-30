"""Independent P1 format, color, recovery and ownership probes."""

import hashlib
import io
import json
import subprocess
from threading import Event

import pytest
from PIL import Image, ImageCms
from test_browse_navigation import nav
from test_layered_renditions import prepare
from test_local_browse import browse, setup

from pvi_core.assets.adapters.renditions import recipe
from pvi_core.kernel.types import PVIError
from pvi_core.platform.adapters.maintenance import backup, restore
from pvi_core.workflows.confirmed_initialization import ConfirmedInitialization


def test_palette_alpha_and_embedded_srgb_survive_renderer(container):
    renderer = container.assets.files.renditions
    image = Image.new("P", (18, 12), 0)
    image.putpalette([220, 30, 100, 30, 80, 220] + [0] * 762)
    image.paste(1, (9, 0, 18, 12))
    image.info["transparency"] = 0
    image.info["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    raw = stream.getvalue()
    sha = hashlib.sha256(raw).hexdigest()
    renderer.generate(raw, sha, "fit1600")
    result, meta = renderer.read(sha, "fit1600")
    with Image.open(io.BytesIO(result)) as output:
        rgba = output.convert("RGBA")
        assert rgba.getpixel((0, 0))[3] == 0
        assert rgba.getpixel((17, 0)) == (30, 80, 220, 255)
        assert output.size == image.size and "icc_profile" not in output.info
    assert meta["format"] in ("PNG", "WEBP")
    assert all(k in recipe("fit1600") for k in ("jpeg", "zlib", "lcms", "webp"))


def test_bad_icc_fails_without_pointer_or_source_change(container):
    image = Image.new("RGB", (12, 9), "red")
    stream = io.BytesIO()
    image.save(stream, format="PNG", icc_profile=b"not an ICC")
    raw = stream.getvalue()
    sha = hashlib.sha256(raw).hexdigest()
    with pytest.raises(PVIError) as error:
        container.assets.files.renditions.generate(raw, sha, "fit2560")
    assert error.value.code == "RENDITION_COLOR_INVALID"
    assert container.assets.rendition_metadata(sha, "fit2560")["state"] == "MISSING"
    assert hashlib.sha256(raw).hexdigest() == sha


def test_running_cancel_stops_before_cache_publication(container, client, source):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    item = nav(client, aid)["current"]
    value = prepare(client, item)
    job = container.jobs.claim("review-worker")
    stopping = Event()
    stopping.set()
    container.renditions.run(job, stopping)
    assert client.get("/api/jobs/" + value["job_id"]).json()["state"] == "CANCELLED"
    assert nav(client, aid)["current"]["renditions"]["fit2560"]["state"] == "MISSING"


def test_mixed_q1_rendition_manifest_rejects_older_readers(container, client, source, tmp_path):
    setup(container, client, source)
    aid = browse(client)["items"][0]["asset_id"]
    prepare(client, nav(client, aid)["current"])
    container.tags.enabled = True
    init = ConfirmedInitialization(container.source_sets)
    with container.store.write() as tx:
        ready = init.readiness(tx)
        init.prepare(
            tx,
            dict(
                initialization_schema_version=1,
                mode="CONFIRMED_ONLY",
                expected_context=ready["context"],
                context_checksum=ready["context_checksum"],
            ),
        )
    package = tmp_path / "mixed"
    backup(container.store, container.settings.data_dir, package)
    manifest = json.loads((package / "manifest.json").read_text())
    assert manifest["format_version"] == 12
    assert {"source_publication_build", "asset_rendition_job", "source_build_progress"} <= set(
        manifest["schema"]["required_formats"]
    )
    restore(package, tmp_path / "new-reader")
    # Private history carries the old binary reader; source archives still exercise
    # current manifest checks without a dependency on that Git object.
    prior = subprocess.run(
        ["git", "show", "05b17ad:pvi_core/platform/adapters/maintenance.py"],
        check=False,
        capture_output=True,
        text=True,
    )
    if prior.returncode == 0:
        namespace = {"__name__": "prior_maintenance_review"}
        exec(compile(prior.stdout, "prior_maintenance_review", "exec"), namespace)
        with pytest.raises(PVIError) as error:
            namespace["restore"](package, tmp_path / "old-reader")
        assert error.value.code == "BACKUP_INCOMPATIBLE"
        assert not (tmp_path / "old-reader").exists()

    from pvi_core.platform.adapters.maintenance import _required_formats

    for version in (2, 11):
        manifest["format_version"] = version
        manifest["schema"]["required_formats"] = _required_formats(version)
        (package / "manifest.json").write_text(json.dumps(manifest))
        target = tmp_path / f"forged-v{version}"
        with pytest.raises(PVIError) as error:
            restore(package, target)
        assert error.value.code == "BACKUP_INCOMPATIBLE"
        assert not target.exists()


def test_checksum_valid_but_invalid_media_is_domain_error(container):
    from pvi_core.kernel.tag_types import canonical, checksum

    renderer = container.assets.files.renditions
    image = Image.new("RGB", (12, 9), "blue")
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    raw = stream.getvalue()
    sha = hashlib.sha256(raw).hexdigest()
    meta = renderer.generate(raw, sha, "fit1600")
    pointer = renderer.root / (meta["recipe_key"] + ".json")
    envelope = json.loads(pointer.read_text())
    corrupt = b"not an image"
    digest = hashlib.sha256(corrupt).hexdigest()
    data = envelope["data"]
    data.update(content_hash=digest, byte_size=len(corrupt), file=f"{meta['recipe_key']}-{digest}.bin")
    (renderer.root / data["file"]).write_bytes(corrupt)
    pointer.write_text(canonical({"data": data, "checksum": checksum(data)}))
    with pytest.raises(PVIError) as error:
        renderer.read(sha, "fit1600")
    assert error.value.code == "RENDITION_CORRUPT"


def test_orphan_tmp_is_charged_without_deleting_existing_or_unknown_files(container):
    from uuid import uuid4

    renderer = container.assets.files.renditions
    image = Image.new("RGB", (19, 13), "blue")
    encoded = io.BytesIO()
    image.save(encoded, format="PNG")
    raw = encoded.getvalue()
    sha = hashlib.sha256(raw).hexdigest()
    renderer.generate(raw, sha, "fit1600")
    before, ready = renderer.read(sha, "fit1600")
    used = sum(p.stat().st_size for p in renderer.root.iterdir() if p.suffix in {".bin", ".json"})
    renderer.cache_bytes = used + 32768 + 16384
    orphan = renderer.root / f"{uuid4()}.tmp"
    orphan.write_bytes(b"x" * 65536)
    unrelated = renderer.root / "keep-user-note.txt"
    unrelated.write_bytes(b"do not remove")
    with pytest.raises(PVIError) as error:
        renderer.generate(raw, sha, "fit2560")
    assert error.value.code == "RENDITION_CACHE_FULL"
    assert renderer.read(sha, "fit1600") == (before, ready)
    assert renderer.metadata(sha, "fit2560")["state"] == "MISSING"
    assert orphan.read_bytes() == b"x" * 65536
    assert unrelated.read_bytes() == b"do not remove"


def test_hard_exit_after_fsync_leaves_billable_tmp(tmp_path):
    import sys

    from pvi_core.assets.adapters.renditions import RenditionFiles
    from pvi_core.platform.config import ImagesConfig

    root = tmp_path / "hard-exit-cache"
    root.mkdir()
    code = r"""
import hashlib, io, os, sys
from pathlib import Path
from PIL import Image
from pvi_core.assets.adapters.renditions import RenditionFiles
from pvi_core.platform.config import ImagesConfig
root = Path(sys.argv[1])
stream = io.BytesIO()
Image.new("RGB", (19, 13), "blue").save(stream, format="PNG")
raw = stream.getvalue()
(root / "synthetic-source.png").write_bytes(raw)
original_replace = os.replace
original_fsync = os.fsync
synced = False
def fsync(fd):
    global synced
    original_fsync(fd)
    synced = True
def crash(source, target):
    if Path(source).suffix == ".tmp" and Path(target).suffix == ".bin":
        os._exit(73 if synced else 74)
    return original_replace(source, target)
os.fsync = fsync
os.replace = crash
RenditionFiles(root, ImagesConfig()).generate(raw, hashlib.sha256(raw).hexdigest(), "fit2560")
raise RuntimeError("fault boundary not reached")
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(root)], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 73, result.stdout + result.stderr
    renderer = RenditionFiles(root, ImagesConfig())
    orphans = list(renderer.root.glob("*.tmp"))
    assert len(orphans) == 1 and orphans[0].stat().st_size > 0
    assert not list(renderer.root.glob("*.bin")) and not list(renderer.root.glob("*.json"))
    raw = (root / "synthetic-source.png").read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    # The old accounting admitted exactly the next payload+manifest reservation,
    # ignoring the prior fully-fsynced payload. New accounting rejects it.
    renderer.cache_bytes = orphans[0].stat().st_size + 16384
    with pytest.raises(PVIError) as error:
        renderer.generate(raw, sha, "fit2560")
    assert error.value.code == "RENDITION_CACHE_FULL"
    assert orphans[0].exists()
    assert renderer.metadata(sha, "fit2560")["state"] == "MISSING"

def test_quota_evicts_the_oldest_owned_preview(container):
    import os

    renderer = container.assets.files.renditions

    def source(color):
        encoded = io.BytesIO()
        Image.new("RGB", (40, 28), color).save(encoded, format="PNG")
        raw = encoded.getvalue()
        return raw, hashlib.sha256(raw).hexdigest()

    first, second, third = (source(color) for color in ("blue", "red", "green"))
    old = renderer.generate(*first, "fit1600")
    hot = renderer.generate(*second, "fit1600")
    for index, meta in enumerate((old, hot), 1):
        os.utime(renderer.root / (meta["recipe_key"] + ".json"), (index, index))
    renderer.read(second[1], "fit1600")
    note = renderer.root / "keep-user-note.txt"
    note.write_text("keep", encoding="utf-8")
    used = sum(renderer.cache_charge(path.stat().st_size) for path in renderer.root.iterdir() if path.suffix in {".bin", ".json"})
    renderer.cache_bytes = used + 16384

    new = renderer.generate(*third, "fit1600")

    assert new["state"] == "READY"
    assert renderer.metadata(first[1], "fit1600")["state"] == "MISSING"
    assert renderer.read(second[1], "fit1600")[1] == hot
    assert note.read_text(encoding="utf-8") == "keep"
    assert sum(renderer.cache_charge(path.stat().st_size) for path in renderer.root.iterdir() if path.suffix in {".bin", ".json"}) <= renderer.cache_bytes
