import zlib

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


def test_compressed_pages_preserve_digests_and_reject_invalid_streams(monkeypatch):
    monkeypatch.setattr(pages, "PAGE_ROWS", 1)
    value = {
        "build_version": "source-publication-v1",
        "assets": [{"asset_id": "a", "name": "样本" * 100}, {"asset_id": "b", "name": "다" * 100}],
        "required": [],
        "corrections": [],
        "sources": [],
    }
    payload, digest, content = pages.prepare_input(value)
    header = checked(payload, digest)
    packed = [pages.encode_page(page) for page in content]
    assert all(isinstance(page, bytes) for page in packed)
    assert pages.read_input(header, enumerate([packed[0], content[1]])) == value
    assert pages.read_input(header, enumerate(packed), expected=value) == value
    bomb = packed[0][:5] + zlib.compress(b"a" * (pages.PAGE_BYTES + 1))
    for bad in (packed[0][:-1], packed[0] + b"extra", packed[1], bomb):
        with pytest.raises(PVIError) as error:
            pages.read_input(header, enumerate([bad, packed[1]]))
        assert error.value.code == "TAG_ARTIFACT_INVALID"
