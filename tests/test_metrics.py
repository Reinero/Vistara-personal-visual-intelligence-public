import pytest

from pvi_core.evaluation.retrieval import evaluate


def test_perfect_ranking_with_50_relevant_images():
    result = evaluate({"q": [str(i) for i in range(10)]}, {"q": {str(i): 1 for i in range(50)}})
    assert result["macro"]["recall"] == 0.2
    assert result["macro"]["attainable_recall_ratio"] == 1
    assert result["macro"]["ndcg"] == 1


def test_unjudged_is_not_zero_and_empty_queries_separate():
    with pytest.raises(ValueError, match="Unjudged"):
        evaluate({"q": ["unknown"]}, {"q": {"a": 1}})
    result = evaluate({"q": ["a"]}, {"q": {"a": 0}})
    assert result["no_relevant_queries"] == ["q"]
    assert result["macro"]["ndcg"] is None
