import pytest

from pvi_core.kernel.types import PVIError
from pvi_core.workflows import tag_publication_scope as scope


def test_sparse_publication_keeps_assignments_output_and_corrections(monkeypatch):
    monkeypatch.setattr(scope, "MAX_FROZEN_ASSETS", 4)
    assets = [{"asset_id": str(i)} for i in range(8)]
    sources = [{"assignments": [assets[2]], "outputs": [assets[4]]}]
    assert scope.bounded_publication_assets(assets, [assets[3]], [assets[6]], sources) == [
        assets[i] for i in (2, 3, 4, 6)
    ]
    with pytest.raises(PVIError) as exc:
        scope.bounded_publication_assets(assets, [assets[3], assets[5]], [assets[6]], sources)
    assert exc.value.code == "SELECTION_TOO_LARGE"
