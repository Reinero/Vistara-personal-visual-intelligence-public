"""Remove observations and rebuild the current index using retained distances."""

import json
import subprocess
from array import array
from pathlib import Path

from sqlalchemy import bindparam, text

from pvi_core.kernel.types import PVIError
from pvi_core.people.ann import active_pointer
from pvi_core.people.catalog import current, restrict_state
from pvi_core.people.distances import graph_metadata, layout, load_square, observation_layout, replace_square


def cluster_python():
    # The configured people runtime supplies SciPy and scikit-learn.
    from services.worker.people_scan import runtime

    return runtime()["python"]


def remove_observations(tx, assets):
    c = tx.connection
    observed, count = observation_layout(c.connection.driver_connection)
    if (graph_metadata(tx) or not layout(tx)[2] == observed == count) and active_pointer(tx) is not None:
        _remove_indexed_observations(tx, assets)
        return
    rows = c.execute(text("SELECT position,id,asset_id FROM people_faces ORDER BY position")).all()
    keep = [r for r in rows if r.asset_id not in assets]
    if len(keep) != len(rows):
        source = load_square(tx, len(rows))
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
        replace_square(tx, distances, len(keep))
        c.execute(
            text("UPDATE people_index SET revision=revision+1,tree=:t,density=:h"),
            {"t": json.dumps(tree), "h": json.dumps(density)},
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
    graph = graph_metadata(tx)
    if graph:
        ordered = list(c.exec_driver_sql("SELECT id FROM people_faces ORDER BY position").scalars())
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
    if graph:
        tree, density = c.exec_driver_sql("SELECT tree,density FROM people_index").one()
        keep = [i for i, face in enumerate(ordered) if face not in removed]
        labels = json.loads(density)
        remap = {old: new for new, old in enumerate(keep)}
        sizes = {i: 1 for i in remap.values()}
        pruned = []
        for i, (a, b, distance, _) in enumerate(json.loads(tree), len(ordered)):
            left, right = remap.get(int(a)), remap.get(int(b))
            if left is None or right is None:
                remap[i] = left if right is None else right
                continue
            remap[i] = len(keep) + len(pruned)
            sizes[remap[i]] = sizes[left] + sizes[right]
            pruned.append([left, right, distance, sizes[remap[i]]])
        retained_labels = {label: i for i, label in enumerate(sorted({labels[k] for k in keep} - {-1}))}
        c.exec_driver_sql("UPDATE people_index SET tree=?,density=?",
                          (json.dumps(pruned), json.dumps([retained_labels.get(labels[i], -1) for i in keep])))
        c.exec_driver_sql("UPDATE app_state SET value=? WHERE name='people_graph_v1'",
                          (json.dumps(dict(count=len(keep))),))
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
