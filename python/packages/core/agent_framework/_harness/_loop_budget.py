# Copyright (c) Microsoft. All rights reserved.

"""Meter the work performed by one invocation of an agent loop."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from itertools import chain
from types import MappingProxyType
from typing import Any, NotRequired, TypedDict, TypeVar

from .._feature_stage import ExperimentalFeature, experimental
from .._types import AgentResponse, AgentResponseUpdate
from ..exceptions import AgentInvalidResponseException, MiddlewareException

__all__ = ["AgentBudget", "AgentLoopBudgetTimeoutError"]

_INPUT = "input_token_count"
_OUTPUT = "output_token_count"
_TOTAL = "total_token_count"
_CACHE_READ = "cache_read_input_token_count"
_CACHE_WRITE = "cache_creation_input_token_count"
_REASONING = "reasoning_output_token_count"
_PRICE_KEYS = (_INPUT, _OUTPUT, _CACHE_READ, _CACHE_WRITE, _REASONING)
_USAGE_KEYS = (*_PRICE_KEYS, _TOTAL)
_RecordedT = TypeVar("_RecordedT")


class LoopBudgetSnapshot(TypedDict):
    current_tokens: int
    current_cost: float
    run_tokens: int | None
    run_cost: float | None
    elapsed_seconds: float
    known_run_tokens: NotRequired[int]
    known_run_cost: NotRequired[float]
    interrupted_tokens: NotRequired[int | None]


@experimental(feature_id=ExperimentalFeature.HARNESS)
@dataclass(frozen=True, kw_only=True)
class AgentBudget:
    """Configure an opt-in budget for one invocation of an agent loop.

    Limits are inclusive: the loop stops when observed spend reaches the limit. Token and cost
    limits are checked before the first dispatch and after each completed iteration, so a single
    iteration may overshoot. Each invocation starts a new meter with the supplied seeds. The
    caller owns any ledger across invocations.

    Keyword Args:
        max_tokens: Maximum cumulative tokens, including ``current_tokens``.
        max_cost: Maximum cumulative estimated cost, including ``current_cost``. Requires pricing.
        max_duration: Duration in seconds, measured from execution (first consumption for a
            stream). Non-streaming runs check between iterations; streaming runs also interrupt
            pending setup, reads, and finalization. Cancellation is cooperative; cleanup can delay the error.
        current_tokens: Tokens already spent before this invocation.
        current_cost: Estimated cost already spent, in the same currency as the pricing and limit.
        costs_per_million: Rates per million tokens, keyed by input, output, cached input
            (read or creation), or reasoning ``UsageDetails`` field names. The required
            ``"default"`` rate applies to omitted keys. The mapping is copied. The framework
            does not supply rates or convert currencies.
        cost_for_usage: Alternative synchronous pricer that receives the finalized, unaggregated
            ``AgentResponse`` once per completed iteration, except an approval with no reported usage.
            Use provider-reported ``response.model`` and ``response.usage_details`` as needed. Do not
            mutate the response. Return a finite non-negative amount. Exceptions propagate. Do not supply
            both pricing options.
        inject_status_message: Add a user message with cumulative spend and configured limits to
            each continuation. Does not add status to tool results or affect budget enforcement.

    Raises:
        ValueError: If limits, seeds, or pricing are invalid.
    """

    max_tokens: int | None = None
    max_cost: float | None = None
    max_duration: float | None = None
    current_tokens: int = 0
    current_cost: float = 0.0
    costs_per_million: Mapping[str, float] | None = None
    cost_for_usage: Callable[[AgentResponse[Any]], float] | None = None
    inject_status_message: bool = False

    def __post_init__(self) -> None:
        for name, value in (("current_tokens", self.current_tokens), ("max_tokens", self.max_tokens)):
            if (value is not None or name == "current_tokens") and _count(value) is None:
                raise ValueError(f"{name} must be a non-negative integer.")
        for name, value in (
            ("current_cost", self.current_cost),
            ("max_cost", self.max_cost),
            ("max_duration", self.max_duration),
        ):
            if value is not None or name == "current_cost":
                object.__setattr__(self, name, _amount(value, name))
        if self.cost_for_usage is not None and not callable(self.cost_for_usage):
            raise ValueError("cost_for_usage must be callable.")
        if self.costs_per_million is not None and self.cost_for_usage is not None:
            raise ValueError("Choose either costs_per_million or cost_for_usage, not both.")
        if self.max_cost is not None and self.costs_per_million is None and self.cost_for_usage is None:
            raise ValueError("max_cost requires costs_per_million or cost_for_usage.")
        if self.costs_per_million is not None:
            rates = dict(self.costs_per_million)
            if "default" not in rates:
                raise ValueError('costs_per_million requires a "default" rate.')
            for key, rate in rates.items():
                if key != "default" and key not in _PRICE_KEYS:
                    raise ValueError(f"Unrecognized costs_per_million key: {key!r}.")
                rates[key] = _amount(rate, f"costs_per_million[{key!r}]")
            object.__setattr__(self, "costs_per_million", MappingProxyType(rates))


class AgentLoopBudgetTimeoutError(MiddlewareException, TimeoutError):
    """Indicate that the agent loop deadline interrupted streaming work.

    ``loop_exit_reason`` is ``"time_budget_exceeded"``. ``loop_budget`` reports spend from
    completed iterations and an ``interrupted_tokens`` count, if observable, for the
    interrupted iteration. The interrupted iteration's cost is unknown. The stream has
    no successful final response; work already committed is not rolled back.
    """

    loop_exit_reason = "time_budget_exceeded"

    def __init__(self, *, loop_budget: LoopBudgetSnapshot) -> None:
        """Create a timeout with the spend observed before the interruption."""
        super().__init__("The agent loop duration budget expired during streaming.")
        self.loop_budget = loop_budget


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _amount(value: object, name: str) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            result = float(value)
        except OverflowError as exc:
            raise ValueError(f"{name} must be finite and non-negative.") from exc
        if math.isfinite(result) and result >= 0:
            return result
    raise ValueError(f"{name} must be finite and non-negative.")


def _tokens(usage: Mapping[str, int | None]) -> int | None:
    if usage.get(_TOTAL) is not None:
        return _count(usage[_TOTAL])
    inputs, outputs = _count(usage.get(_INPUT)), _count(usage.get(_OUTPUT))
    return None if inputs is None or outputs is None else inputs + outputs


def _sum_costs(costs: Iterable[float]) -> float:
    try:
        return _amount(math.fsum(costs), "Estimated cost")
    except OverflowError as exc:
        raise ValueError("Estimated cost must be finite and non-negative.") from exc


def _price(usage: Mapping[str, int | None], rates: Mapping[str, float]) -> float | None:
    counts = {key: _count(usage.get(key)) for key in _PRICE_KEYS}
    for key, count in counts.items():
        if usage.get(key) is not None and count is None:
            raise AgentInvalidResponseException(f"Cannot price agent loop usage: invalid {key}.")
    inputs, outputs = counts[_INPUT], counts[_OUTPUT]
    if inputs is None or outputs is None:
        return None
    read, write, reasoning = counts[_CACHE_READ] or 0, counts[_CACHE_WRITE] or 0, counts[_REASONING] or 0
    if read + write > inputs or reasoning > outputs:
        raise AgentInvalidResponseException("Cannot price agent loop usage: token subsets exceed their parent counts.")
    billable = (inputs - read - write, outputs - reasoning, read, write, reasoning)
    return _sum_costs(
        (count / 1_000_000) * rates.get(key, rates["default"]) for key, count in zip(_PRICE_KEYS, billable, strict=True)
    )


class LoopBudgetMeter:
    def __init__(self, config: AgentBudget) -> None:
        self.config = config
        self._clock = asyncio.get_running_loop().time
        self._started = self._clock()
        self.deadline = None if config.max_duration is None else self._started + config.max_duration
        self._run_tokens = 0
        self._tokens_complete = True
        self._costs: list[float] = []
        self._cost_complete = config.cost_for_usage is not None or config.costs_per_million is not None
        self._stream_usage: dict[str, int | None] = {}

    def observe_update(self, update: AgentResponseUpdate) -> None:
        """Record counts from the active stream, before any rebasing onto earlier iterations."""
        for content in update.contents:
            if content.type != "usage":
                continue
            if content.merge_mode == "replace":
                self._stream_usage.clear()
            usage = content.usage_details
            if usage is None:
                continue
            for key in _USAGE_KEYS:
                if key in usage:
                    count = _count(usage.get(key))
                    previous = self._stream_usage.get(key)
                    if count is not None or previous is None:
                        self._stream_usage[key] = None if count is None else (previous or 0) + count

    def record_iteration(self, response: AgentResponse[Any], *, awaiting_approval: bool) -> None:
        """Meter the finalized iteration, not the public cumulative stream or aggregate response."""
        usage: dict[str, int | None] = dict(response.usage_details or {})
        for key in response._unmeasured_usage_counts:  # pyright: ignore[reportPrivateUsage]
            if usage.get(key) == 0:
                usage[key] = None
        self._stream_usage.clear()
        tokens = _tokens(usage)
        if tokens is None and self.config.max_tokens is not None and not awaiting_approval:
            raise AgentInvalidResponseException(
                "Cannot evaluate max_tokens: the agent loop iteration did not report total tokens or both "
                "input and output tokens."
            )
        if tokens is None:
            self._tokens_complete = False
        else:
            self._run_tokens += tokens
        cost: float | None = None
        if not awaiting_approval or any(usage.get(key) is not None for key in _USAGE_KEYS):
            if self.config.cost_for_usage is not None:
                cost = _amount(self.config.cost_for_usage(response), "cost_for_usage result")
            elif self.config.costs_per_million is not None:
                cost = _price(usage, self.config.costs_per_million)
        if cost is None and self.config.max_cost is not None and not awaiting_approval:
            raise AgentInvalidResponseException(
                "Cannot evaluate max_cost: rate-map pricing requires both input and output token counts."
            )
        if cost is None:
            self._cost_complete = False
        else:
            self._costs.append(cost)

    def stop_reason(self) -> str | None:
        """Return the first exhausted budget in time, token, cost order."""
        config = self.config
        if self.duration_expired():
            return AgentLoopBudgetTimeoutError.loop_exit_reason
        if (
            config.max_tokens is not None
            and self._tokens_complete
            and config.current_tokens + self._run_tokens >= config.max_tokens
        ):
            return "token_budget_exceeded"
        if (
            config.max_cost is not None
            and self._cost_complete
            and _sum_costs(chain((config.current_cost,), self._costs)) >= config.max_cost
        ):
            return "cost_budget_exceeded"
        return None

    def duration_expired(self) -> bool:
        return self.deadline is not None and self._clock() >= self.deadline

    def snapshot(self, *, interrupted: bool = False) -> LoopBudgetSnapshot:
        report: LoopBudgetSnapshot = {
            "current_tokens": self.config.current_tokens,
            "current_cost": self.config.current_cost,
            "run_tokens": self._run_tokens if self._tokens_complete else None,
            "run_cost": _sum_costs(self._costs) if self._cost_complete else None,
            "elapsed_seconds": self._clock() - self._started,
        }
        if not self._tokens_complete and self._run_tokens:
            report["known_run_tokens"] = self._run_tokens
        if not self._cost_complete and self._costs:
            report["known_run_cost"] = _sum_costs(self._costs)
        if interrupted:
            report["interrupted_tokens"] = _tokens(self._stream_usage)
        return report

    def format_status(self) -> str:
        """Describe the current estimate without treating incomplete spend as zero."""
        token_status = str(self.config.current_tokens + self._run_tokens) if self._tokens_complete else "unknown"
        cost_status = "unknown"
        if self._cost_complete:
            cost_status = f"{_sum_costs(chain((self.config.current_cost,), self._costs)):.6g}"
        elapsed = f"{self._clock() - self._started:.2f}"
        if self.config.max_tokens is not None:
            token_status += f" / {self.config.max_tokens}"
        if self.config.max_cost is not None:
            cost_status += f" / {self.config.max_cost:.6g}"
        if self.config.max_duration is not None:
            elapsed += f" / {self.config.max_duration:.6g}"
        return f"Loop budget: tokens {token_status}; estimated cost {cost_status}; elapsed seconds {elapsed}."


class StreamDeadlineExpired(Exception):
    """Distinguish expiry of the loop's timer from timeouts raised downstream."""


async def await_before_deadline(operation: Callable[[], Awaitable[_RecordedT]], deadline: float | None) -> _RecordedT:
    if deadline is None:
        return await operation()
    if asyncio.get_running_loop().time() >= deadline:
        raise StreamDeadlineExpired
    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            result = await operation()
    except TimeoutError as exc:
        if timeout.expired() and isinstance(exc.__cause__, asyncio.CancelledError):
            raise StreamDeadlineExpired from exc
        raise
    if timeout.expired():
        raise StreamDeadlineExpired
    return result
