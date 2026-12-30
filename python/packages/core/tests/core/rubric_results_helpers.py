# Copyright (c) Microsoft. All rights reserved.

"""Helpers for rubric assertion tests."""

from __future__ import annotations

from agent_framework._evaluation import EvalItemResult, EvalResults, EvalScoreResult


def _rubric_results(
    *scores_per_item: list[EvalScoreResult],
    sub_results: dict[str, EvalResults] | None = None,
) -> EvalResults:
    """Build EvalResults with scores for rubric assertion tests."""
    items = [
        EvalItemResult(item_id=f"item-{i}", status="pass", scores=scores) for i, scores in enumerate(scores_per_item)
    ]
    return EvalResults(
        provider="test",
        eval_id="ev1",
        run_id="run1",
        result_counts={"passed": len(items), "failed": 0, "errored": 0, "total": len(items)},
        items=items,
        sub_results=sub_results,
    )
