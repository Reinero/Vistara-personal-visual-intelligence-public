import hashlib
import os

import pytest

from pvi_core.kernel.types import PVIError
from services.api.gallery_files import checked_rename, identity


@pytest.mark.skipif(os.name != "nt", reason="Windows handle rename")
def test_unicode_rename_roundtrip_and_conflict(tmp_path):
    source = tmp_path / "原图.jpg"
    source.write_bytes(b"fixture")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    token = identity(source)
    for length in range(1, 12):
        target = source.with_name("图" * length + "😀.jpg")
        checked_rename(source, target, token, digest)
        assert target.is_file() and identity(target) == token
        checked_rename(target, source, token, digest)
    occupied = source.with_name("已有.jpg")
    occupied.write_bytes(b"another image")
    with pytest.raises(PVIError):
        checked_rename(source, occupied, token, digest)
    assert occupied.read_bytes() == b"another image" and source.read_bytes() == b"fixture"
