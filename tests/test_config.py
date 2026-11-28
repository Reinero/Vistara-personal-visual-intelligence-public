import pytest
from pydantic import ValidationError

from pvi_core.platform.config import WORKSPACE, Settings


def test_data_must_not_overlap_repo():
    with pytest.raises(ValidationError):
        Settings(data_dir=WORKSPACE / "data")
    with pytest.raises(ValidationError):
        Settings(data_dir=WORKSPACE.parent)


def test_unknown_and_unavailable_modules_rejected(tmp_path):
    with pytest.raises(ValidationError):
        Settings(data_dir=tmp_path, unknown=True)
    with pytest.raises(ValidationError):
        Settings(data_dir=tmp_path, modules={"vision": True})
