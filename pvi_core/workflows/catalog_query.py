"""Compose catalog filters and the existing tag truth engine without changing either owner."""

from pvi_core.assets.query_types import BrowseFilters
from pvi_core.kernel.tag_types import require

EMPTY_EXPRESSION = {"ast_version": 1, "tag_source": None, "root": None}


class CatalogQuery:
    def __init__(self, store, assets, tags):
        self.store, self.assets, self.tags = store, assets, tags

    def execute(
        self,
        tx,
        body,
        *,
        expression=None,
        navigation=None,
        candidate_ids=None,
        empty_scope=False,
        deadline=None,
        explanations=True,
    ):
        filters = BrowseFilters.model_validate(body["filters"])
        text = (body.get("filter_query") or "").strip()
        has_tags = bool(text) or (expression is not None and expression["root"] is not None)
        tag_status = body.get("tag_status") or body.get("label_presence")
        order_by_tags = body.get("order_by_tags", False) or any(key.startswith("tags_") for key in filters.sort_keys)
        if tag_status or order_by_tags:
            require(
                body.get("query_schema_version", 3) == 3 and body.get("label_scope") != "CONFIRMED",
                "QUERY_SCOPE_INVALID",
                status=422,
            )
        if has_tags or tag_status or order_by_tags:
            result = self.tags.query(
                tx,
                text if expression is None else None,
                {
                    "library_ids": filters.library_ids,
                    "include_hidden": False,
                    "sort": filters.sort,
                    "browse_filters": filters.model_dump(mode="json"),
                    **({"tag_status": tag_status} if tag_status else {}),
                    **({"label_presence": body["label_presence"]} if body.get("label_presence") else {}),
                    **({"order_by_tags": True} if order_by_tags else {}),
                },
                body.get("query_schema_version", 3),
                body.get("label_scope", "EFFECTIVE"),
                body.get("cursor"),
                body.get("limit", 50),
                expression=expression,
                explanations=explanations,
                prediction_scope=body.get("prediction_scope"),
                navigation=navigation,
                candidate_ids=candidate_ids,
                empty_scope=empty_scope,
                deadline=deadline,
                page_offset=body.get("page_offset"),
            )
            return result | {
                "query_kind": "TAGGED_CATALOG",
                "total_count": result["count"],
                "store_id": self.store.local_user(tx),
                "catalog": result["catalog_revision"],
                "asset_user": result["asset_user_revision"],
            }
        query = filters.model_dump() | {"cursor": body.get("cursor"), "limit": body.get("limit", 50),
                                        "page_offset": body.get("page_offset")}
        if empty_scope:
            require(navigation is None, "NAVIGATION_CURRENT_UNAVAILABLE")
            require(not query["cursor"], "CURSOR_STALE")
            result = {
                "items": [],
                "total_count": 0,
                "next_cursor": None,
                "page_offset": 0,
                "store_id": self.store.local_user(tx),
                "catalog": self.store.revision(tx),
                "asset_user": self.store.revision(tx, "asset_user"),
            }
        elif navigation is not None:
            result = self.assets.browse_navigation(tx, query, navigation)
        elif candidate_ids is not None:
            result = self.assets.browse_candidates(tx, query, candidate_ids)
        else:
            result = self.assets.browse(tx, query)
        return result | {
            "query_kind": "CATALOG",
            "count": result["total_count"],
            "unknown_count": 0,
            "query_schema_version": body.get("query_schema_version", 3),
            "label_scope": body.get("label_scope", "EFFECTIVE"),
            "prediction_scope": body.get("prediction_scope"),
            "canonical_text": "",
            "normalized_expression": EMPTY_EXPRESSION,
            "catalog_revision": result["catalog"],
            "asset_user_revision": result["asset_user"],
            "capability_revision": self.store.revision(tx, "capability"),
        }

    def verify_result(self, tx, result):
        if result["query_kind"] == "TAGGED_CATALOG":
            self.tags.verify_result(tx, result)
        else:
            require(
                self.store.revision(tx) == result["catalog_revision"]
                and self.store.revision(tx, "asset_user") == result["asset_user_revision"]
                and self.store.revision(tx, "capability") == result["capability_revision"],
                "QUERY_CONTEXT_CHANGED",
            )
