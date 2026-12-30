# Copyright (c) Microsoft. All rights reserved.

"""Inline (non-durable) Monty execution bridge and type-stub generation.

Adapted from https://github.com/anthonychu/maf-codeact-monty-python.
"""

from __future__ import annotations

import asyncio
import inspect
import keyword
import types
import typing
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Annotated, Any, cast, get_type_hints

MAX_PRINT_OUTPUT_CHARS = 8192

# Guest execution budget in seconds, applied when ``resource_limits`` configures no feed duration.
DEFAULT_MAX_FEED_DURATION_SECS = 30.0

#: Maximum container items that guest values may expand to on the host across one ``execute_code`` call. Host-tool
#: arguments and the final result share this budget. A value referenced more than once is counted every time.
MAX_GUEST_VALUE_ITEMS = 250_000

#: Maximum string and bytes characters that guest values may expand to on the host across one ``execute_code`` call.
MAX_GUEST_VALUE_CHARS = 32 * 1024 * 1024

# Prelude injected into all Monty code so `asyncio.gather` works for fan-out.
_CODEACT_PRELUDE = """\
import asyncio
"""


class GuestValueTooLargeError(ValueError):
    """Raised when guest values would expand beyond the host budget of one ``execute_code`` call."""


class _GuestValueBudget:
    """Charges guest values against one call's host budget without copying them.

    Guest values can share references, so a small guest object graph can expand to an exponentially larger tree when
    the host copies or serializes it. Each container is charged every time it is reached, and its item count is
    charged before its items are visited, so the walk stops before it does more work than the budget allows.
    """

    __slots__ = ("chars", "exhausted", "items")

    def __init__(self) -> None:
        self.items = 0
        self.chars = 0
        self.exhausted: GuestValueTooLargeError | None = None

    def charge(self, value: Any) -> None:
        # Once the budget is used up, every later value is rejected, including scalars and empty arguments.
        if self.exhausted is not None:
            raise GuestValueTooLargeError(str(self.exhausted))
        try:
            self._walk(value)
        except GuestValueTooLargeError as exc:
            self.exhausted = exc
            raise

    def _walk(self, value: Any) -> None:
        stack: list[Any] = [value]
        while stack:
            current = stack.pop()
            if current is None or isinstance(current, (bool, int, float, complex)):
                continue
            if isinstance(current, (str, bytes, bytearray)):
                self._charge_chars(len(current))
                continue
            if isinstance(current, Mapping):
                mapping = cast("Mapping[object, object]", current)
                self._charge_items(2 * len(mapping))
                for key, item in mapping.items():
                    stack.append(key)
                    stack.append(item)
                continue
            if isinstance(current, (list, tuple, set, frozenset)):
                items = cast("Collection[object]", current)
                self._charge_items(len(items))
                stack.extend(items)
                continue
            # Guest class instances arrive as proxies whose ``attributes`` hold their fields.
            attributes = getattr(current, "attributes", None)
            if isinstance(attributes, Mapping):
                stack.append(attributes)

    def _charge_items(self, count: int) -> None:
        self.items += count
        if self.items > MAX_GUEST_VALUE_ITEMS:
            raise GuestValueTooLargeError(
                f"Values passed to host tools or returned by this code exceed {MAX_GUEST_VALUE_ITEMS} items in total. "
                "Values that are referenced more than once count every time. The budget for this execute_code call "
                "is used up, so later host-tool calls and the result are rejected too."
            )

    def _charge_chars(self, count: int) -> None:
        self.chars += count
        if self.chars > MAX_GUEST_VALUE_CHARS:
            raise GuestValueTooLargeError(
                f"Values passed to host tools or returned by this code exceed {MAX_GUEST_VALUE_CHARS} characters in "
                "total. Values that are referenced more than once count every time. The budget for this execute_code "
                "call is used up, so later host-tool calls and the result are rejected too."
            )


def _ensure_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("Non-finite floating point values are not JSON-safe.")
        return value
    if isinstance(value, (list, tuple)):
        items = cast("list[object] | tuple[object, ...]", value)
        return [_ensure_json_value(item) for item in items]
    if isinstance(value, dict):
        as_dict = cast("dict[object, object]", value)
        return {str(k): _ensure_json_value(v) for k, v in as_dict.items()}
    raise ValueError(f"Value of type {type(value).__name__} is not JSON-safe.")


def _external_error(exc: Exception, *, include_detailed_errors: bool = False) -> dict[str, str]:
    if include_detailed_errors:
        return {"exc_type": type(exc).__name__, "message": str(exc)}
    return {"exc_type": "RuntimeError", "message": "Host tool execution failed."}


def _parse_call_tool(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not args:
        raise ValueError("call_tool requires a tool name as the first argument.")
    name = args[0]
    if not isinstance(name, str) or not name:
        raise ValueError("Tool name must be a non-empty string.")
    if len(args) > 1:
        raise ValueError(
            "call_tool accepts only the tool name as a positional argument. Use keyword arguments for parameters."
        )
    return name, dict(kwargs)


def _build_code(code: str) -> str:
    return f"{_CODEACT_PRELUDE}\n{code}"


def _python_type_repr(annotation: Any) -> str:
    """Convert a Python type annotation to its string representation for stubs."""
    if annotation is inspect.Parameter.empty:
        return "Any"
    if annotation is type(None):
        # ``None`` in annotations represents ``NoneType``; emit it literally so
        # ``ty`` can validate ``Optional[X]`` / ``Union[..., None]`` / ``-> None``
        # signatures correctly.
        return "None"
    origin = typing.get_origin(annotation)
    if origin is Annotated:
        args = typing.get_args(annotation)
        return _python_type_repr(args[0]) if args else "Any"
    if origin is not None:
        args = typing.get_args(annotation)
        # Normalize ``typing.Union[...]`` and PEP-604 ``X | Y`` to PEP-604 syntax so
        # ``None`` is preserved across both forms.
        if origin is typing.Union or origin is types.UnionType:
            return " | ".join(_python_type_repr(a) for a in args) if args else "Any"
        origin_name = getattr(origin, "__name__", None)
        if origin_name is None:
            origin_name = str(origin)
            if origin_name.startswith("<class '"):
                origin_name = origin_name[8:-2]
        if args:
            arg_strs = ", ".join(_python_type_repr(a) for a in args)
            return f"{origin_name}[{arg_strs}]"
        return origin_name
    if hasattr(annotation, "__name__"):
        return str(annotation.__name__)
    return str(annotation)


def generate_type_stubs(
    tool_callables: dict[str, Callable[..., Any]],
    *,
    accepted_parameters: Mapping[str, Collection[str]] | None = None,
) -> str:
    """Generate Python type stub declarations for tools + DSL primitives.

    Stubs are fed to Monty's ``type_check_stubs`` so ``ty`` can validate the
    LLM-generated code against the actual tool signatures before any host
    call runs.

    Host tools receive keyword arguments only, so every tool parameter is
    declared keyword-only regardless of how the host function declares it.
    ``ty`` then rejects positional calls before any code runs instead of the
    bridge silently dropping the positional arguments. ``*args`` and
    ``**kwargs`` are never declared because guest code cannot supply them.

    ``accepted_parameters`` maps a tool name to the parameter names guest code
    may pass (the tool's schema properties). Other parameters of the callable,
    such as an injected context parameter or ``self``, are left out of the stub.

    Tools whose ``name`` is not a valid Python identifier are skipped because
    their name cannot be safely splatted into stub source. The model can still
    reach them via the ``call_tool("weird name", ...)`` fallback at runtime,
    but they will not get type-checked stubs.
    """
    lines: list[str] = [
        "from typing import Any",
        "",
        "# DSL primitives",
        "async def call_tool(name: str, **kwargs: Any) -> Any:",
        "    raise NotImplementedError()",
        "",
        "# Registered tools - call directly with typed arguments",
    ]

    for name, func in sorted(tool_callables.items()):
        if not name.isidentifier() or keyword.iskeyword(name):
            # A non-identifier name (or a Python keyword) would inject invalid
            # / dangerous syntax into the stub source. Skip stub generation;
            # the tool stays reachable through ``call_tool(name, ...)``.
            continue
        try:
            sig = inspect.signature(func)
            hints = get_type_hints(func, include_extras=True)
        except (ValueError, TypeError):
            lines.append(f"async def {name}(**kwargs: Any) -> Any:")
            lines.append("    raise NotImplementedError()")
            lines.append("")
            continue

        accepted = accepted_parameters.get(name) if accepted_parameters is not None else None
        params: list[str] = []
        for param_name, param in sig.parameters.items():
            if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                continue
            if accepted is not None and param_name not in accepted:
                continue
            annotation = hints.get(param_name, inspect.Parameter.empty)
            type_str = _python_type_repr(annotation)
            if param.default is not inspect.Parameter.empty:
                params.append(f"{param_name}: {type_str} = ...")
            else:
                params.append(f"{param_name}: {type_str}")

        return_annotation = hints.get("return", inspect.Parameter.empty)
        return_str = _python_type_repr(return_annotation)
        param_str = ", ".join(["*", *params] if params else params)
        lines.append(f"async def {name}({param_str}) -> {return_str}:")
        lines.append("    raise NotImplementedError()")
        lines.append("")

    return "\n".join(lines)


class _PrintCollector:
    """Collect Monty stdout, capped at ``MAX_PRINT_OUTPUT_CHARS``."""

    def __init__(self) -> None:
        self.chunks: list[str] = []
        self.truncated: bool = False
        self._size: int = 0  # running character count to avoid O(n) per append

    def __call__(self, stream: str, text: str) -> None:
        if self.truncated:
            return
        remaining = MAX_PRINT_OUTPUT_CHARS - self._size
        if remaining <= 0:
            self.truncated = True
            return
        text_value = str(text)
        if len(text_value) > remaining:
            clipped = text_value[:remaining]
            self.chunks.append(clipped)
            self._size += len(clipped)
            self.truncated = True
        else:
            self.chunks.append(text_value)
            self._size += len(text_value)

    @property
    def output(self) -> str:
        return "".join(self.chunks)


def load_monty() -> Any:
    """Import ``pydantic_monty`` lazily so unit tests can run without it.

    Returns the module so callers can read ``AsyncMonty``, ``MontyComplete``,
    ``AsyncFunctionSnapshot``, ``AsyncFutureSnapshot``, ``AsyncNameLookupSnapshot`` from it.
    """
    try:
        import pydantic_monty
    except ImportError as exc:
        raise RuntimeError(
            "The `pydantic-monty` package is required to execute Monty CodeAct code. "
            "Install it with `pip install pydantic-monty`."
        ) from exc
    return pydantic_monty


class InlineCodeBridge:
    """Execute Monty code inline (non-durable).

    Supports both ``await call_tool('name', ...)`` and direct ``await name(...)``
    calls. When Monty yields an :class:`AsyncFutureSnapshot`, the bridge invokes the
    registered host tools and resumes execution with the results.

    Guest code runs in Monty worker processes through the asynchronous pool API, so it does
    not block the event loop. Cancelling :meth:`run` discards the worker. When ``resource_limits``
    configures neither ``max_feed_duration_secs`` nor the legacy ``max_duration_secs``,
    ``DEFAULT_MAX_FEED_DURATION_SECS`` bounds the guest execution time. Set
    ``max_feed_duration_secs`` to ``None`` to remove that bound.
    """

    def __init__(
        self,
        tool_map: dict[str, Callable[..., Any]],
        *,
        type_stubs: str | None = None,
        mounts: Sequence[Any] | None = None,
        resource_limits: dict[str, Any] | None = None,
        include_detailed_errors: bool = False,
    ) -> None:
        self.tool_map: dict[str, Callable[..., Any]] = dict(tool_map)
        self.type_stubs: str | None = type_stubs
        self._mounts = tuple(mounts) if mounts else ()
        self._resource_limits = resource_limits
        self._include_detailed_errors = include_detailed_errors
        self._pending_calls: dict[int, tuple[str, dict[str, Any]]] = {}
        self._value_budget = _GuestValueBudget()

    async def run(self, code: str) -> dict[str, Any]:
        if not isinstance(code, str) or not code.strip():
            raise ValueError("Code must be a non-empty string.")
        self._value_budget = _GuestValueBudget()

        monty_module = load_monty()
        AsyncMonty = monty_module.AsyncMonty
        MontyComplete = monty_module.MontyComplete
        FunctionSnapshot = monty_module.AsyncFunctionSnapshot
        FutureSnapshot = monty_module.AsyncFutureSnapshot
        NameLookupSnapshot = monty_module.AsyncNameLookupSnapshot

        printer = _PrintCollector()
        checkout_kwargs: dict[str, Any] = {
            "script_name": "codeact.py",
            "type_check": self.type_stubs is not None,
            "type_check_stubs": self.type_stubs,
        }
        limits = dict(self._resource_limits) if self._resource_limits else {}
        if "max_duration_secs" in limits:
            if "max_feed_duration_secs" in limits:
                raise ValueError("Specify only one of max_duration_secs and max_feed_duration_secs.")
            limits["max_feed_duration_secs"] = limits.pop("max_duration_secs")
        # Only an absent key gets the default; an explicit ``None`` is the caller's opt-out.
        limits.setdefault("max_feed_duration_secs", DEFAULT_MAX_FEED_DURATION_SECS)
        checkout_kwargs["limits"] = limits

        feed_kwargs: dict[str, Any] = {"print_callback": printer}
        if self._mounts:
            feed_kwargs["mount"] = list(self._mounts)

        async with AsyncMonty() as pool, pool.checkout(**checkout_kwargs) as session:
            progress = await session.feed_start(_build_code(code), **feed_kwargs)

            while True:
                if isinstance(progress, MontyComplete):
                    # Each ``output`` access converts the guest value again, so read it once.
                    output = progress.output
                    self._value_budget.charge(output)
                    return {
                        "output": _ensure_json_value(output),
                        "stdout": printer.output,
                        "truncated": printer.truncated,
                    }
                if isinstance(progress, FunctionSnapshot):
                    progress = await self._handle_function(progress)
                    continue
                if isinstance(progress, FutureSnapshot):
                    progress = await self._handle_future(progress)
                    continue
                if isinstance(progress, NameLookupSnapshot):
                    raise RuntimeError(f"Name lookup not supported: {progress.variable_name!r}")
                raise RuntimeError(f"Unsupported Monty progress type: {type(progress).__name__}")

    async def _handle_function(self, snapshot: Any) -> Any:
        if snapshot.is_os_function:
            # pydantic-monty pool API: feed_start always surfaces OS calls as
            # snapshots. Mounts (and os=) are consulted only by resume_auto(),
            # not by a plain resume(...) payload.
            if self._mounts:
                return await snapshot.resume_auto()
            return await snapshot.resume({
                "exc_type": "PermissionError",
                "message": "OS and filesystem calls are not available.",
            })

        function_name = str(snapshot.function_name)

        if function_name in self.tool_map:
            return await self._schedule_direct_tool(snapshot, function_name)
        if function_name == "call_tool":
            return await self._schedule_call_tool(snapshot)

        return await snapshot.resume({
            "exc_type": "NameError",
            "message": f"Function {function_name!r} is not available.",
        })

    async def _schedule_direct_tool(self, snapshot: Any, name: str) -> Any:
        # The generated stubs are keyword-only, so ``ty`` rejects positional calls before any code runs. Fail
        # closed on anything that still reaches the host (for example when type checking is bypassed) instead of
        # dropping the positional arguments and running the host tool with its defaults. This is a bridge-owned
        # usage error, not a host failure, so it stays actionable under redaction (like ``_schedule_call_tool``).
        if snapshot.args:
            return await snapshot.resume(
                _external_error(
                    TypeError(f"{name} accepts keyword arguments only. Use keyword arguments for parameters."),
                    include_detailed_errors=True,
                )
            )
        kwargs = dict(snapshot.kwargs)
        try:
            self._value_budget.charge(kwargs)
        except GuestValueTooLargeError as exc:
            # Monty accepts only exception types it knows, so report the budget error as its ``ValueError`` base.
            return await snapshot.resume({"exc_type": "ValueError", "message": str(exc)})
        self._pending_calls[int(snapshot.call_id)] = (name, kwargs)
        return await snapshot.resume({"future": ...})

    async def _schedule_call_tool(self, snapshot: Any) -> Any:
        try:
            name, kwargs = _parse_call_tool(snapshot.args, snapshot.kwargs)
            if name not in self.tool_map:
                allowed = ", ".join(sorted(self.tool_map.keys())) or "<none>"
                raise ValueError(f"Tool {name!r} is not registered. Available tools: {allowed}")
            self._value_budget.charge(kwargs)
            self._pending_calls[int(snapshot.call_id)] = (name, kwargs)
        except GuestValueTooLargeError as exc:
            return await snapshot.resume({"exc_type": "ValueError", "message": str(exc)})
        except Exception as exc:
            return await snapshot.resume(_external_error(exc, include_detailed_errors=True))
        return await snapshot.resume({"future": ...})

    async def _handle_future(self, snapshot: Any) -> Any:
        pending_call_ids = [int(cid) for cid in snapshot.pending_call_ids]
        if not pending_call_ids:
            return await snapshot.resume({})

        entries: list[tuple[int, tuple[str, dict[str, Any]]]] = []
        for cid in pending_call_ids:
            if cid not in self._pending_calls:
                raise RuntimeError(f"Unknown future call ID: {cid}")
            entries.append((cid, self._pending_calls.pop(cid)))

        tasks = [self._invoke_tool(cid, name, kwargs) for cid, (name, kwargs) in entries]
        results = await asyncio.gather(*tasks)
        resume_results: dict[int, Any] = dict(results)
        return await snapshot.resume(resume_results)

    async def _invoke_tool(self, cid: int, name: str, kwargs: dict[str, Any]) -> tuple[int, Any]:
        # Every entry in ``self.tool_map`` is an async callable that ends in ``FunctionTool.invoke``
        # (``partial(FunctionTool.invoke, skip_parsing=True)``, possibly wrapped). A plain ``await`` is
        # correct for every call and avoids relying on ``inspect.iscoroutinefunction(partial(...))``, which can
        # return ``False`` for some ``partial`` shapes (cpython#98590) and would route
        # the call through ``asyncio.to_thread`` with an unawaited coroutine return.
        try:
            result = await self.tool_map[name](**kwargs)
            return cid, {"return_value": _ensure_json_value(result)}
        except Exception as exc:
            return cid, _external_error(exc, include_detailed_errors=self._include_detailed_errors)
