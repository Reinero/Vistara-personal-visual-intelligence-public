"""Batch exact tag counts for the published browsing sidebar."""

import unicodedata

from sqlalchemy import text
from collections import defaultdict

from pvi_core.taxonomy.multi_source_query import prepare
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.workflows.browse_tag_masks import VISIBLE_IDS, published_masks
from pvi_core.workflows.model_label_catalogue import candidate_names

MATCH_ORDER = {"exact": 0, "prefix": 1, "other": 2, None: 0}


def _match_kind(needle, names):
    words = [unicodedata.normalize("NFC", name).casefold() for name in names]
    if needle in words:
        return "exact"
    if any(word.startswith(needle) for word in words):
        return "prefix"
    if any(needle in word for word in words):
        return "other"
    return None


def _candidate(raw, cid, needle, concept, aliases, raw_names, fingerprints):
    """Cheap superset only. A match still needs visible sources and exact ranking."""
    if not needle:
        return True
    names = [raw, *aliases.get(cid, ())]
    if concept:
        names.extend((concept["display_name"], *concept["aliases"]))
    for fingerprint in fingerprints:
        names.extend(raw_names.get((fingerprint, raw), ()))
    return any(needle in unicodedata.normalize("NFC", name).casefold() for name in names)


def browse_tag_index(c, tx, projection_id, source, asset_id, q, cursor, limit, category=None, *, first_paint=False):
    pointer = c.tags.sources.pointer(tx)
    require(pointer["projection_id"] == projection_id, "QUERY_CONTEXT_CHANGED")
    scope = "PREDICTED" if source == "all" else "EFFECTIVE"
    fixed = source not in {"any", "all"}
    prediction, ids, _ = c.tag_projection.resolve_scope(
        tx,
        3,
        scope,
        {
            "selection": "FIXED_SOURCES" if fixed else "ALL_ACTIVE",
            "source_ids": [source] if fixed else [],
            "support": "ALL" if source == "all" else "ANY",
        },
        True,
    )
    revision = c.store.revision(tx, "tag_aliases")
    basis = checksum(
        [
            projection_id,
            source,
            asset_id,
            q,
            *([category] if category else []),
            revision,
            c.store.revision(tx),
            c.store.revision(tx, "asset_user"),
            c.store.revision(tx, "source_registry"),
            c.tag_governance.repo.read_integrity(tx),
        ]
    )
    offset = 0
    if cursor:
        digest, _, start = cursor.partition(":")
        require(digest == basis and start.isascii() and start.isdigit(), "CURSOR_STALE")
        offset = int(start)
    projection = c.tag_governance.projection(tx, paged=True)
    require(projection.get("format_version") == 3, "SOURCE_SET_UPGRADE_REQUIRED")
    cached = getattr(c.tag_governance, "_home_tag_index", None)
    cache_key = (projection_id, projection["checksum"], c.tag_governance.repo.read_integrity(tx))
    deferred = bool(first_paint and asset_id and not cursor and projection.get("load_assets")
                    and (not cached or cached[0] != cache_key))
    if deferred:
        index = None
        visible = tx.connection.execute(text(VISIBLE_IDS + " AND a.asset_id=:aid"), {"aid": asset_id}).first() is not None
        total = 0
        view = projection["data"]
    else:
        index, (visible, total) = published_masks(c, tx, projection)
        view = index.view
    concepts = {concept["concept_id"]: concept for concept in projection["data"]["concepts"]}
    observed_mask = visible
    if asset_id:
        require(not c.assets.detail(tx, asset_id)["hidden"], "NOT_FOUND", status=404)
        if index is not None:
            position = index.positions.get(asset_id)
            observed_mask = visible & (1 << position) if position is not None else 0
    raw_names = defaultdict(list)
    for record in c.tag_governance.user_aliases.raw_mappings(tx):
        raw_names[record["fingerprint"], record["raw_tag"]].append(record["name"])
    for sid in ids:
        fingerprint = view["source_views"][sid]["fingerprint"]
        names_by_label = candidate_names(tx, fingerprint)
        if names_by_label:
            for label in view["source_views"][sid]["labels"]:
                raw_names[fingerprint, label["name"]].extend(names_by_label.get(str(label["label_id"]), []))
    aliases = defaultdict(list)
    for row in c.tag_governance.user_aliases.rows(tx):
        aliases[row["concept_id"]].append(row["alias"])

    counts = index.scoped(prediction, ids) if index is not None else None
    needle = unicodedata.normalize("NFC", q.strip()).casefold()
    if asset_id and observed_mask and projection.get("load_assets"):
        # Point-read the selected picture, preserving cross-model suppression and conflicts.
        data = projection["load_assets"]([asset_id])
        point = prepare(data, list(data["source_views"]), prediction)
        observed = defaultdict(set)
        for sid, source_view in point["source_views"].items():
            for tag in source_view["assets"].get(asset_id, {}).get("predicted", ()):
                key = (unicodedata.normalize("NFC", tag["raw_tag"]), tag["category"], tag["concept_id"] or "")
                observed[key].add(sid)
    else:
        # Segmented masks assemble library-wide bitsets. Do not assemble
        # thousands of them for names that cannot match this suggestion.
        fingerprints = tuple(source["fingerprint"] for source in view["source_views"].values())
        observed = {} if not observed_mask else {
            key: sources
            for key, masks in index.observed.items()
            if (asset_id or not category or key[1] == category)
            and (asset_id or _candidate(key[0], key[2], needle, concepts.get(key[2]), aliases,
                                        raw_names, fingerprints))
            and (sources := [sid for sid, bits in masks.items() if bits & observed_mask])
        }
    items = []
    for (raw, row_category, cid), sources in observed.items():
        if category and row_category != category:
            continue
        concept = concepts.get(cid)
        translations = sorted(
            {n for sid in sources for n in raw_names[view["source_views"][sid]["fingerprint"], raw]}
        )
        name = concept["display_name"] if concept else next(iter(translations), "")
        alternative = list(
            dict.fromkeys(
                alias
                for alias in [
                    *(concept["aliases"] if concept else []),
                    *aliases[cid],
                    *translations,
                ]
                if alias not in (raw, name)
            )
        )
        match_kind = _match_kind(needle, [raw, name, *alternative]) if needle else None
        if needle and match_kind is None:
            continue
        field, value = ("canonical", concept["slug"]) if concept else ("raw_tag", raw)
        hits, unknown = counts.count_visible(field, value, scope, visible, total) if counts else (None, None)
        items.append(
            dict(
                raw_tag=raw,
                category=row_category,
                name=name,
                aliases=alternative,
                field=field,
                value=value,
                source_ids=sorted(sources),
                count=hits,
                unknown=unknown,
                match_kind=match_kind,
            )
        )
    items.sort(
        key=lambda item: (
            MATCH_ORDER[item["match_kind"]],
            -(item["count"] or 0),
            item["raw_tag"],
            item["category"],
            item["value"],
        )
    )
    common_unknown = items[0]["unknown"] if items else None
    if any(item["unknown"] != common_unknown for item in items):
        common_unknown = None
    return {
        "items": items[offset : offset + limit],
        "total_count": len(items),
        "next_cursor": f"{basis}:{offset + limit}" if offset + limit < len(items) else None,
        "projection_version": projection_id,
        "alias_revision": revision,
        "asset_tag_count": len(observed) if asset_id else None,
        "common_unknown": common_unknown,
        "coverage": index.coverage(asset_id) if asset_id and index else None,
        **({"counts_pending": True, "next_cursor": None} if deferred else {}),
    }
