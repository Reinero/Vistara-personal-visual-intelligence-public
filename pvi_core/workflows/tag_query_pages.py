"""Bounded evaluation of ordered catalog pages using the existing tag truth rules."""

import time
from collections import deque
from itertools import islice

from pvi_core.kernel.navigation import FILM_WINDOW_SIZE, clamped_page_offset, film_window, target_position
from pvi_core.kernel.tag_types import require
from pvi_core.taxonomy.candidate_counts import CandidateCounts
from pvi_core.taxonomy.multi_source_query import expression_atoms, statistics

CHUNK_SIZE = 4096
MAX_CACHED_HITS = 32768


def filter_status(context, data, assets, scope):
    tag_status = context.get("tag_status")
    if not tag_status:
        return assets
    sources = [view["assets"] for view in data["source_views"].values()]
    support = all if data["prediction_scope"]["support"] == "ALL" else any
    presence = context.get("label_presence") or (
        tag_status if tag_status in {"has_tags", "no_tags"} else None
    )

    if presence:

        def has_labels(aid):
            confirmed = scope != "PREDICTED" and bool(data["assets"].get(aid, {}).get("confirmed"))
            predicted = bool(sources) and support(
                bool(rows.get(aid, {}).get("predicted")) for rows in sources
            )
            return confirmed or predicted

        assets = [a for a in assets if has_labels(a["asset_id"]) == (presence == "has_tags")]
    if tag_status in {"ready", "not_ready"}:
        assets = [
            asset
            for asset in assets
            if support(bool(rows.get(asset["asset_id"], {}).get("ready")) for rows in sources)
            == (tag_status == "ready")
        ]
    return assets


def exact_hits(data, assets, root, scope, deadline):
    if root is None:
        return assets, 0
    index = CandidateCounts(data, assets, deadline, "COUNT_BUDGET_EXCEEDED")
    positive, negative = index.expression(root, scope)
    mask = positive.to_bytes((len(assets) + 7) // 8, "little")
    return (
        [a for i, a in enumerate(assets) if mask[i // 8] & (1 << (i % 8))],
        len(assets) - (positive | negative).bit_count(),
    )


def add_coverage(total, chunk):
    for key in chunk.keys() - {"sources"}:
        total[key] += chunk[key]
    for accumulator, source in zip(total["sources"], chunk["sources"], strict=True):
        for state in ("READY", "FAILED", "UNSUPPORTED", "UNPROCESSED"):
            accumulator[state] += source[state]


def stream_page(
    ordered_assets,
    context,
    data,
    expression,
    scope,
    *,
    offset,
    limit,
    clamp,
    deadline,
    model_atoms,
    load_data=None,
):
    page = []
    tail = deque(maxlen=limit)
    unknown = count = 0
    coverage = statistics(data, [], expression) if model_atoms else None
    while assets := list(islice(ordered_assets, CHUNK_SIZE)):
        if deadline is not None:
            require(time.monotonic() < deadline, "COUNT_BUDGET_EXCEEDED")
        batch_data = load_data(a["asset_id"] for a in assets) if load_data else data
        assets = filter_status(context, batch_data, assets, scope)
        if coverage is not None:
            add_coverage(coverage, statistics(batch_data, assets, expression))
        hits, unresolved = exact_hits(batch_data, assets, expression["root"], scope, deadline)
        if count < offset + limit and count + len(hits) > offset:
            page.extend(hits[max(0, offset - count) : offset + limit - count])
        tail.extend(hits[-limit:])
        count += len(hits)
        unknown += unresolved
    if deadline is not None:
        require(time.monotonic() < deadline, "COUNT_BUDGET_EXCEEDED")
    if clamp and (last := clamped_page_offset(offset, count, limit)) != offset:
        page = list(tail)[-(count - last) :]
        offset = last
    return page, offset, count, unknown, coverage


def navigation_slice(position, count, navigation):
    require(position is not None, "NAVIGATION_CURRENT_UNAVAILABLE")
    target = target_position(position, count, navigation["action"])
    if navigation.get("filmstrip"):
        start, size = film_window(count, target)
    else:
        start = max(0, target - 1)
        size = min(count, target + 2) - start
    return target, start, size


def indexed_stream_page(
    ordered_assets, index, data, expression, scope, *, offset, limit, clamp, deadline,
    navigation=None, collect=True, presence=None, readiness=None,
):
    """Apply generation-local truth masks in catalog order; verify evidence only for the final page."""
    ids = data["resolved_source_ids"]
    counts = index.scoped(data["prediction_scope"], ids)
    true, false = counts.expression(expression["root"], scope)
    allowed = bytearray((counts.total + 7) // 8)
    positive = true.to_bytes(len(allowed), "little")
    known = (true | false).to_bytes(len(allowed), "little")
    eligible_mask = counts.universe
    implicit_eligible = True
    if presence is not None:
        present = index.label_presence(data["prediction_scope"], ids, scope)
        eligible_mask &= present if presence == "has_tags" else ~present
        implicit_eligible = presence == "no_tags"
    if readiness is not None:
        require_all = data["prediction_scope"]["support"] == "ALL"
        ready = counts.universe if require_all else 0
        for source in counts.sources:
            if require_all:
                ready &= source["ready"]
            else:
                ready |= source["ready"]
        eligible_mask &= ready if readiness == "ready" else ~ready
        implicit_eligible &= (require_all and not ids) == (readiness == "ready")
    eligible = eligible_mask.to_bytes(len(allowed), "little") if presence or readiness else None
    # Unpublished assets are still part of the catalog and may satisfy a confirmed query.
    implicit_true, implicit_false = CandidateCounts(data, [{"asset_id": None}]).expression(
        expression["root"], scope
    )
    # At most eight images can be needed on either side of the anchor.
    # FIRST/LAST can instead use the retained head/tail of the result.
    radius = FILM_WINDOW_SIZE
    page, tail = [], deque(maxlen=radius if navigation else limit)
    head, around = [], []
    anchor = navigation["current_asset_id"] if navigation else None
    ordered_ids = [] if collect else None
    position = target = None
    count = unknown = total = 0
    for scanned, asset in enumerate(ordered_assets, start=1):
        if deadline is not None and scanned % 128 == 1:
            require(time.monotonic() < deadline, "COUNT_BUDGET_EXCEEDED")
        i = index.positions.get(asset["asset_id"])
        bit = 1 << (i % 8) if i is not None else 0
        if eligible is not None and not (implicit_eligible if i is None else eligible[i // 8] & bit):
            continue
        total += 1
        if i is None:
            hit, definite = implicit_true, implicit_true | implicit_false
        else:
            allowed[i // 8] |= bit
            hit, definite = positive[i // 8] & bit, known[i // 8] & bit
        if hit:
            identity = asset["asset_id"]
            if navigation:
                if count < radius:
                    head.append(asset)
                if identity == anchor:
                    position = count
                    around.extend(tail)
                if position is not None and count <= position + radius:
                    around.append(asset)
            if ordered_ids is not None:
                if count == MAX_CACHED_HITS:
                    ordered_ids = None
                else:
                    ordered_ids.append(identity)
            if navigation is None and offset <= count < offset + limit:
                page.append(asset)
            tail.append(asset)
            count += 1
        unknown += not definite
    if deadline is not None:
        require(time.monotonic() < deadline, "COUNT_BUDGET_EXCEEDED")
    if navigation and position is not None:
        target, offset, limit = navigation_slice(position, count, navigation)
        if navigation["action"] == "FIRST":
            window, start = head, 0
        elif navigation["action"] == "LAST":
            window, start = list(tail), count - len(tail)
        else:
            window, start = around, max(0, position - radius)
        page = window[offset - start : offset - start + limit]
    elif clamp and (last := clamped_page_offset(offset, count, limit)) != offset:
        page, offset = list(tail)[-(count - last) :], last
    coverage = (
        _indexed_coverage(counts, ids, expression, int.from_bytes(allowed, "little"), total)
        if expression["root"] is not None else None
    )
    return page, offset, count, unknown, coverage, ordered_ids, target


def _indexed_coverage(index, ids, expression, allowed, total):
    summaries = []
    all_ready, any_ready, conflicts = allowed if ids else 0, 0, 0
    atoms = expression_atoms(expression["root"])
    for sid, source in zip(ids, index.sources, strict=True):
        ready = source["ready"] & allowed
        failed = (source["failed"] & allowed).bit_count()
        unsupported = (source["unsupported"] & allowed).bit_count()
        summaries.append(
            dict(
                source_id=sid,
                READY=ready.bit_count(),
                FAILED=failed,
                UNSUPPORTED=unsupported,
                UNPROCESSED=total - ready.bit_count() - failed - unsupported,
            )
        )
        all_ready &= ready
        any_ready |= ready
        for atom in atoms:
            if atom["field"] == "raw_tag":
                conflicts |= source["conflicts_raw"].get(atom["value"], 0)
            else:
                conflicts |= source["conflicts_concept"].get(index.concepts.get(atom["value"]), 0)
    # Implicit catalog rows have no ready source, so they cannot enter the intersection.
    return dict(
        sources=summaries,
        total_assets=total,
        total_pairs=total * len(ids),
        ready_pairs=sum(source["READY"] for source in summaries),
        all_sources_ready=all_ready.bit_count(),
        any_source_ready=any_ready.bit_count(),
        conflict_count=(conflicts & allowed).bit_count(),
    )
