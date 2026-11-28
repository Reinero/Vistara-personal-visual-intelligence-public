"""Remove observations and rebuild the current index using retained distances."""

import json
import subprocess
from array import array
from pathlib import Path

from sqlalchemy import bindparam, text

from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import active_pointer
from pvi_core.people.catalog import current, restrict_state


def cluster_python():
    # The configured people runtime supplies SciPy and scikit-learn.
    from services.worker.people_scan import runtime

    return runtime()["python"]


def remove_observations(tx, assets):
    c = tx.connection
    extent = c.execute(text("SELECT COALESCE(max(position)+1,0) FROM people_faces")).scalar_one()
    matrix_bytes = c.execute(text("SELECT length(distances) FROM people_index")).scalar_one()
    if matrix_bytes != 4 * extent**2 and active_pointer(tx) is not None:
        _remove_indexed_observations(tx, assets)
        return
    rows = c.execute(text("SELECT position,id,asset_id FROM people_faces ORDER BY position")).all()
    keep = [r for r in rows if r.asset_id not in assets]
    if len(keep) != len(rows):
        source = array("f")
        source.frombytes(c.execute(text("SELECT distances FROM people_index")).scalar_one())
        if len(source) != len(rows) ** 2 or any(r.position != i for i, r in enumerate(rows)):
            raise PVIError("PEOPLE_INDEX_INVALID", "人物全库索引需要修复，无法安全移除。", 409)
        distances = array("f", (source[a.position * len(rows) + b.position] for a in keep for b in keep))
        tree, density = [], [-1] * len(keep)
        if len(keep) == 2:
            tree = [[0, 1, distances[1], 2]]
        elif len(keep) > 2:
            try:
                result = subprocess.run(
                    [cluster_python(), "-m", "pvi_core.people.recluster"],
                    input=distances.tobytes(),
                    capture_output=True,
                    check=True,
                    timeout=20,
                    cwd=Path(__file__).resolve().parents[2],
                )
                tree, density = json.loads(result.stdout)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise PVIError("PEOPLE_INDEX_REBUILD_FAILED", "人物索引重建失败，移除已回滚。", 409) from exc
        c.execute(
            text("DELETE FROM people_faces WHERE asset_id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"ids": sorted(assets)},
        )
        for position, row in enumerate(keep):
            if row.position != position:
                c.execute(
                    text("UPDATE people_faces SET position=:p WHERE id=:id"), {"p": position, "id": row.id}
                )
        c.execute(
            text("UPDATE people_index SET revision=revision+1,distances=:d,tree=:t,density=:h"),
            {"d": distances.tobytes(), "t": json.dumps(tree), "h": json.dumps(density)},
        )
        rev, state, previous = current(tx)
        clean = restrict_state(state, {r.id for r in keep})
        if clean != state:
            c.execute(
                text("INSERT INTO people_edits VALUES(:rev,:state,:previous)"),
                {"rev": rev + 1, "state": json.dumps(clean, ensure_ascii=False), "previous": previous},
            )
    c.execute(
        text("DELETE FROM people_scans WHERE asset_id IN :ids").bindparams(bindparam("ids", expanding=True)),
        {"ids": sorted(assets)},
    )


def _remove_indexed_observations(tx, assets):
    c = tx.connection
    ids = sorted(assets)
    delete_faces = text("DELETE FROM people_faces WHERE asset_id IN :ids RETURNING id").bindparams(
        bindparam("ids", expanding=True)
    )
    delete_scans = text("DELETE FROM people_scans WHERE asset_id IN :ids").bindparams(
        bindparam("ids", expanding=True)
    )
    removed = set()
    for start in range(0, len(ids), 500):
        params = {"ids": ids[start : start + 500]}
        removed.update(c.execute(delete_faces, params).scalars())
        c.execute(delete_scans, params)
    if not removed:
        return
    c.execute(text("UPDATE people_index SET revision=revision+1"))
    rev, state, previous = current(tx)
    retained = {member for group in state["groups"].values() for member in group["items"]}
    retained.update(state["skipped"])
    clean = restrict_state(state, retained - removed)
    if clean != state:
        c.execute(
            text("INSERT INTO people_edits VALUES(:rev,:state,:previous)"),
            {"rev": rev + 1, "state": json.dumps(clean, ensure_ascii=False), "previous": previous},
        )
