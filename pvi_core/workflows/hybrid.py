from pvi_core.kernel.tag_types import require
from pvi_core.taxonomy.explanation import explain


class HybridSearch:
    def __init__(self, store, visual, tags, governance, exposure):
        self.store, self.visual, self.tags, self.g, self.exposure = store, visual, tags, governance, exposure

    def query(self, mode, body):
        text, soft, hard = (
            (body.get(key) or "").strip() or None for key in ("text", "tag_query", "filter_query")
        )
        reference = body.get("asset_id")
        require(any(v and v.strip() for v in (text, soft, hard)) or reference, "VALIDATION_ERROR", status=422)
        require(not (text and reference), "VALIDATION_ERROR", status=422)
        scope = self.g.mode(body.get("query_schema_version", 1), body.get("label_scope"))
        version = body.get("query_schema_version", 1)
        prediction = body.get("prediction_scope")
        with self.store.read() as tx:
            _, _, source_meta = self.tags.resolve_scope(tx, version, scope, prediction, False)
        context = {
            "library_ids": body.get("library_ids", []),
            "include_hidden": body.get("include_hidden", False),
            "sort": "imported_desc",
        }
        k = body.get("top_k", 20)
        if not soft and not hard:
            self.exposure([text])
            result = self.visual.query(
                text,
                reference,
                max(100, 5 * k),
                context["library_ids"],
                context["include_hidden"],
                body.get("exclude_self", True),
            )
            with self.store.read() as tx:
                require(
                    self.store.revision(tx) == result["catalog_revision"]
                    and self.store.active(tx)["artifact_id"] == result["generation_id"],
                    "QUERY_CONTEXT_CHANGED",
                )
            hits = [
                {
                    **hit,
                    "channel_ranks": {"visual": hit["visual_rank"], "tags": None},
                    "fusion_rank": hit["visual_rank"],
                    "fusion_score": 1 / (60 + hit["visual_rank"]),
                    "matched_evidence": [],
                }
                for hit in result["results"][:k]
            ]
            return result | {
                **source_meta,
                "mode": mode,
                "search_version": "rrf60-effective-v2",
                "results": hits,
                "returned_count": len(hits),
                "query_schema_version": body.get("query_schema_version", 1),
                "label_scope": scope,
                "prediction_profile_id": None,
                "policy_checksum": None,
                "coverage_summary": None,
            }
        with self.store.read() as tx:
            allowed = self.tags.query(
                tx,
                hard or "",
                context,
                body.get("query_schema_version", 1),
                scope,
                limit=100000,
                explanations=False,
                prediction_scope=prediction,
                read_cache=(read_cache := {}),
            )
            tagged = (
                self.tags.query(
                    tx,
                    soft,
                    context,
                    body.get("query_schema_version", 1),
                    scope,
                    limit=100000,
                    explanations=False,
                    prediction_scope=prediction,
                    read_cache=read_cache,
                )
                if soft
                else None
            )
            projection, data, source_meta = self.tags.query_data(
                tx,
                version,
                scope,
                prediction,
                self.tags.uses_model(allowed["normalized_expression"]["root"])
                or bool(tagged and self.tags.uses_model(tagged["normalized_expression"]["root"])),
                read_cache,
            )
            if version == 3:
                from pvi_core.taxonomy.multi_source_query import statistics

                universe = self.tags.query(
                    tx,
                    "",
                    context,
                    version,
                    scope,
                    limit=100000,
                    explanations=False,
                    prediction_scope=prediction,
                    read_cache=read_cache,
                )
                roots = [
                    r["normalized_expression"]["root"]
                    for r in (allowed, tagged)
                    if r and r["normalized_expression"]["root"]
                ]
                coverage = (
                    statistics(
                        data, universe["items"], {"root": {"kind": "group", "op": "OR", "children": roots}}
                    )
                    if any(self.tags.uses_model(root) for root in roots)
                    else None
                )
                source_meta.update(
                    source_coverage=coverage,
                    source_coverage_reason=None if coverage else "NO_MODEL_ATOMS",
                    conflict_count=coverage["conflict_count"] if coverage else 0,
                    filter_unknown_count=allowed["unknown_count"],
                    tag_query_unknown_count=tagged["unknown_count"] if tagged else None,
                )
            index = self.store.active(tx)
        lookup = {a["asset_id"]: a for a in allowed["items"]}
        if reference and body.get("exclude_self", True):
            lookup.pop(reference, None)
        tag_ids = set(a["asset_id"] for a in tagged["items"]) & lookup.keys() if tagged else set()
        visual = None
        if text or reference:
            visual = self.visual.query(
                text,
                reference,
                max(100, 5 * k),
                context["library_ids"],
                context["include_hidden"],
                body.get("exclude_self", True),
                allowed_ids=set(lookup),
            )
            require(
                visual["catalog_revision"] == allowed["catalog_revision"]
                and visual["generation_id"] == index["artifact_id"],
                "QUERY_CONTEXT_CHANGED",
            )
        visual_hits = {a["asset_id"]: a for a in visual["results"]} if visual else {}
        candidates = (set(visual_hits) | tag_ids) if (visual or tagged) else set(lookup)
        if mode in {"visual", "similar"}:
            candidates = set(visual_hits)

        def score(aid):
            rank = visual_hits.get(aid, {}).get("visual_rank")
            return (1 / (60 + rank) if rank else 0) + (1 / 61 if aid in tag_ids else 0)

        ordered = sorted(candidates, key=lambda a: (-score(a), a))[:k]
        results = []
        match_context = self.g.match_context(data)
        for rank, aid in enumerate(ordered, 1):
            asset = lookup[aid]
            hard_proof = explain(self.g, data, asset, allowed["normalized_expression"], scope, match_context)
            soft_proof = (
                explain(self.g, data, asset, tagged["normalized_expression"], scope, match_context)
                if tagged and aid in tag_ids
                else None
            )
            evidence = hard_proof["matched_evidence"] + (soft_proof["matched_evidence"] if soft_proof else [])
            from pvi_core.kernel.tag_types import canonical

            evidence = list({canonical(e): e for e in evidence}.values())
            vrank = visual_hits.get(aid, {}).get("visual_rank")
            results.append(
                {
                    **asset,
                    **hard_proof,
                    "matched_evidence": evidence,
                    "tag_explanation": soft_proof["match_explanation"] if soft_proof else None,
                    "semantic_score": visual_hits.get(aid, {}).get("semantic_score"),
                    "visual_rank": vrank,
                    "tag_rank": 1 if aid in tag_ids else None,
                    "fusion_rank": rank if mode == "hybrid" else None,
                    "fusion_score": score(aid) if mode == "hybrid" else None,
                    "channel_ranks": {"visual": vrank, "tags": 1 if aid in tag_ids else None},
                    "personal_rank": None,
                    "preference_utility": None,
                }
            )
        self.exposure(
            [text, soft, hard, allowed["canonical_text"], tagged["canonical_text"] if tagged else None]
        )
        with self.store.read() as tx:
            self.tags.verify_result(tx, allowed)
            if tagged:
                self.tags.verify_result(tx, tagged)
            if visual:
                require(self.store.active(tx) == index, "QUERY_CONTEXT_CHANGED")
        return {k: v for k, v in allowed.items() if k not in {"items", "next_cursor"}} | {
            **source_meta,
            "mode": mode,
            "search_version": "rrf60-effective-v2" if mode == "hybrid" else "filtered-cosine-v2",
            "generation_id": visual["generation_id"] if visual else None,
            "encoder_fingerprint": visual["encoder_fingerprint"] if visual else None,
            "results": results,
            "returned_count": len(results),
            "candidate_count": len(candidates),
            "warnings": visual["warnings"] if visual else [],
            "tag_query": tagged["canonical_text"] if tagged else None,
        }
