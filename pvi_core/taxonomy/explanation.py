"""Explain only satisfied branches using the same predicate truth function."""

import unicodedata

from pvi_core.kernel.tag_types import canonical


def explain(governance, data, asset, expression, scope, context=None):
    if "resolved_source_ids" in data:
        from pvi_core.taxonomy.multi_source_query import explain as multi_explain
        return multi_explain(governance, data, asset, expression, scope, context)
    row = data["assets"].get(asset["asset_id"], {})
    concepts = {c["slug"]: c for c in data["concepts"]}

    def walk(node):
        if node is None:
            return {"kind": "all", "truth": True, "evidence": []}
        truth = governance.match(data, asset, {"root": node}, scope, context)
        result = {**node, "truth": truth, "evidence": []}
        if node["kind"] == "predicate" and truth is True:
            cid = (
                concepts.get(node["value"], {}).get("concept_id")
                if node["field"] in {"canonical", "tag", "character", "copyright", "artist"}
                else None
            )
            key = canonical({"concept_id": cid}) if cid else None
            if key in row.get("confirmed", []):
                result["evidence"].append(
                    {
                        "origin": "HUMAN",
                        "concept_id": cid,
                        "concept_slug": concepts[node["value"]]["slug"],
                        "display_name": concepts[node["value"]].get(
                            "display_name", concepts[node["value"]]["slug"]
                        ),
                        "score": None,
                        "event_ids": row.get("confirmed_events", {}).get(key, []),
                    }
                )
            if scope == "EFFECTIVE":
                for tag in row.get("predicted", []):
                    if (cid and tag["concept_id"] == cid) or (
                        node["field"] == "raw_tag"
                        and unicodedata.normalize("NFC", tag["raw_tag"]) == node["value"]
                    ):
                        result["evidence"].append({"origin": "MODEL", **tag})
        elif node["kind"] == "not":
            # A negative proof is not a positive observation; preserve the tested truth.
            result["child"] = walk(node["child"])
        elif node["kind"] == "group":
            result["children"] = [walk(child) for child in node["children"]]
            if truth is True:
                result["evidence"] = [
                    e for child in result["children"] if child["truth"] is True for e in child["evidence"]
                ]
        return result

    proof = walk(expression["root"])
    evidence = {canonical(e): e for e in proof["evidence"]}
    return {
        "matched_evidence": list(evidence.values()),
        "match_explanation": proof,
        "projection_coverage": "READY" if row.get("ready") else row.get("coverage_state", "UNPROCESSED"),
    }
