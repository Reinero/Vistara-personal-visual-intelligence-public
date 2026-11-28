import pytest

from pvi_core.kernel import source_publication_input as pages
from pvi_core.kernel.tag_types import checked
from pvi_core.kernel.types import PVIError


def test_pages_preserve_order_and_bound_encoded_bytes(monkeypatch):
    monkeypatch.setattr(pages, "PAGE_BYTES", 100)
    value = {
        "build_version": "source-publication-v1",
        "assets": [{"asset_id": str(i), "name": "样本" * 7} for i in range(5)],
        "required": [{"asset_id": "3"}],
        "corrections": [],
        "sources": [{"profile": {"id": "s"}, "assignments": [], "outputs": []}],
    }
    payload, digest, content = pages.prepare_input(value)
    header = checked(payload, digest)
    assert pages.MARKER in header
    assert len(content) > 2 and all(len(page.encode("utf8")) <= 100 for page in content)
    assert pages.read_input(header, enumerate(content)) == value
    assert pages.read_input(header, enumerate(content), materialize=False) == header
    with pytest.raises(PVIError, match="自动标签"):
        pages.read_input(header, enumerate([content[1], content[0], *content[2:]]))
    expected = {**value, "required": [{"asset_id": "4"}]}
    with pytest.raises(PVIError) as error:
        pages.read_input(header, enumerate(content), expected=expected)
    assert error.value.code == "TAG_ARTIFACT_INVALID"
