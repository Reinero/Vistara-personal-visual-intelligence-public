from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image
from psd_tools import PSDImage
from sqlalchemy import text

from pvi_core.assets.application.psd_preview import PsdPreview
from pvi_core.assets.public import ImageInfo
from pvi_core.kernel.types import PVIError


def test_psd_layer_preview_is_on_demand_single_session_and_read_only(container, client, source, monkeypatch):
    photo = source / "layers.psd"
    psd = PSDImage.new("RGB", (40, 28), color=(1.0, 0.0, 0.0))
    psd.create_pixel_layer(Image.new("RGBA", psd.size, "red"), name="Base")
    group = psd.create_group(name="Overlay group")
    group.create_pixel_layer(Image.new("RGBA", (14, 14), "blue"), name="Overlay")
    group.visible = False
    psd.save(photo)
    original = photo.read_bytes()
    container.assets.files.limits = container.assets.files.limits.model_copy(update={"max_bytes": 128 * 1024})
    with container.store.write() as tx:
        lib = container.assets.register(tx, str(source), "PSD fixture")
        aid = container.assets.record(tx, lib["library_id"], photo, ImageInfo(
            sha256(original).hexdigest(), "PSD", 40, 28, "0"*16, len(original), photo.stat().st_mtime_ns, None,
        ), "fixture")
    sid, other = uuid4(), uuid4()

    def action(key, name, body=None):
        return client.post(f"/api/psd-preview/{key}/{name}", json=body or {})

    opened = action(sid, "open", {"asset_id": aid})
    assert opened.status_code == 200, opened.text
    layers = {layer["name"]: layer for layer in opened.json()["layers"]}
    assert layers["Overlay"]["parent"] == layers["Overlay group"]["id"]
    assert layers["Overlay group"]["visible"] is False
    limited = action(other, "open", {"asset_id": aid})
    assert limited.status_code == 409 and limited.json()["error"]["code"] == "PSD_PREVIEW_BUSY"
    another_core = PsdPreview(container)
    with pytest.raises(PVIError) as busy:
        another_core.open(str(uuid4()), aid)
    assert busy.value.code == "PSD_PREVIEW_BUSY"
    closed_early = uuid4()
    assert action(closed_early, "close").status_code == 200
    assert action(closed_early, "open", {"asset_id": aid}).status_code == 410
    assert action(sid, "touch").status_code == 200
    merged = action(sid, "original")
    assert merged.status_code == 200, merged.text
    assert merged.headers["content-type"] == "image/webp"
    with Image.open(BytesIO(merged.content)) as image:
        assert image.size == psd.size
        assert image.convert("RGBA").tobytes() == PSDImage.open(photo).topil().convert("RGBA").tobytes()

    def pixels(payload):
        result = action(sid, "render", payload)
        assert result.status_code == 200, result.text if result.status_code != 200 else None
        assert result.headers["content-type"] == "image/png"
        return Image.open(BytesIO(result.content)).convert("RGBA")

    assert pixels({}).getpixel((2, 2)) == (255, 0, 0, 255)
    assert pixels({"visibility": {str(layers["Overlay group"]["id"]): True}}).getpixel((2, 2)) == (0, 0, 255, 255)
    picture = pixels({"solo": layers["Overlay"]["id"]})
    assert picture.size == (14, 14) and picture.getpixel((2, 2)) == (0, 0, 255, 255)
    alpha = pixels({"visibility": {str(layers["Overlay group"]["id"]): True},
                    "opacity": {str(layers["Overlay"]["id"]): 50}}).getpixel((2, 2))
    assert alpha[0] in {127, 128} and alpha[2] in {127, 128} and alpha[3] == 255
    assert pixels({}).getpixel((2, 2)) == (255, 0, 0, 255)

    # Simulate close just after the decoder has returned the frame.
    exchange = PsdPreview._exchange

    def close_before_response(owner, session, payload, timeout):
        result = exchange(owner, session, payload, timeout)
        if payload["action"] == "render":
            owner.close(session.identity)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(PsdPreview, "_exchange", close_before_response)
        assert action(sid, "render").status_code == 410
    assert action(sid, "close").status_code == 200
    assert action(sid, "render").status_code == 410
    assert action(other, "open", {"asset_id": aid}).status_code == 200
    assert action(other, "close").status_code == 200
    assert photo.read_bytes() == original
    with container.store.read() as tx:
        assert tx.connection.execute(text("SELECT count(*) FROM jobs")).scalar_one() == 0



def test_ordinary_psd_decoder_receives_only_merged_pixels(tmp_path):
    import struct

    from pvi_core.assets.raster import _write_psd_composite

    original = tmp_path / "layered.psd"
    psd = PSDImage.new("RGB", (32, 24), color=(1.0, 0.0, 0.0))
    psd.create_pixel_layer(Image.new("RGBA", psd.size, "red"), name="Unique layer record")
    psd.save(original)
    raw = original.read_bytes()
    output = tmp_path / "composite"
    _write_psd_composite(raw, output)
    stripped = output.read_bytes()
    layer_start = 26
    for _ in range(2):
        layer_start += 4 + struct.unpack_from(">I", raw, layer_start)[0]
    after_layers = layer_start + 4 + struct.unpack_from(">I", raw, layer_start)[0]
    after_marker = layer_start + 4 + struct.unpack_from(">I", stripped, layer_start)[0]
    assert stripped[:layer_start] == raw[:layer_start]
    assert stripped[after_marker:] == raw[after_layers:]
    assert b"Unique layer record" in raw and b"Unique layer record" not in stripped
    with pytest.raises(PVIError, match="合成图"):
        _write_psd_composite(raw[:after_layers], tmp_path / "missing")



def test_large_rgb_preview_preserves_clipping_groups_and_out_of_canvas_layers():
    from psd_tools.constants import BlendMode

    from pvi_core.assets.adapters.psd_render import LayerRenderer

    psd = PSDImage.new("RGBA", (2400, 400))
    psd.create_pixel_layer(Image.new("RGB", (2450, 400), "white"), name="Background", left=-50)
    group = psd.create_group(name="Clips", blend_mode=BlendMode.NORMAL)
    group.create_pixel_layer(Image.new("RGB", (800, 200), "red"), name="Base", left=100, top=100)
    clipped = group.create_pixel_layer(Image.new("RGB", (1200, 200), "blue"), name="Clip",
                                       left=100, top=100, blend_mode=BlendMode.MULTIPLY)
    clipped.clipping = True
    layers = dict(enumerate(psd.descendants()))
    renderer = LayerRenderer(psd, layers)
    index = next(key for key, layer in layers.items() if layer is clipped)
    group_index = next(key for key, layer in layers.items() if layer is group)
    with renderer.render({"visibility": {}}) as image:
        assert renderer.proxy is not None
        assert image.getpixel((260, 150))[:3] == (0, 0, 0)
        assert image.getpixel((840, 150))[:3] == (255, 255, 255)
    with renderer.render({"visibility": {index: False}}) as image:
        assert image.getpixel((260, 150))[:3] == (255, 0, 0)
    with renderer.render({"visibility": {group_index: False}}) as image:
        assert image.getpixel((260, 150))[:3] == (255, 255, 255)



def test_navigation_psd_composite_keeps_native_pixels_and_rechecks_source(container, client, source):
    from shutil import which

    from test_browse_navigation import media, nav
    from test_local_browse import browse, setup

    if not which("magick"):
        pytest.skip("Requires ImageMagick")
    container.assets.files.limits.max_bytes = 32 * 1024**2
    image = Image.new("RGB", (2400, 1200), "white")
    image.paste((50, 97, 181), (1201, 0, 1202, 1200))
    path = source / "detail.psd"
    PSDImage.frompil(image).save(path)
    setup(container, client, source)
    rows = browse(client)["items"]
    pid = next(r["asset_id"] for r in rows if r["display_name"] == "detail.psd")
    ticket = nav(client, pid)["current"]
    response = media(client, ticket, "psd-composite")
    assert response.status_code == 200, response.text if response.status_code != 200 else None
    with Image.open(BytesIO(response.content)) as full:
        assert full.size == (2400, 1200)
        assert full.convert("RGB").tobytes() == image.tobytes()
    regular = next(r["asset_id"] for r in rows if r["display_name"] == "blue.png")
    assert media(client, nav(client, regular)["current"], "psd-composite").status_code == 403
    path.write_bytes(path.read_bytes() + b"changed")
    assert media(client, ticket, "psd-composite").status_code != 200



def test_viewport_keeps_native_crop_pixels_for_original_and_clipping():
    from psd_tools.constants import BlendMode

    from pvi_core.assets.adapters.psd_render import LayerRenderer
    from pvi_core.assets.adapters.psd_viewport import original_region

    original = Image.new("RGB", (1600, 80), "white")
    original.paste("red", (1030, 3, 1031, 75))
    crop = {"box": [1025, 4, 1050, 75], "size": [25, 71]}
    with original_region(PSDImage.frompil(original), crop) as actual:
        assert actual.tobytes() == original.crop(tuple(crop["box"])).tobytes()

    psd = PSDImage.new("RGBA", (3400, 80))
    psd.create_pixel_layer(Image.new("RGB", psd.size, "white"), name="Background")
    group = psd.create_group(name="Clips", blend_mode=BlendMode.NORMAL)
    group.create_pixel_layer(Image.new("RGB",(1100,80),"red"), name="Base")
    clip = group.create_pixel_layer(Image.new("RGB",(1400,80),"blue"), name="Clip",
                                    blend_mode=BlendMode.MULTIPLY)
    clip.clipping = True
    layers = dict(enumerate(psd.descendants()))
    renderer = LayerRenderer(psd, layers)
    index = next(key for key, layer in layers.items() if layer is clip)
    region = {"box":[350,5,3350,75], "size":[3000,70]}
    with renderer.render({"visibility":{}, "viewport":region}) as frame:
        assert frame.size == (3000,70)
        assert frame.getpixel((745,10)) == (0,0,0,255)
        assert frame.getpixel((780,10)) == (255,255,255,255)
        assert frame.getpixel((2999,10)) == (255,255,255,255)
    with renderer.render({"visibility":{index:False}, "viewport":region}) as frame:
        assert frame.getpixel((745,10)) == (255,0,0,255)



def test_independent_layer_updates_only_its_native_viewport_region():
    from pvi_core.assets.adapters.psd_render import LayerRenderer

    psd = PSDImage.new("RGB", (3400, 200))
    psd.create_pixel_layer(Image.new("RGB",psd.size,"white"), name="Background")
    psd.create_pixel_layer(Image.new("RGB",(30,30),"red"), name="Detail", left=1000, top=50)
    with BytesIO() as saved:
        psd.save(saved)
        saved.seek(0)
        source = PSDImage.open(saved)
    layers = dict(enumerate(source.descendants()))
    index = next(key for key, layer in layers.items() if layer.name == "Detail")
    renderer = LayerRenderer(source, layers)
    region = {"box":[500,0,3300,200], "size":[2800,200]}
    with renderer.render({"visibility":{index:False}, "viewport":region}) as frame:
        assert frame.size == (2800,200)
        assert frame.getpixel((510,60)) == (255,255,255,255)
        assert frame.getpixel((2799,190)) == (255,255,255,255)
        assert renderer.viewport.backdrop[1].getpixel((510,60)) == (255,0,0,255)
        assert all(size[0] < 40 and size[1] < 40 for _, size in renderer.viewport.cache)
