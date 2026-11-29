from io import BytesIO

from PIL import Image

from pvi_core.people.infer import detect_asset


def test_opaque_source_comment_is_not_copied_to_portrait(tmp_path):
    source = tmp_path / "asset"
    Image.new("RGB", (64, 64), (123, 45, 67)).save(source, "JPEG", comment=b"private source note")
    with Image.open(source) as image:
        assert image.info.get("comment")
    faces = list(detect_asset(
        tmp_path, "asset", lambda image, inputs: [(0, 0, 64, 64)],
        lambda image, inputs: [], lambda image, boxes: [[0.] * 768], BytesIO(), {},
    ))
    assert len(faces) == 1
    with Image.open(tmp_path / "asset-1.jpg") as portrait:
        assert "comment" not in portrait.info
        assert portrait.size == (64, 64)
