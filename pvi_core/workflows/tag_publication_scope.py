"""Keep wholly unprocessed assets implicit in large publication inputs."""

from itertools import chain

from pvi_core.kernel.tag_types import require

MAX_FROZEN_ASSETS = 100_000


def bounded_publication_assets(assets, required, corrections, sources, *, max_material=None, omit_unprocessed=False):
    if len(assets) <= MAX_FROZEN_ASSETS and not omit_unprocessed:
        return assets
    material = {row["asset_id"] for row in chain(required, corrections)}
    for source in sources:
        material.update(row["asset_id"] for row in chain(source["assignments"], source["outputs"]))
    ranked = [asset for asset in assets if asset["asset_id"] in material]
    require(
        len(ranked) <= (MAX_FROZEN_ASSETS if max_material is None else max_material),
        "SELECTION_TOO_LARGE",
        status=413,
    )
    return ranked
