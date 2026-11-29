import shutil
import subprocess
from io import BytesIO

import pytest
from PIL import Image

from pvi_core.assets.adapters.files import LocalImageFiles
from pvi_core.assets.raster import model_source
from pvi_core.kernel.types import PVIError
from pvi_core.platform.config import ImagesConfig, ImageStageBudgets


def test_large_baseline_jpeg_keeps_source_dimensions_and_makes_bounded_previews(tmp_path):
    source = tmp_path / "source"
    data = tmp_path / "data"
    source.mkdir()
    data.mkdir()
    path = source / "large.jpg"
    image = Image.new("RGB", (2048, 1024), "navy")
    exif = image.getexif()
    exif[274] = 6
    image.save(path, exif=exif)
    raw = path.read_bytes()
    pillow_limit = Image.MAX_IMAGE_PIXELS
    files = LocalImageFiles(data, ImagesConfig(max_pixels=50_000))

    result = files.inspect(path, source)

    assert (result.width, result.height) == (1024, 2048)
    with Image.open(BytesIO(files.thumbnail(result.thumbnail_ref))) as thumb:
        assert thumb.size == (128, 256)
    with Image.open(BytesIO(files.rendition_content(result.sha256, "fit1600")[0])) as preview:
        assert preview.size == (128, 256)
    fit = files.generate_rendition(raw, result.sha256, "fit2560", lambda: None)
    assert (fit["width"], fit["height"]) == (128, 256)
    assert files.content(path, source, result.sha256) == raw
    assert Image.MAX_IMAGE_PIXELS == pillow_limit


def test_other_oversized_formats_keep_original_pixel_check(tmp_path):
    path = tmp_path / "progressive.jpg"
    Image.new("RGB", (800, 600)).save(path, progressive=True)
    files = LocalImageFiles(tmp_path, ImagesConfig(max_pixels=50_000))

    with pytest.raises(PVIError) as failure:
        files.inspect(path, tmp_path)

    assert failure.value.code == "PIXEL_LIMIT_EXCEEDED"


@pytest.mark.skipif(not shutil.which("magick"), reason="ImageMagick raster decoder unavailable")
def test_psd_composite_has_preview_and_model_inputs_without_rewriting_source(tmp_path):
    original = tmp_path / "base.png"
    psd = tmp_path / "drawing.psd"
    Image.new("RGB", (800, 480), "navy").save(original)
    subprocess.run(["magick", str(original), str(psd)], check=True, timeout=20)
    raw = psd.read_bytes()
    files = LocalImageFiles(tmp_path, ImagesConfig())

    info = files.inspect(psd, tmp_path)
    assert (info.format, info.width, info.height) == ("PSD", 800, 480)
    with Image.open(BytesIO(files.thumbnail(info.thumbnail_ref))) as thumb:
        assert thumb.size == (512, 307)
    with model_source(raw) as (image, size):
        assert size == (800, 480)
        assert image.convert("RGB").getpixel((400, 240)) == (0, 0, 128)
    assert files.content(psd, tmp_path, info.sha256) == raw


def test_source_budgets_are_checked_per_stage(tmp_path):
    path = tmp_path / "photo.png"
    Image.new("RGB", (64, 64), "navy").save(path)
    stages = ImageStageBudgets(
        ingest_source_bytes=4096, preview_source_bytes=32, tag_source_bytes=4096, people_source_bytes=64
    )
    files = LocalImageFiles(tmp_path, ImagesConfig(), stages=stages)
    info = files.inspect(path, tmp_path)

    with files.processing_input(path, tmp_path, "tag", expected=info.sha256) as (raw, _):
        assert raw == path.read_bytes()
    with pytest.raises(PVIError, match="处理阶段"):
        with files.processing_input(path, tmp_path, "preview"):
            pytest.fail("The preview stage admitted a source above its own limit")
    with pytest.raises(PVIError, match="处理阶段"):
        files.stream_source(path, tmp_path, files.source_limit("people"), expected=info.sha256)
