"""D3 query scope and per-atom strong Kleene aggregation. No SQL or inference."""

import unicodedata

from pvi_core.kernel.tag_types import canonical, require
from pvi_core.taxonomy.query_language import evaluate


def validate_scope(version, scope, prediction):
    if version != 3 or scope == "CONFIRMED":
        require(prediction is None, "QUERY_VERSION_CONFLICT", status=422)
        return None
    require(
        isinstance(prediction, dict) and set(prediction) == {"selection", "source_ids", "support"},
        "QUERY_SCOPE_INVALID",
        status=422,
    )
    ids = prediction["source_ids"]
    require(
        isinstance(prediction["selection"], str)
        and prediction["selection"] in {"ALL_ACTIVE", "FIXED_SOURCES"}
        and isinstance(prediction["support"], str)
        and prediction["support"] in {"ANY", "ALL"}
        and isinstance(ids, list)
        and all(isinstance(i, str) for i in ids)
        and len(ids) == len(set(ids))
        and len(ids) <= 2
        and (bool(ids) == (prediction["selection"] == "FIXED_SOURCES")),
        "QUERY_SCOPE_INVALID",
        status=422,
    )
    return {**prediction, "source_ids": sorted(ids)}


def aggregate(values, support):
    if support == "ALL":
        return False if False in values else None if None in values else True
    return True if True in values else None if None in values else False


def prepare(data, ids, prediction):
    """Apply global published conflicts before selecting sources; never compare scores."""
    views = {}
    source_views = data.get("source_views", {})
    groups = data.get("conflict_groups", [])
    for sid, source in source_views.items():
        rows = {}
        for aid, row in source["assets"].items():
            if not row["suppressed"] and not groups:
                rows[aid] = row
                continue

            # Old raw suppression remains raw even when a vocabulary maps it to a concept.
            def suppressed(tag):
                return (
                    canonical(
                        {
                            "namespace": unicodedata.normalize("NFC", source["namespace"]),
                            "raw_category": unicodedata.normalize("NFC", tag["category"]),
                            "raw_tag": unicodedata.normalize("NFC", tag["raw_tag"]),
                        }
                    )
                    in row["suppressed"]
                )

            rejected = [t for t in row["predicted"] if suppressed(t)]
            rows[aid] = {
                **row,
                "predicted": [t for t in row["predicted"] if not suppressed(t)],
                "suppressed_evidence": rejected,
                "conflict_evidence": [],
            }
        views[sid] = {**source, "assets": rows}
    aids = set(data.get("confirmed_view", data)["assets"]) if groups else ()
    for aid in aids:
        supported = {
            t["concept_id"]
            for s in views.values()
            for t in s["assets"].get(aid, {}).get("predicted", [])
            if t["concept_id"]
        }
        conflicts = {
            cid
            for group in data.get("conflict_groups", [])
            if len(supported.intersection(group)) > 1
            for cid in group
        }
        for source in views.values():
            row = source["assets"].get(aid)
            if row is None:
                continue
            rejected = [t for t in row["predicted"] if t["concept_id"] in conflicts]
            row["conflict_evidence"] = rejected
            row["predicted"] = [t for t in row["predicted"] if t["concept_id"] not in conflicts]
            row["conflict_concepts"] = sorted(set(row["conflict_concepts"]) | conflicts)
            row["conflict_raw"] = sorted(set(row["conflict_raw"]) | {t["raw_tag"] for t in rejected})
    confirmed = data.get("confirmed_view", data)
    return {
        **confirmed,
        "source_views": {sid: views[sid] for sid in ids},
        "resolved_source_ids": ids,
        "prediction_scope": prediction,
        "source_set_id": data.get("source_set_id"),
        "members": data.get("members", []),
    }


def match_context(data):
    from pvi_core.taxonomy.governance import TagGovernance

    confirmed = {k: v for k, v in data.items() if k != "resolved_source_ids"}
    return {
        "confirmed": TagGovernance.match_context(confirmed),
        "sources": {sid: TagGovernance.match_context(s) for sid, s in data["source_views"].items()},
    }


def truths(g, data, asset, node, context):
    return {
        sid: source_truth(g, source, asset, node, context["sources"][sid])
        for sid, source in data["source_views"].items()
    }


def source_truth(g, source, asset, node, context):
    if "vocabulary" not in source or node["field"] in {"user", "source"}:
        return g.match(source, asset, {"root": node}, "PREDICTED", context)
    row = source["assets"].get(asset["asset_id"], {})
    raw = node["field"] == "raw_tag"
    value = node["value"]
    concept = context["concepts"].get(value) if not raw else None
    cid = concept["concept_id"] if concept else None
    if any(
        (unicodedata.normalize("NFC", t["raw_tag"]) == value if raw else t["concept_id"] == cid)
        for t in row.get("predicted", [])
    ):
        return True
    suppressed = set(row.get("suppressed", []))
    if cid and canonical({"concept_id": cid}) in suppressed:
        return False
    if "labels_by_raw" not in context:
        by_raw, by_concept = {}, {}
        mappings = source["vocabulary"]["mappings"]
        for label in source["labels"]:
            by_raw.setdefault(unicodedata.normalize("NFC", label["name"]), []).append(label)
            mapped = mappings.get(label["label_id"])
            if mapped:
                by_concept.setdefault(mapped, []).append(label)
        context.update(labels_by_raw=by_raw, labels_by_concept=by_concept)
    labels = context["labels_by_raw"].get(value, []) if raw else context["labels_by_concept"].get(cid, [])
    conflict = value in row.get("conflict_raw", []) if raw else cid in row.get("conflict_concepts", [])
    values = []
    for label in labels:
        target = canonical(
            {
                "namespace": unicodedata.normalize("NFC", source["namespace"]),
                "raw_category": unicodedata.normalize("NFC", label["category"]),
                "raw_tag": unicodedata.normalize("NFC", label["name"]),
            }
        )
        mapped = source["vocabulary"]["mappings"].get(label["label_id"])
        if target in suppressed or (mapped and canonical({"concept_id": mapped}) in suppressed):
            values.append(False)
        elif conflict:
            values.append(None)
        elif label["category"] not in source["profile"]["policy"]["enabled_categories"] or not row.get(
            "ready"
        ):
            values.append(None)
        else:
            values.append(False)
    return aggregate(values, "ANY") if values else None


def match(g, data, asset, expression, scope, context=None):
    context = context or match_context(data)
    confirmed = {k: v for k, v in data.items() if k != "resolved_source_ids"}

    def atom(field, value):
        node = {"kind": "predicate", "field": field, "value": value}
        fact = g.match(confirmed, asset, {"root": node}, "CONFIRMED", context["confirmed"])
        if field in {"user", "source"} or scope == "CONFIRMED":
            return fact
        if scope == "EFFECTIVE" and fact:
            return True
        values = list(truths(g, data, asset, node, context).values())
        return aggregate(values, data["prediction_scope"]["support"]) if values else None

    return evaluate(expression["root"], atom)


def explain(g, data, asset, expression, scope, context=None):
    from pvi_core.taxonomy.explanation import explain as legacy_explain

    context = context or match_context(data)
    confirmed = {k: v for k, v in data.items() if k != "resolved_source_ids"}
    concepts = {c["slug"]: c["concept_id"] for c in data["concepts"]}

    def walk(node):
        if node is None:
            return {"kind": "all", "truth": True, "evidence": []}
        truth = match(g, data, asset, {"root": node}, scope, context)
        result = {**node, "truth": truth, "evidence": []}
        if node["kind"] == "predicate":
            if scope != "PREDICTED":
                result["evidence"] = legacy_explain(
                    g, confirmed, asset, {"root": node}, "CONFIRMED", context["confirmed"]
                )["matched_evidence"]
            values = (
                truths(g, data, asset, node, context)
                if scope != "CONFIRMED" and node["field"] != "user"
                else {}
            )
            result.update(
                source_truths=values,
                support_count=sum(v is True for v in values.values()),
                support_denominator=len(values),
                unknown_source_ids=[s for s, v in values.items() if v is None],
            )
            cid = concepts.get(node["value"]) if node["field"] != "raw_tag" else None
            details = []
            for sid, source in data["source_views"].items() if values else []:
                row = source["assets"].get(asset["asset_id"], {})
                for key, reason in (
                    ("predicted", None),
                    ("suppressed_evidence", "SUPPRESSED"),
                    ("conflict_evidence", "CONFLICT"),
                ):
                    for tag in row.get(key, []):
                        if (cid and tag["concept_id"] == cid) or (
                            node["field"] == "raw_tag"
                            and unicodedata.normalize("NFC", tag["raw_tag"]) == node["value"]
                        ):
                            entry = {
                                "origin": "MODEL",
                                **tag,
                                "source_id": sid,
                                "profile_id": source["profile_id"],
                                "namespace": source["namespace"],
                                "fingerprint": source["fingerprint"],
                                "threshold": source["profile"]["policy"]["thresholds"][tag["category"]],
                                "reason_code": reason,
                            }
                            details.append(entry)
                            if reason is None and truth is True:
                                result["evidence"].append(entry)
            result["source_evidence"] = details
            result["source_reasons"] = {
                sid: {
                    "suppression_targets": s["assets"].get(asset["asset_id"], {}).get("suppressed", []),
                    "conflict_raw": s["assets"].get(asset["asset_id"], {}).get("conflict_raw", []),
                    "conflict_concepts": s["assets"].get(asset["asset_id"], {}).get("conflict_concepts", []),
                }
                for sid, s in data["source_views"].items()
                if sid in values
            }
            if truth is not True:
                result["evidence"] = []
        elif node["kind"] == "not":
            result["child"] = walk(node["child"])
        else:
            result["children"] = [walk(n) for n in node["children"]]
            if truth is True:
                result["evidence"] = [
                    e for child in result["children"] if child["truth"] is True for e in child["evidence"]
                ]
        return result

    proof = walk(expression["root"])
    return {
        "matched_evidence": list({canonical(e): e for e in proof["evidence"]}.values()),
        "match_explanation": proof,
        "projection_coverage": {
            sid: "READY"
            if s["assets"].get(asset["asset_id"], {}).get("ready")
            else s["assets"].get(asset["asset_id"], {}).get("coverage_state", "UNPROCESSED")
            for sid, s in data["source_views"].items()
        },
    }


def expression_atoms(node):
    if node is None:
        return []
    if node["kind"] == "predicate":
        return [node]
    if node["kind"] == "not":
        return expression_atoms(node["child"])
    return [atom for child in node["children"] for atom in expression_atoms(child)]


def statistics(data, allowed, expression):
    sources = []
    ready = {a["asset_id"]: 0 for a in allowed}
    conflicts = set()

    tested = expression_atoms(expression["root"])
    concepts = {c["slug"]: c["concept_id"] for c in data["concepts"]}
    for sid, source in data["source_views"].items():
        counts = dict(READY=0, FAILED=0, UNSUPPORTED=0, UNPROCESSED=0)
        for asset in allowed:
            aid = asset["asset_id"]
            row = source["assets"].get(aid, {})
            state = "READY" if row.get("ready") else row.get("coverage_state", "UNPROCESSED")
            counts[state if state in counts else "UNPROCESSED"] += 1
            ready[aid] += int(bool(row.get("ready")))
            if any(
                (
                    a["value"] in row.get("conflict_raw", [])
                    if a["field"] == "raw_tag"
                    else concepts.get(a["value"]) in row.get("conflict_concepts", [])
                )
                for a in tested
                if a["field"] != "user"
            ):
                conflicts.add(aid)
        sources.append({"source_id": sid, **counts})
    n = len(sources)
    return {
        "sources": sources,
        "total_assets": len(allowed),
        "total_pairs": len(allowed) * n,
        "ready_pairs": sum(ready.values()),
        "all_sources_ready": sum(v == n for v in ready.values()) if n else 0,
        "any_source_ready": sum(v > 0 for v in ready.values()),
        "conflict_count": len(conflicts),
    }
