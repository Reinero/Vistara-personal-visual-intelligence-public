import pytest

from pvi_core.evaluation.annotation import evaluate_development, validate_submission


def test_annotation_preserves_unknowns_and_requires_review():
    package = {
        "package_id": "p",
        "assets": [{"asset_id": "a"}, {"asset_id": "b"}],
        "queries": [{"query_id": "q"}],
    }
    state = {
        "package_id": "p",
        "qrels": {"q": {"a": "SKIP"}},
        "query_reviewed": ["q"],
        "clusters": {"a": "c", "b": "c"},
    }
    result = validate_submission(package, state)
    assert result["judged"] == 0 and result["unjudged"] == 1 and result["skipped"] == 1
    assert not result["relevance_complete"] and result["release_gate"] == "NOT_RUN"
    state["qrels"]["q"] = {"a": 2, "b": 0}
    assert validate_submission(package, state)["relevance_complete"]
    state["query_reviewed"] = []
    with pytest.raises(ValueError, match="reviewed"):
        validate_submission(package, state)


@pytest.mark.parametrize("grade", [True, -1, 3, None, "2"])
def test_annotation_rejects_invalid_grades(grade):
    package = {"package_id": "p", "assets": [{"asset_id": "a"}], "queries": [{"query_id": "q"}]}
    state = {"package_id": "p", "qrels": {"q": {"a": grade}}, "query_reviewed": ["q"], "clusters": {"a": "a"}}
    with pytest.raises(ValueError):
        validate_submission(package, state)


def test_development_evaluation_refuses_sealed_or_partial_annotations():
    package = {
        "package_id": "p",
        "split": "test",
        "dataset_version": "d",
        "assets": [{"asset_id": "a"}],
        "queries": [{"query_id": "q", "text": "sky"}],
    }
    state = {
        "package_id": "p",
        "qrels": {"q": {"a": 2}},
        "clusters": {"a": "c"},
        "query_reviewed": ["q"],
        "clusters_reviewed": True,
    }
    bundle = {
        "dataset_version": "d",
        "assets": package["assets"],
        "queries": package["queries"],
        "rankings": {"model": {"q": ["a"]}},
    }
    with pytest.raises(ValueError, match="locked plan"):
        evaluate_development(package, state, bundle)
    package["split"] = "development"
    result = evaluate_development(package, state, bundle)
    assert result["models"]["model"]["macro"]["ndcg"] == 1
    assert result["release_gate"] == "NOT_RUN"
    state["qrels"]["q"] = {}
    with pytest.raises(ValueError, match="Complete pool"):
        evaluate_development(package, state, bundle)
