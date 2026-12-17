# Copyright (c) Microsoft. All rights reserved.
"""Per-tool cooperative async deadlines using FunctionMiddleware.

The SDK and this sample require Python 3.11 or later (asyncio.timeout).
"""

import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agent_framework import FunctionInvocationContext, FunctionMiddleware, FunctionTool, MiddlewareFailure


@dataclass(frozen=True)
class DeadlinePolicy:
    """Timeout budget and side-effect classification for one tool."""

    seconds: float
    read_only: bool = False

    def __post_init__(self) -> None:
        if not math.isfinite(self.seconds) or self.seconds <= 0:
            raise ValueError("deadline must be a finite positive number")


class PerToolDeadlineMiddleware(FunctionMiddleware):
    """Enforce independent deadlines for configured async tools.

    Cancellation is cooperative. The middleware waits for task cleanup;
    therefore actual elapsed time may exceed the configured deadline.
    """

    def __init__(self, policies: dict[str, DeadlinePolicy]) -> None:
        self._policies = dict(policies)

    async def process(
        self,
        context: FunctionInvocationContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        policy = self._policies.get(context.function.name)
        if policy is None:
            await call_next()
            return

        # A timeout scope cancels the current invocation task. Keeping call_next
        # on that task also preserves framework task-local invocation state and
        # ensures cancellation unwinds the downstream middleware before we return.
        deadline = asyncio.timeout(policy.seconds)
        try:
            async with deadline:
                await call_next()
        except asyncio.CancelledError:
            # A cancellation from outside the timeout scope must propagate.
            context.result = None
            raise
        except MiddlewareFailure:
            if deadline.expired():
                context.result = None
            raise
        except Exception:
            # A tool's own TimeoutError (or another error before the deadline)
            # is not a middleware-enforced timeout.
            if not deadline.expired():
                raise

        if not deadline.expired():
            return

        # A downstream middleware can stage a result before validating it.
        # Discard that result if the full pipeline did not finish in time.
        context.result = None
        if policy.read_only:
            context.result = f"Read-only tool '{context.function.name}' exceeded its deadline."
            return

        raise MiddlewareFailure(
            f"Tool '{context.function.name}' exceeded its deadline; remote side effects may have occurred."
        )


async def main() -> None:
    """Demonstrate recoverable and uncertain deadline expiry."""

    middleware = PerToolDeadlineMiddleware({
        "lookup": DeadlinePolicy(0.01, read_only=True),
        "update": DeadlinePolicy(0.01, read_only=False),
    })

    async def slow_tool() -> None:
        await asyncio.sleep(0.05)

    for name in ("lookup", "update"):
        context = FunctionInvocationContext(
            function=FunctionTool(name=name, func=slow_tool, approval_mode="never_require"),
            arguments={},
        )
        try:
            await middleware.process(context, slow_tool)
            print(f"{name}: {context.result}")
        except MiddlewareFailure as exc:
            print(f"{name}: {exc}")


if __name__ == "__main__":
    asyncio.run(main())
