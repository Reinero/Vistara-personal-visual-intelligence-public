"""Pure M0 retrieval metrics. No image model or ground truth is invented here."""

import math


def evaluate(rankings: dict[str, list[str]], qrels: dict[str, dict[str, int]], k=10):
    if k < 1:
        raise ValueError("k must be positive")
    results = []
    no_relevant = []
    for query_id, labels in qrels.items():
        if any(grade not in (0, 1, 2) for grade in labels.values()):
            raise ValueError("Relevance grades must be 0, 1 or 2")
        ranked = rankings.get(query_id, [])[:k]
        if len(set(ranked)) != len(ranked):
            raise ValueError("Duplicate result asset ID")
        if any(asset not in labels for asset in ranked):
            raise ValueError("Unjudged result: do not treat unknown relevance as zero")
        relevant = sum(g >= 1 for g in labels.values())
        if not relevant:
            no_relevant.append(query_id)
            continue
        grades = [labels[a] for a in ranked]
        dcg = sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(grades))
        ideal = sum(
            (2**g - 1) / math.log2(i + 2) for i, g in enumerate(sorted(labels.values(), reverse=True)[:k])
        )
        recall = sum(g >= 1 for g in grades) / relevant
        results.append(
            {
                "query_id": query_id,
                "ndcg": dcg / ideal,
                "recall": recall,
                "attainable_recall_ratio": recall / min(1, k / relevant),
                "mrr": next((1 / (i + 1) for i, g in enumerate(grades) if g >= 1), 0),
            }
        )
    return {
        "k": k,
        "queries": results,
        "no_relevant_queries": no_relevant,
        "macro": {
            m: sum(r[m] for r in results) / len(results) if results else None
            for m in ("ndcg", "recall", "attainable_recall_ratio", "mrr")
        },
    }
