from pvi_core.workflows.tag_query_pages import stream_page


def test_streamed_three_value_query_pages_across_legacy_candidate_limit():
    size = 120_010
    source_id = "source"
    tested = {"kind": "predicate", "field": "raw_tag", "value": "blue"}
    data = {
        "concepts": [],
        "prediction_scope": {"support": "ANY"},
        "assets": {},
        "source_views": {
            source_id: {
                "namespace": "source",
                "vocabulary": {"mappings": {}},
                "profile": {"policy": {"enabled_categories": ["general"]}},
                "labels": [{"name": "blue", "category": "general", "label_id": "1"}],
                "assets": {
                    str(i): {
                        "ready": True,
                        "predicted": [{"raw_tag": "blue", "concept_id": ""}] if i % 2 == 0 else [],
                    }
                    for i in range(size)
                    if i % 5
                },
            }
        },
    }
    expected = [str(i) for i in range(size) if i % 5 and i % 2 == 0]
    page, offset, count, unknown, info = stream_page(
        ({"asset_id": str(i)} for i in range(size)),
        {},
        data,
        {"root": tested},
        "EFFECTIVE",
        offset=120_000,
        limit=42,
        clamp=True,
        deadline=None,
        model_atoms=True,
    )
    assert (count, unknown) == (len(expected), (size + 4) // 5)
    assert offset == (len(expected) - 1) // 42 * 42
    assert [a["asset_id"] for a in page] == expected[offset:]
    assert info["ready_pairs"] == size - unknown
    assert info["sources"] == [
        {"source_id": source_id, "READY": size - unknown, "FAILED": 0, "UNSUPPORTED": 0, "UNPROCESSED": unknown}
    ]
