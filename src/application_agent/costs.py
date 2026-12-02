"""LLM token usage and costs per workflow (job search, cover letter).

Every ``Runner.run`` result is passed to ``record_usage``, which adds it to the tracker of the
workflow currently running. A context variable carries the tracker, so the functions in
between need no extra parameter. Google Maps costs are not tracked.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from agents import RunResult, Usage

from application_agent.config import MODEL_PRICES

_current_tracker: ContextVar["CostTracker | None"] = ContextVar("cost_tracker", default=None)


@dataclass
class CostTracker:
    usage_per_model: dict[str, Usage] = field(default_factory=dict)

    def add(self, model: str, usage: Usage) -> None:
        self.usage_per_model.setdefault(model, Usage()).add(usage)

    @property
    def usd(self) -> float | None:
        """Total costs in USD, None if a model without an entry in MODEL_PRICES was used."""
        total = 0.0
        for model, usage in self.usage_per_model.items():
            if model not in MODEL_PRICES:
                return None
            input_price, cached_price, output_price = MODEL_PRICES[model]
            cached = usage.input_tokens_details.cached_tokens
            # Reasoning tokens are part of output_tokens and billed as output.
            total += (usage.input_tokens - cached) * input_price + cached * cached_price
            total += usage.output_tokens * output_price
        return total / 1_000_000  # prices are per 1M tokens

    def summary(self) -> str:
        usages = self.usage_per_model.values()
        requests = sum(usage.requests for usage in usages)
        input_tokens = sum(usage.input_tokens for usage in usages)
        output_tokens = sum(usage.output_tokens for usage in usages)
        usd = self.usd
        costs = f"${usd:.4f}" if usd is not None else "unknown (model missing in MODEL_PRICES)"
        return f"LLM costs: {costs} - {requests} requests, {input_tokens:,} input / {output_tokens:,} output tokens"


@contextmanager
def track_costs() -> Iterator[CostTracker]:
    """Collect the usage of all agent runs inside the ``with`` block, also in parallel tasks."""
    tracker = CostTracker()
    # asyncio tasks get a copy of the context - it still points to this same tracker object.
    token = _current_tracker.set(tracker)
    try:
        yield tracker
    finally:
        _current_tracker.reset(token)


def record_usage(result: RunResult) -> None:
    """Add the usage of one agent run to the current workflow. Outside of track_costs: no-op."""
    tracker = _current_tracker.get()
    if tracker is not None:
        tracker.add(str(result.last_agent.model), result.context_wrapper.usage)
