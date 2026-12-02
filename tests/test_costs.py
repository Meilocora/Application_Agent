"""Tests for the cost tracking per workflow. Prices are patched, so the tests don't change with OpenAI's prices."""

import asyncio
from types import SimpleNamespace

import pytest
from agents import Usage
from openai.types.responses.response_usage import InputTokensDetails

from application_agent import costs
from application_agent.costs import CostTracker, record_usage, track_costs


@pytest.fixture(autouse=True)
def fixed_prices(monkeypatch):
    # (input, cached input, output) in USD per 1M tokens
    monkeypatch.setattr(costs, "MODEL_PRICES", {"fast": (1.0, 0.1, 10.0), "writer": (5.0, 0.5, 50.0)})


def usage(input_tokens: int, output_tokens: int, cached: int = 0) -> Usage:
    return Usage(
        requests=1,
        input_tokens=input_tokens,
        input_tokens_details=InputTokensDetails(cached_tokens=cached, cache_write_tokens=0),
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
    )


def run_result(model: str, run_usage: Usage) -> SimpleNamespace:
    """Only the two attributes of RunResult that record_usage reads."""
    return SimpleNamespace(last_agent=SimpleNamespace(model=model), context_wrapper=SimpleNamespace(usage=run_usage))


def test_cached_tokens_are_billed_at_the_cached_price():
    tracker = CostTracker()
    tracker.add("fast", usage(input_tokens=1_000_000, output_tokens=100_000, cached=400_000))

    # 600k * $1 + 400k * $0.10 + 100k * $10, per 1M tokens
    assert tracker.usd == pytest.approx(0.6 + 0.04 + 1.0)


def test_usage_is_summed_per_model():
    tracker = CostTracker()
    tracker.add("fast", usage(1_000_000, 0))
    tracker.add("fast", usage(1_000_000, 0))
    tracker.add("writer", usage(0, 1_000_000))

    assert tracker.usage_per_model["fast"].requests == 2
    assert tracker.usd == pytest.approx(2 * 1.0 + 50.0)


def test_unknown_model_gives_no_price_instead_of_a_wrong_one():
    tracker = CostTracker()
    tracker.add("fast", usage(1000, 1000))
    tracker.add("some-new-model", usage(1000, 1000))

    assert tracker.usd is None
    assert "unknown" in tracker.summary()


def test_summary_shows_costs_and_tokens():
    tracker = CostTracker()
    tracker.add("fast", usage(1_000_000, 100_000))

    assert tracker.summary() == "LLM costs: $2.0000 - 1 requests, 1,000,000 input / 100,000 output tokens"


def test_record_usage_outside_a_workflow_does_nothing():
    # E.g. tests with a fake Runner, whose results have no usage at all.
    record_usage(SimpleNamespace(final_output="x"))  # type: ignore[arg-type]


async def test_parallel_runs_are_counted_in_the_same_workflow():
    async def agent_run() -> None:
        await asyncio.sleep(0)
        record_usage(run_result("fast", usage(100, 10)))  # type: ignore[arg-type]

    with track_costs() as tracker:
        # Like match_jobs: each matcher run is its own asyncio task.
        await asyncio.gather(*(agent_run() for _ in range(3)))

    assert tracker.usage_per_model["fast"].requests == 3
    assert tracker.usage_per_model["fast"].input_tokens == 300


def test_workflows_do_not_share_a_tracker():
    with track_costs() as first:
        record_usage(run_result("fast", usage(100, 10)))  # type: ignore[arg-type]
    with track_costs() as second:
        pass

    assert first.usage_per_model
    assert not second.usage_per_model
