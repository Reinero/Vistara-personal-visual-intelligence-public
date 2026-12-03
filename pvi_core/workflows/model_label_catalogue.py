"""Browse immutable model manifests with optional current publication counts."""

import json
from collections import Counter, defaultdict
from time import monotonic
from unicodedata import normalize

from sqlalchemy import text

from pvi_core.kernel.model_sources import source_identity
from pvi_core.kernel.tag_types import checksum, require
from pvi_core.kernel.types import PVIError
from pvi_core.taxonomy.multi_source_query import prepare


def candidate_names(tx, fingerprint):
    prefix = "catalogue_candidate_" + fingerprint + ":"
    return {
        key[len(prefix):]: json.loads(value)["names"]
        for key, value in tx.connection.execute(
            text("SELECT name,value FROM app_state WHERE name>=:lo AND name<:hi"),
            {"lo": prefix, "hi": prefix[:-1] + ";"}
        )
    }


def label_catalogue(c, tx, fingerprint, filters, cursor, limit):
    c.tags.available()
    manifest = c.taggers.manifest(tx, fingerprint)
    sid, _ = source_identity(manifest["tagger_id"])
    state = c.tags.sources.pointer(tx)
    member = next((m for m in state["members"] if m["source_id"] == sid), None)
    profile = c.tags.profile(tx, member["profile_id"]) if member else None
    vocab = (
        c.tags.vocabulary(tx, profile["vocabulary_version"])
        if profile and profile["fingerprint"] == fingerprint
        else None
    )
    concepts = {i["concept_id"]: i for i in c.tag_governance.concepts(tx)}
    revision = {k: c.store.revision(tx, k) for k in ("catalog", "asset_user", "taxonomy", "source_registry")}
    named = filters.get("match_names", False)
    aliases = defaultdict(list)
    candidates = {}
    confirmed = {}
    if named:
        confirmed = {
            r["label_id"]: r["name"]
            for r in c.tag_governance.user_aliases.raw_mappings(tx)
            if r["fingerprint"] == fingerprint
        }
        candidates = candidate_names(tx, fingerprint)
        revision["candidate_names"] = checksum(candidates)
        revision["tag_aliases"] = c.store.revision(tx, "tag_aliases")
        for alias in c.tag_governance.user_aliases.rows(tx):
            aliases[alias["concept_id"]].append(alias["alias"])
    rows = []
    q = normalize("NFC", filters["q"]) if filters["q"] else ""
    if named:
        q = q.casefold()
    mapping = vocab["mappings"] if vocab else {}
    for label in manifest["label_data"]:
        cid = mapping.get(label["label_id"])
        concept = concepts.get(cid)
        if filters["category"] is not None and label["category"] != filters["category"]:
            continue
        names = []
        if named and concept:
            names = list(dict.fromkeys([concept["display_name"], *concept["aliases"], *aliases[cid]]))
        if str(label["label_id"]) in confirmed:
            names = list(dict.fromkeys([*names, confirmed[str(label["label_id"])]]))
        kind = None
        if q:
            words = [normalize("NFC", word) for word in [label["name"], *names]]
            if named:
                words = [word.casefold() for word in words]
            if q in words:
                kind = "exact"
            elif not filters["exact"] and any(word.startswith(q) for word in words):
                kind = "prefix"
            elif not filters["exact"] and any(q in word for word in words):
                kind = "other"
            elif named and any(
                (q == normalized if filters["exact"] else q in normalized)
                for word in candidates.get(str(label["label_id"]), [])
                for normalized in [normalize("NFC", word).casefold()]
            ):
                kind = "candidate"
            else:
                continue
        if filters["mapped"] is not None and bool(cid) != filters["mapped"]:
            continue
        rows.append(
            {
                "label_id": label["label_id"],
                "raw_tag": label["name"],
                "category": label["category"],
                "concept": concept,
                **(
                    {
                        "names": names,
                        "match_kind": kind,
                        "candidate_names": candidates.get(str(label["label_id"]), []),
                    }
                    if named
                    else {}
                ),
            }
        )
    counts = examples = None
    coverage = {"status": "NOT_REQUESTED"}
    if filters["include_hits"] or filters["sort"] == "hits":
        counts, examples, coverage = published_counts(c, tx, state, sid, vocab)
    effective_sort = "hits" if filters["sort"] == "hits" and counts is not None else "manifest"
    if effective_sort == "hits":
        rows.sort(key=lambda row: -counts[row["label_id"]])  # Manifest order breaks ties.
    if named and q:
        order = {"exact": 0, "prefix": 1, "other": 2, "candidate": 3}
        rows.sort(key=lambda row: order[row["match_kind"]])
    signature = checksum(
        [
            c.store.local_user(tx),
            fingerprint,
            filters,
            state["projection_id"],
            state["source_set_id"],
            revision,
            effective_sort,
        ]
    )
    start = 0
    if cursor:
        try:
            sig, offset = cursor.split(":")
            start = int(offset)
        except ValueError as exc:
            raise PVIError("INVALID_CURSOR", "分页游标无效", 400) from exc
        require(sig == signature and start > 0, "CURSOR_STALE", "词表或当前发布已变化，请从第一页重新读取")
    items = rows[start : start + limit]
    for row in items:
        row.update(
            hits=counts[row["label_id"]] if counts is not None else None,
            examples=examples.get(row["label_id"], []) if examples is not None else None,
        )
    return {
        "source_id": sid,
        "model": manifest["tagger_id"],
        "model_revision": manifest["revision"],
        "fingerprint": fingerprint,
        "label_manifest_hash": manifest["labels"]["sha256"],
        "vocabulary_version": vocab["version"] if vocab else None,
        "namespace": vocab["namespace"] if vocab else None,
        "projection_id": state["projection_id"],
        "manifest_count": len(manifest["label_data"]),
        "count": len(rows),
        "coverage": coverage,
        "effective_sort": effective_sort,
        **({"alias_revision": revision["tag_aliases"]} if named else {}),
        "items": items,
        "next_cursor": f"{signature}:{start + limit}" if start + limit < len(rows) else None,
    }


def published_counts(c, tx, state, sid, vocab):
    if not vocab or not state["projection_id"]:
        return None, None, {"status": "UNKNOWN", "reason": "SOURCE_NOT_PUBLISHED"}
    if (
        not c.tag_governance.projection_status(tx)["current"]
        or c.tags.sources.get(tx, sid)["state"] != "AVAILABLE"
    ):
        return None, None, {"status": "UNKNOWN", "reason": "PROJECTION_NOT_CURRENT"}
    visible = c.assets.list_assets(tx, [], False, "imported_desc", None, 10000)
    if visible["next_cursor"]:
        return None, None, {"status": "UNKNOWN", "reason": "COUNT_BUDGET_EXCEEDED"}
    deadline = monotonic() + 2
    current = c.tag_governance.projection(tx, paged=True)
    load = current.get("load_assets")
    projection = load(asset["asset_id"] for asset in visible["items"]) if load else current["data"]
    if sid not in projection.get("source_views", {}):
        return None, None, {"status": "UNKNOWN", "reason": "SOURCE_SET_REQUIRED"}
    rows = prepare(projection, [sid], None)["source_views"][sid]["assets"]
    counts, examples = Counter(), {}
    ready = 0
    for asset in visible["items"]:
        if monotonic() >= deadline:
            return None, None, {"status": "UNKNOWN", "reason": "COUNT_BUDGET_EXCEEDED"}
        row = rows.get(asset["asset_id"], {})
        if not row.get("ready"):
            continue
        ready += 1
        labels = {tag["label_id"] for tag in row["predicted"]}
        counts.update(labels)
        for identity in labels:
            sample = examples.setdefault(identity, [])
            if len(sample) < 3:
                sample.append({"asset_id": asset["asset_id"], "display_name": asset["display_name"]})
    coverage = {
        "status": "COMPLETE" if ready == len(visible["items"]) else "PARTIAL",
        "ready_assets": ready,
        "visible_assets": len(visible["items"]),
    }
    return counts, examples, coverage
