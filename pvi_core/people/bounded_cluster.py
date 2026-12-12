"""CCIP clustering with bounded tiles and a reusable radius graph + minimum spanning tree."""

import hashlib
import heapq
import json
import os
import tempfile

import numpy as np

from pvi_core.platform.file_safety import directory_guard, has_link

from .capacity import MAX_EDGES, TILE, check_staging

RADIUS = 0.06254200637340546 * 1.15


def distances(left, right):
    return np.clip((29.18642234802246 - (left * 29.186418533325195) @ right.T) / 58.37284469604492, 0, 1)


def complete(count, edges, stop=lambda: False):
    """Only common neighbours can merge within the largest supported cut."""
    neighbours = {i: {} for i in range(count)}
    sizes = dict.fromkeys(range(count), 1)
    queue = []
    for ordinal, (value, a, b) in enumerate(edges):
        if ordinal % 16384 == 0 and stop():
            raise InterruptedError
        a, b, value = int(a), int(b), float(value)
        neighbours[a][b] = neighbours[b][a] = value
        queue.append((value, a, b))
    heapq.heapify(queue)
    tree = []
    while queue:
        if len(queue) % 16384 == 0 and stop():
            raise InterruptedError
        value, a, b = heapq.heappop(queue)
        if a not in neighbours or b not in neighbours:
            continue
        left, right = neighbours.pop(a), neighbours.pop(b)
        node = count + len(tree)
        sizes[node] = sizes.pop(a) + sizes.pop(b)
        tree.append([a, b, value, sizes[node]])
        links = neighbours[node] = {}
        for child, adjacent in ((a, left), (b, right)):
            for i in adjacent:
                if i in neighbours:
                    neighbours[i].pop(child)
        for i in left.keys() & right.keys():
            weight = max(left[i], right[i])
            links[i] = neighbours[i][node] = weight
            heapq.heappush(queue, (weight, i, node))
        if len(queue) > MAX_EDGES * 2:
            raise MemoryError("Too many active CCIP links")
    return tree


def graph(units, old_count, old_edges, old_mst, stop):
    """Boruvka on old MST plus every incident new edge. No k-neighbour truncation."""
    count = len(units)
    labels = np.arange(count)
    tree = []
    blocks = [old_edges]
    edge_count = len(old_edges)
    first = True
    while len(tree) < count - 1:
        best = np.full(count, np.inf, dtype=np.float32)
        target = np.zeros(count, dtype=np.int64)
        for value, a, b in old_mst:
            a, b = int(a), int(b)
            if labels[a] != labels[b]:
                if value < best[a]:
                    best[a], target[a] = value, b
                if value < best[b]:
                    best[b], target[b] = value, a
        # When building from scratch the largest component need not nominate
        # an edge: all other components still make a safe cut-minimum choice.
        active = np.arange(old_count, count)
        if not old_count and not first:
            active = active[labels != np.bincount(labels).argmax()]
        for start in range(0, len(active), TILE):
            if stop():
                raise InterruptedError
            rows = active[start : start + TILE]
            tile = distances(units[rows], units)
            tile[labels[rows, None] == labels] = np.inf
            if first:
                for offset, i in enumerate(rows):
                    cols = np.flatnonzero(tile[offset, :i] <= RADIUS)
                    edge_count += len(cols)
                    if edge_count > MAX_EDGES:
                        raise MemoryError("CCIP radius graph exceeds sparse edge budget")
                    if len(cols):
                        blocks.append(np.column_stack((tile[offset, cols], cols, np.full(len(cols), i))))
            cols = tile.argmin(axis=1)
            best[rows] = tile[np.arange(len(rows)), cols]
            target[rows] = cols
            if old_count:
                part = tile[:, :old_count]
                minima = part.min(axis=0)
                better = np.flatnonzero(minima < best[:old_count])
                best[better] = minima[better]
                target[better] = rows[part[:, better].argmin(axis=0)]
        first = False
        choices = {}
        for i in np.flatnonzero(np.isfinite(best)):
            j = int(target[i])
            edge = (float(best[i]), min(int(i), j), max(int(i), j))
            choices[labels[i]] = min(edge, choices.get(labels[i], edge))
        parent = np.arange(count)

        def root(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        previous = len(tree)
        for edge in sorted(choices.values()):
            _, a, b = edge
            x, y = root(labels[a]), root(labels[b])
            if x != y:
                parent[y] = x
                tree.append(edge)
        if len(tree) == previous:
            raise ValueError("Incomplete people graph")
        labels = np.array([root(i) for i in labels])
    return np.concatenate(blocks), np.array(sorted(tree), dtype=np.float64).reshape(-1, 3)


def density_labels(mst):
    # With min_samples=2 (self included), every edge is at least each
    # endpoint's core distance, so mutual reachability equals CCIP distance.
    from sklearn.cluster._hdbscan.hdbscan import MST_edge_dtype, make_single_linkage, tree_to_labels

    if len(mst) < 2:
        return [-1] * (len(mst) + 1)
    edges = np.empty(len(mst), dtype=MST_edge_dtype)
    edges["current_node"], edges["next_node"], edges["distance"] = mst[:, 1], mst[:, 2], mst[:, 0]
    return tree_to_labels(make_single_linkage(edges), min_cluster_size=3)[0].tolist()


def build(features, stop=lambda: False, previous=None):
    from threadpoolctl import threadpool_limits

    norms = np.linalg.norm(features, axis=1)
    if not np.all(np.isfinite(norms) & (norms > 0)):
        raise ValueError("Invalid CCIP vector")
    units = np.ascontiguousarray(features / norms[:, None], dtype=np.float32)
    empty = np.empty((0, 3))
    with threadpool_limits(limits=3):
        edges, mst = graph(units, *(previous or (0, empty, empty)), stop)
        tree = complete(len(features), edges, stop)
        density = density_labels(mst)
    return tree, density, edges, mst


def cluster(folder):
    config = json.loads((folder / "request.json").read_text("utf8"))
    old = np.fromfile(folder / "old.vec", dtype="<f4").reshape(-1, 768)
    new = np.fromfile(folder / "new.vec", dtype="<f4").reshape(-1, 768)
    features = np.concatenate((old, new))
    cache = folder.parent.parent / "people-receipts" / "graphs"
    if has_link(cache):
        raise ValueError("Unsafe people graph directory")
    cache.mkdir(parents=True, exist_ok=True)
    previous = None
    key = hashlib.sha256(old).hexdigest()
    path = cache / (key + ".npz")
    if path.is_file() and not has_link(path) and config.get("graph_hash"):
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == config["graph_hash"]:
                with np.load(path, allow_pickle=False) as record:
                    previous = len(old), record["edges"], record["mst"]
    tree, density, edges, mst = build(features, lambda: (folder / "stop").exists(), previous)
    check_staging(cache, edges.nbytes + mst.nbytes)
    with directory_guard(cache), tempfile.TemporaryDirectory(dir=cache) as stage:
        tmp = cache / stage / "graph.npz"
        with tmp.open("xb") as stream:
            np.savez(stream, edges=edges, mst=mst)
            stream.flush()
            os.fsync(stream.fileno())
        with tmp.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        output = cache / (hashlib.sha256(features).hexdigest() + ".npz")
        os.replace(tmp, output)
    (folder / "result.json").write_text(
        json.dumps(
            dict(
                tree=tree,
                density=density,
                graph_hash=digest,
                reused_graph=previous is not None,
                graph_key=output.stem,
            )
        ),
        encoding="utf8",
    )
