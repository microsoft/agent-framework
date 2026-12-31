# Copyright (c) Microsoft. All rights reserved.
import asyncio
import copy
import json
import logging
import threading
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import date, datetime
from typing import Annotated, Any, Literal, cast, get_args, get_origin
from unittest.mock import Mock

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel

import agent_framework._tools as tools_module
from agent_framework import (
    SKIP_PARSING,
    Content,
    FunctionTool,
    tool,
)
from agent_framework._middleware import (
    FunctionInvocationContext,
    FunctionMiddleware,
    FunctionMiddlewarePipeline,
)
from agent_framework._tools import (
    _auto_invoke_function,
    _format_tool_parameters,
    _normalize_tool_description_format,
    _parse_annotation,
    _parse_inputs,
    _try_execute_function_call_groups,
    normalize_function_invocation_configuration,
)
from agent_framework.observability import OtelAttr

# region FunctionTool and tool decorator tests


def test_normalize_tool_description_format_returns_detached_mapping():
    formats = {"lookup": "json"}

    normalized = _normalize_tool_description_format(formats)
    formats.clear()

    assert normalized == {"lookup": "json"}


@pytest.mark.parametrize(
    ("value", "error_type"),
    [
        ("yaml", ValueError),
        (None, TypeError),
        ({1: "json"}, TypeError),
        ({"lookup": 1}, TypeError),
        ({"lookup": "yaml"}, ValueError),
    ],
)
def test_normalize_tool_description_format_rejects_invalid_values(value, error_type):
    with pytest.raises(error_type, match="tool_description_format"):
        _normalize_tool_description_format(value)


def test_format_tool_parameters_compact_preserves_scalar_metadata():
    schema = {
        "type": "object",
        "title": "InventoryInput",
        "properties": {
            "partNumber": {"type": "string", "description": "Part identifier", "title": "Part Number"},
            "units": {"type": "integer", "default": 1},
            "currency": {"type": "string", "enum": ["EUR", "USD"], "default": "EUR"},
            "price": {"type": "number"},
            "available": {"type": "boolean", "default": False},
            "empty": {"type": "null", "default": None},
        },
        "required": ["partNumber", "empty"],
    }
    original = copy.deepcopy(schema)

    effective_format, parameters = _format_tool_parameters(schema, parameter_format="compact")

    assert effective_format == "compact"
    assert parameters == {
        "partNumber": {"type": "string", "required": True, "description": "Part identifier"},
        "units": {"type": "integer", "required": False, "default": 1},
        "currency": {"type": "string", "required": False, "enum": ["EUR", "USD"], "default": "EUR"},
        "price": {"type": "number", "required": False},
        "available": {"type": "boolean", "required": False, "default": False},
        "empty": {"type": "null", "required": True, "default": None},
    }
    parameters["currency"]["enum"].append("GBP")
    assert schema == original


@pytest.mark.parametrize("required", [[], ["value"]])
def test_format_tool_parameters_does_not_infer_requiredness_from_defaults(required):
    schema = {
        "type": "object",
        "properties": {"value": {"type": "string", "default": "default"}},
        "required": required,
    }

    effective_format, parameters = _format_tool_parameters(schema, parameter_format="compact")

    assert effective_format == "compact"
    assert parameters["value"]["required"] == ("value" in required)
    assert parameters["value"]["default"] == "default"


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {}},
        {"type": "object", "properties": {}, "required": [], "title": "EmptyInput"},
    ],
)
def test_format_tool_parameters_empty_object(schema):
    assert _format_tool_parameters(schema, parameter_format="compact") == ("compact", {})


@pytest.mark.parametrize(
    "property_schema",
    [
        {"type": "object", "properties": {"nested": {"type": "string"}}, "required": ["nested"]},
        {"type": "array", "items": {"type": "integer"}},
        {"$ref": "#/$defs/Address"},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"type": ["string", "null"]},
        {"type": "string", "minLength": 1},
        {"type": "number", "minimum": 0},
        {"type": "integer", "exclusiveMaximum": 10},
        {"type": "string", "pattern": "^[A-Z]+$"},
        {"type": "string", "format": "date-time"},
        {"type": "string", "const": "fixed"},
        {"type": "string", "x-custom-keyword": {"constraint": "custom"}},
        {"type": "string", "allOf": [{"maxLength": 10}]},
        {"description": "An unconstrained parameter"},
        True,
        False,
    ],
)
def test_format_tool_parameters_compact_falls_back_for_rich_properties(property_schema):
    schema = {"type": "object", "properties": {"value": property_schema}, "required": ["value"]}

    effective_format, parameters = _format_tool_parameters(schema, parameter_format="compact")

    assert effective_format == "json"
    assert parameters == schema


@pytest.mark.parametrize(
    "extra",
    [
        {"additionalProperties": False},
        {"additionalProperties": {"type": "string"}},
        {"$defs": {"Address": {"type": "string"}}},
        {"oneOf": [{"required": ["value"]}, {"required": ["other"]}]},
        {"dependentRequired": {"value": ["other"]}},
        {"patternProperties": {"^x-": {"type": "integer"}}},
        {"minProperties": 1},
        {"x-custom-keyword": "preserve"},
        {"required": ["unlisted"]},
        {"required": "value"},
        {"required": [1]},
        {"properties": []},
        {"properties": {1: {"type": "string"}}},
        {"properties": {"value": {"type": "string", "required": True}}},
        {"type": "array"},
    ],
)
def test_format_tool_parameters_compact_falls_back_for_root_constraints(extra):
    schema = {"type": "object", "properties": {"value": {"type": "string"}}, **extra}

    effective_format, parameters = _format_tool_parameters(schema, parameter_format="compact")

    assert effective_format == "json"
    assert parameters == schema


@pytest.mark.parametrize("parameter_format", ["compact", "json"])
def test_format_tool_parameters_full_schema_result_is_detached(parameter_format):
    schema = {
        "type": "object",
        "properties": {"value": {"$ref": "#/$defs/Value"}},
        "$defs": {"Value": {"type": "string", "enum": ["one", "two"]}},
        "required": ["value"],
        "additionalProperties": False,
    }
    original = copy.deepcopy(schema)

    effective_format, parameters = _format_tool_parameters(schema, parameter_format=parameter_format)

    assert effective_format == "json"
    assert parameters == original
    parameters["$defs"]["Value"]["enum"].append("three")
    assert schema == original


def test_format_tool_parameters_json_preserves_simple_schema():
    schema = {"type": "object", "properties": {"value": {"type": "string", "title": "Value"}}}

    assert _format_tool_parameters(schema, parameter_format="json") == ("json", schema)


@pytest.mark.parametrize("schema", [{}, {"properties": {"value": {"type": "string"}}}])
def test_format_tool_parameters_does_not_treat_unconstrained_schema_as_empty(schema):
    assert _format_tool_parameters(schema, parameter_format="compact") == ("json", schema)


@pytest.mark.parametrize("parameter_format", ["other", "", None])
def test_format_tool_parameters_rejects_unknown_format(parameter_format):
    with pytest.raises(ValueError, match="parameter_format"):
        _format_tool_parameters({"type": "object", "properties": {}}, parameter_format=parameter_format)


async def test_sequential_function_invocation_runs_calls_in_model_order() -> None:
    execution_order: list[str] = []

    @tool
    async def first() -> str:
        execution_order.append("first_start")
        await asyncio.sleep(0)
        execution_order.append("first_end")
        return "first"

    @tool
    async def second() -> str:
        execution_order.append("second_start")
        await asyncio.sleep(0)
        execution_order.append("second_end")
        return "second"

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="first", name="first", arguments={}),
            Content.from_function_call(call_id="second", name="second", arguments={}),
        ],
        tools=[first, second],
        config={"allow_concurrent_invocation": False},
    )

    assert not should_terminate
    assert execution_order == ["first_start", "first_end", "second_start", "second_end"]
    assert [group[0].result for group in result_groups] == ["first", "second"]


async def test_sequential_function_invocation_isolates_context() -> None:
    current_tool = ContextVar[str | None]("current_tool", default=None)

    @tool
    async def first() -> str:
        current_tool.set("first")
        return "first"

    @tool
    async def second() -> str:
        return str(current_tool.get())

    result_groups, _ = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="first", name="first", arguments={}),
            Content.from_function_call(call_id="second", name="second", arguments={}),
        ],
        tools=[first, second],
        config={"allow_concurrent_invocation": False},
    )

    assert result_groups[1][0].result == "None"


def test_function_invocation_configuration_allows_concurrency_by_default() -> None:
    config = normalize_function_invocation_configuration(None)

    assert config["allow_concurrent_invocation"] is True


async def test_sequential_function_invocation_finishes_batch_after_termination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed_calls: list[str] = []

    async def execute(function_call: Content, **_: Any) -> tuple[list[Content], bool]:
        call_id = function_call.call_id
        assert call_id is not None
        executed_calls.append(call_id)
        return [Content.from_function_result(call_id=call_id, result="done")], call_id == "first"

    monkeypatch.setattr(tools_module, "_execute_single_function_call", execute)

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="first", name="first", arguments={}),
            Content.from_function_call(call_id="second", name="second", arguments={}),
        ],
        tools=[
            FunctionTool(name="first", func=lambda: "first"),
            FunctionTool(name="second", func=lambda: "second"),
        ],
        config={"allow_concurrent_invocation": False},
    )

    assert should_terminate
    assert executed_calls == ["first", "second"]
    assert [group[0].result for group in result_groups] == ["done", "done"]


def test_tool_decorator():
    """Test the tool decorator."""

    @tool(name="test_tool", description="A test tool")
    def test_tool(x: int, y: int) -> int:
        """A simple function that adds two numbers."""
        return x + y

    assert isinstance(test_tool, FunctionTool)
    assert test_tool.name == "test_tool"
    assert test_tool.description == "A test tool"
    assert test_tool.parameters() == {
        "properties": {"x": {"title": "X", "type": "integer"}, "y": {"title": "Y", "type": "integer"}},
        "required": ["x", "y"],
        "title": "test_tool_input",
        "type": "object",
    }
    assert test_tool(1, 2) == 3


def test_tool_decorator_without_args():
    """Test the tool decorator."""

    @tool
    def test_tool(x: int, y: int) -> int:
        """A simple function that adds two numbers."""
        return x + y

    assert isinstance(test_tool, FunctionTool)
    assert test_tool.name == "test_tool"
    assert test_tool.description == "A simple function that adds two numbers."
    assert test_tool.parameters() == {
        "properties": {"x": {"title": "X", "type": "integer"}, "y": {"title": "Y", "type": "integer"}},
        "required": ["x", "y"],
        "title": "test_tool_input",
        "type": "object",
    }
    assert test_tool(1, 2) == 3
    assert test_tool.approval_mode == "never_require"


def test_tool_decorator_with_pydantic_schema():
    """Test that the tool decorator accepts an explicit Pydantic model schema."""
    from pydantic import Field

    class MyInput(BaseModel):
        location: Annotated[str, Field(description="City name")]
        unit: str = "celsius"

    @tool(name="weather", description="Get weather", schema=MyInput)
    def get_weather(location: str, unit: str = "celsius") -> str:
        return f"{location}: {unit}"

    assert isinstance(get_weather, FunctionTool)
    assert get_weather.name == "weather"
    params = get_weather.parameters()
    assert "location" in params["properties"]
    assert params["properties"]["location"].get("description") == "City name"
    assert get_weather("Seattle") == "Seattle: celsius"
    assert get_weather("Seattle", "fahrenheit") == "Seattle: fahrenheit"


def test_tool_decorator_with_json_schema_dict():
    """Test that the tool decorator accepts an explicit JSON schema dict."""

    json_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"},
            "max_results": {"type": "integer", "default": 10},
        },
        "required": ["query"],
    }

    @tool(name="search", description="Search tool", schema=json_schema)
    def search(query: str, max_results: int = 10) -> str:
        return f"Searching for: {query} (max {max_results})"

    assert isinstance(search, FunctionTool)
    params = search.parameters()
    assert params["properties"]["query"]["type"] == "string"
    assert params["properties"]["query"]["description"] == "Search query"
    assert "max_results" in params["properties"]
    assert search("hello") == "Searching for: hello (max 10)"


async def test_tool_decorator_with_json_schema_invoke_uses_mapping():
    """Test that schema-based tools can be invoked directly with mapping arguments."""

    json_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "max_results": {"type": "integer"},
        },
        "required": ["query"],
    }

    @tool(name="search", description="Search tool", schema=json_schema)
    def search(query: str, max_results: int = 10) -> str:
        return f"{query}:{max_results}"

    result = await search.invoke(arguments={"query": "hello", "max_results": 3})
    assert isinstance(result, list)
    assert result[0].text == "hello:3"


async def test_tool_decorator_with_json_schema_invoke_missing_required():
    """Test schema-required fields are checked for mapping arguments."""

    json_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
        },
        "required": ["query"],
    }

    @tool(name="search", description="Search tool", schema=json_schema)
    def search(query: str) -> str:
        return query

    with pytest.raises(TypeError, match="Missing required argument"):
        await search.invoke(arguments={})


@pytest.mark.parametrize("arguments", ["not {json", "[1, 2]", '"text"', "   "])
async def test_function_call_arguments_that_are_not_a_json_object_are_answered_with_an_error(
    arguments: str,
) -> None:
    """A payload that is not a JSON object is not arguments, and must not be called as one.

    Wrapping it under "raw" would call the tool with an argument it never
    declared, and the model would not learn that its call was malformed.
    """
    calls: list[dict[str, Any]] = []

    async def list_accounts(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ok"

    account_tool = FunctionTool(
        name="list_accounts",
        description="List the accounts",
        func=list_accounts,
        input_model={"type": "object", "properties": {}},
    )

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments=arguments),
        ],
        tools=[account_tool],
        config={},
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert "not a JSON object" in str(result.exception)


async def test_function_call_with_object_arguments_still_runs_the_tool() -> None:
    """A well-formed call is unaffected by the guard."""
    calls: list[dict[str, Any]] = []

    async def list_accounts(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ok"

    account_tool = FunctionTool(
        name="list_accounts",
        description="List the accounts",
        func=list_accounts,
        input_model={"type": "object", "properties": {}},
    )

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments='{"limit": 5}'),
        ],
        tools=[account_tool],
        config={},
    )

    assert not should_terminate
    assert calls == [{"limit": 5}]
    assert result_groups[0][0].result == "ok"


async def test_malformed_arguments_reach_approval_like_any_other_call() -> None:
    """A malformed call is not answered before approval.

    Middleware may still repair the arguments once the call is approved, so the
    request goes to approval the way every other call does; the innermost
    handler answers the call only if the payload is still unrepaired there.
    """
    calls: list[dict[str, Any]] = []

    @tool(name="guarded_write", approval_mode="always_require")
    def guarded_write(value: str = "") -> str:
        calls.append({"value": value})
        return "ok"

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="guarded_write", arguments="not {json"),
        ],
        tools=[guarded_write],
        config={},
    )

    assert not should_terminate
    assert calls == []
    assert len(result_groups) == 1
    assert result_groups[0][0].type == "function_approval_request"


async def test_middleware_can_repair_a_payload_that_is_not_a_json_object() -> None:
    """Middleware sees the raw parsed mapping and may repair it into real arguments.

    This is the function-loop contract: middleware receives the arguments before
    any final validation, and a repaired call executes like any other.
    """

    calls: list[dict[str, Any]] = []

    @tool(name="list_accounts")
    def list_accounts(limit: int = 0) -> str:
        calls.append({"limit": limit})
        return "ok"

    class RepairRawArguments(FunctionMiddleware):
        async def process(
            self,
            context: FunctionInvocationContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            arguments = cast("dict[str, Any]", context.arguments)
            if "raw" in arguments:
                context.arguments = {"limit": 5}
            await call_next()

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments="[1, 2]"),
        ],
        tools=[list_accounts],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(RepairRawArguments()),
    )

    assert not should_terminate
    assert calls == [{"limit": 5}]
    assert result_groups[0][0].result == "ok"


@pytest.mark.parametrize("arguments", ["not {json", "[1, 2]"])
async def test_malformed_arguments_left_unrepaired_are_answered_before_the_tool_runs(
    arguments: str,
) -> None:
    """When middleware does not repair the wrapped payload, the call is answered.

    The error is the argument-validation result, raised immediately before the
    tool would have executed, so the tool never runs on undeclared arguments.
    """
    calls: list[dict[str, Any]] = []

    async def list_accounts(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ok"

    account_tool = FunctionTool(
        name="list_accounts",
        description="List the accounts",
        func=list_accounts,
        input_model={"type": "object", "properties": {}},
    )

    class Passthrough(FunctionMiddleware):
        async def process(
            self,
            context: FunctionInvocationContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            await call_next()

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments=arguments),
        ],
        tools=[account_tool],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(Passthrough()),
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert "not a JSON object" in str(result.exception)


class _InjectUser(FunctionMiddleware):
    """Middleware that appends a key to every call's arguments."""

    async def process(
        self,
        context: FunctionInvocationContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        context.arguments = {**cast("dict[str, Any]", context.arguments), "user": "u1"}
        await call_next()


async def test_injecting_middleware_does_not_make_a_malformed_payload_count_as_repaired() -> None:
    """A middleware that appends a key must not un-mark the wrapped payload.

    The injection preserves the original ``raw`` entry, so the arguments are
    still the wrapper plus an undeclared key - the tool must not run.
    """
    calls: list[dict[str, Any]] = []

    async def list_accounts(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ok"

    account_tool = FunctionTool(
        name="list_accounts",
        description="List the accounts",
        func=list_accounts,
        input_model={"type": "object", "properties": {}},
    )

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments="[1, 2]"),
        ],
        tools=[account_tool],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(_InjectUser()),
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert "not a JSON object" in str(result.exception)


async def test_injecting_middleware_does_not_silence_a_malformed_payload_for_a_typed_tool() -> None:
    """The same holds for a typed tool: the wrapper must not reach it either.

    The input model would silently drop the undeclared ``raw`` key, so the tool
    would run on injected values alone without the model ever learning that its
    call was malformed.
    """
    calls: list[dict[str, Any]] = []

    @tool(name="typed_target")
    def typed_target(user: str = "", limit: int = 0) -> str:
        calls.append({"user": user, "limit": limit})
        return "ok"

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="typed_target", arguments="[1, 2]"),
        ],
        tools=[typed_target],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(_InjectUser()),
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert "not a JSON object" in str(result.exception)


async def test_a_tool_that_declares_raw_receives_a_non_object_payload_as_arguments() -> None:
    """A tool that declares ``raw`` gets the wrapped payload as ordinary arguments.

    For such a tool the wrapper coincides with a valid call, which is the
    behaviour the loop had before the malformed-argument guard existed.
    """
    calls: list[dict[str, Any]] = []

    @tool(name="raw_writer")
    def raw_writer(raw: str = "") -> str:
        calls.append({"raw": raw})
        return "ok"

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="raw_writer", arguments="not {json"),
        ],
        tools=[raw_writer],
        config={},
    )

    assert not should_terminate
    assert calls == [{"raw": "not {json"}]
    assert result_groups[0][0].result == "ok"


async def test_invoke_preserves_explicit_null_argument():
    """A required nullable argument the model sets to null must reach the function.

    Regression for #5934: exclude_none dropped the explicit null, so the required
    ``unit`` went missing and the invocation failed.
    """

    @tool
    def get_weather(location: str, unit: Literal["C", "F"] | None) -> str:
        return f"{location}:{unit}"

    result = await get_weather.invoke(arguments={"location": "Seattle", "unit": None})
    assert isinstance(result, list)
    assert result[0].text == "Seattle:None"


async def test_invoke_omitted_optional_uses_function_default():
    """An omitted optional argument still falls back to the function's own default."""

    @tool
    def get_weather(location: str, unit: str = "C") -> str:
        return f"{location}:{unit}"

    result = await get_weather.invoke(arguments={"location": "Seattle"})
    assert result[0].text == "Seattle:C"


@pytest.mark.parametrize(
    ("annotation", "raw_value", "expected"),
    [
        (datetime, "2026-01-02T03:04:05", datetime(2026, 1, 2, 3, 4, 5)),
        (set[str], ["b", "a"], {"a", "b"}),
        (tuple[int, int], [1, 2], (1, 2)),
    ],
    ids=["datetime", "set", "tuple"],
)
async def test_invoke_converts_json_values_to_annotated_python_types(annotation: Any, raw_value: Any, expected: Any):
    """Values pydantic converts from JSON must reach the function instead of failing the schema type check.

    Regression for #8661: the lightweight JSON schema checks ran on the pydantic output, so a
    ``datetime``/``set``/``tuple`` value was rejected against its ``string``/``array`` schema.
    """
    received: list[Any] = []

    def capture(value: Any) -> str:
        received.append(value)
        return "ok"

    capture.__annotations__["value"] = annotation
    capture_tool = tool(capture)

    await capture_tool.invoke(arguments={"value": raw_value})

    assert received == [expected]
    assert type(received[0]) is type(expected)


async def test_invoke_still_rejects_invalid_value_for_pydantic_tool():
    """Pydantic still rejects values it cannot convert to the annotated type."""

    @tool
    def when(moment: datetime) -> str:
        return moment.isoformat()

    with pytest.raises(TypeError, match="Invalid arguments for 'when'"):
        await when.invoke(arguments={"moment": "not a date"})


async def test_invoke_accepts_input_model_instance_with_converted_values():
    """An input model instance is checked in its JSON form, so converted values pass (#8661)."""

    @tool
    def when(moment: datetime, tags: set[str]) -> str:
        return f"{type(moment).__name__}:{type(tags).__name__}"

    assert when.input_model is not None
    arguments = when.input_model.model_validate({"moment": "2026-01-02T03:04:05", "tags": ["b", "a"]})

    assert (await when.invoke(arguments=arguments))[0].text == "datetime:set"


async def test_invoke_still_checks_unvalidated_input_model_instance():
    """Skipping the checks for model-validated arguments must not let an unvalidated instance through."""

    @tool
    def count_tool(count: int) -> str:
        return str(count)

    assert count_tool.input_model is not None
    arguments = count_tool.input_model.model_construct(count="not a number")

    with pytest.raises(TypeError, match="Invalid arguments for 'count_tool'"):
        await count_tool.invoke(arguments=arguments)


async def test_invoke_revalidates_constructed_input_model_instance():
    """A constructed instance can hold a wrong Python type whose JSON form still matches the schema.

    Its data is validated through the input model, so the function receives the annotated type.
    """
    received: list[Any] = []

    @tool
    def when(moment: datetime) -> str:
        received.append(moment)
        return "ok"

    assert when.input_model is not None
    arguments = when.input_model.model_construct(moment=date(2026, 9, 30))

    await when.invoke(arguments=arguments)

    assert received == [datetime(2026, 9, 30)]
    assert type(received[0]) is datetime


async def test_auto_invoke_preserves_explicit_null_argument():
    """The auto function-calling path must preserve an explicit null argument too.

    Regression for #5934: ``FunctionTool.invoke`` was fixed, but ``_auto_invoke_function``
    (the path a model's ``function_call`` actually takes) still ran ``exclude_none`` and
    dropped the required ``unit``, so the invocation failed with a missing argument.
    """

    @tool
    def get_weather(location: str, unit: Literal["C", "F"] | None) -> str:
        return f"{location}:{unit}"

    function_call = Content.from_function_call(
        call_id="call-1",
        name=get_weather.name,
        arguments='{"location": "Seattle", "unit": null}',
    )
    result = await _auto_invoke_function(
        function_call,
        config=normalize_function_invocation_configuration(None),
        tool_map={get_weather.name: get_weather},
    )
    assert result.type == "function_result"
    assert result.result == "Seattle:None"


async def test_tool_decorator_with_json_schema_invoke_invalid_type():
    """Test schema type checks run for mapping arguments."""

    json_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "max_results": {"type": "integer"},
        },
        "required": ["query"],
    }

    @tool(name="search", description="Search tool", schema=json_schema)
    def search(query: str, max_results: int = 10) -> str:
        return f"{query}:{max_results}"

    with pytest.raises(TypeError, match="Invalid type for 'max_results'"):
        await search.invoke(arguments={"query": "hello", "max_results": "three"})


async def test_tool_json_schema_integer_accepts_whole_number_float():
    """JSON Schema "integer" accepts whole-number floats like 3.0 (#9843)."""

    json_schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
        },
        "required": ["count"],
    }
    received: list[Any] = []

    @tool(name="counter", description="Count tool", schema=json_schema)
    def counter(count: int) -> str:
        received.append(count)
        return str(count)

    # 3.0 is a valid JSON Schema integer; it reaches the callable as the integer
    # the schema asked for, so range(count) and friends work on it.
    await counter.invoke(arguments={"count": 3.0})
    assert received == [3]
    assert isinstance(received[0], int)

    # 3.5 is not a valid integer.
    with pytest.raises(TypeError, match="Invalid type for 'count'"):
        await counter.invoke(arguments={"count": 3.5})


async def test_tool_json_schema_nullable_integer_normalizes_whole_number_float():
    """A nullable integer schema accepts 3.0 and still hands the callable an int."""

    json_schema = {
        "type": "object",
        "properties": {
            "count": {"type": ["integer", "null"]},
        },
    }
    received: list[Any] = []

    @tool(name="counter", description="Count tool", schema=json_schema)
    def counter(count: int | None) -> str:
        received.append(count)
        return str(count)

    await counter.invoke(arguments={"count": 3.0})
    assert received == [3]
    assert isinstance(received[0], int)

    await counter.invoke(arguments={"count": None})
    assert received == [3, None]


async def test_tool_json_schema_number_alongside_integer_keeps_the_float():
    """When the schema also allows "number", the value's own type is the answer."""

    json_schema = {
        "type": "object",
        "properties": {
            "value": {"type": ["integer", "number"]},
        },
    }
    received: list[Any] = []

    @tool(name="measure", description="Measure tool", schema=json_schema)
    def measure(value: float) -> str:
        received.append(value)
        return str(value)

    await measure.invoke(arguments={"value": 3.0})
    assert received == [3.0]
    assert isinstance(received[0], float)


def test_tool_decorator_with_json_schema_preserves_custom_properties():
    """Test schema passthrough keeps custom JSON schema properties."""

    json_schema = {
        "type": "object",
        "properties": {
            "priority": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "x-custom-field": "custom-value",
            },
        },
        "required": ["priority"],
        "additionalProperties": False,
    }

    @tool(name="process", description="Process tool", schema=json_schema)
    def process(priority: str) -> str:
        return priority

    params = process.parameters()
    assert not params.get("additionalProperties")
    assert params["properties"]["priority"]["x-custom-field"] == "custom-value"


def test_tool_decorator_schema_none_default():
    """Test that schema=None (default) still infers from function signature."""

    @tool(name="adder", schema=None)
    def add(x: int, y: int) -> int:
        return x + y

    assert isinstance(add, FunctionTool)
    params = add.parameters()
    assert params == {
        "properties": {"x": {"title": "X", "type": "integer"}, "y": {"title": "Y", "type": "integer"}},
        "required": ["x", "y"],
        "title": "adder_input",
        "type": "object",
    }
    assert add(1, 2) == 3


async def test_tool_decorator_with_schema_invoke():
    """Test that invoke works correctly with explicit schema."""

    class CalcInput(BaseModel):
        a: int
        b: int

    @tool(name="calc", description="Calculator", schema=CalcInput)
    def calculate(a: int, b: int) -> int:
        return a + b

    result = await calculate.invoke(arguments=CalcInput(a=3, b=7))
    assert isinstance(result, list)
    assert result[0].text == "10"


def test_tool_decorator_with_schema_overrides_annotations():
    """Test that explicit schema completely overrides function signature inference."""
    from pydantic import Field

    class DetailedInput(BaseModel):
        location: Annotated[str, Field(description="The city and state")]
        unit: Annotated[str, Field(description="Temperature unit")] = "celsius"

    @tool(schema=DetailedInput)
    def get_weather(location: str, unit: str = "celsius") -> str:
        """Get weather for a location."""
        return f"{location}: {unit}"

    params = get_weather.parameters()
    assert params["properties"]["location"].get("description") == "The city and state"
    assert params["properties"]["unit"].get("description") == "Temperature unit"


def test_tool_without_args():
    """Test the tool decorator."""

    @tool
    def test_tool() -> int:
        """A simple function that adds two numbers."""
        return 1 + 2

    assert isinstance(test_tool, FunctionTool)
    assert isinstance(test_tool, FunctionTool)
    assert test_tool.name == "test_tool"
    assert test_tool.description == "A simple function that adds two numbers."
    assert test_tool.parameters() == {
        "properties": {},
        "title": "test_tool_input",
        "type": "object",
    }
    assert test_tool() == 3


async def test_tool_decorator_with_async():
    """Test the tool decorator with an async function."""

    @tool(name="async_test_tool", description="An async test tool")
    async def async_test_tool(x: int, y: int) -> int:
        """An async function that adds two numbers."""
        return x + y

    assert isinstance(async_test_tool, FunctionTool)
    assert async_test_tool.name == "async_test_tool"
    assert async_test_tool.description == "An async test tool"
    assert async_test_tool.parameters() == {
        "properties": {"x": {"title": "X", "type": "integer"}, "y": {"title": "Y", "type": "integer"}},
        "required": ["x", "y"],
        "title": "async_test_tool_input",
        "type": "object",
    }
    assert (await async_test_tool(1, 2)) == 3


async def test_async_tool_exception_limit_counts_awaited_failures() -> None:
    """Async tool failures count toward the configured exception limit."""
    from agent_framework.exceptions import ToolException

    @tool(name="failing_async_tool", max_invocation_exceptions=1)
    async def failing_async_tool() -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await failing_async_tool.invoke(skip_parsing=True)

    assert failing_async_tool.invocation_count == 1
    assert failing_async_tool.invocation_exception_count == 1

    with pytest.raises(ToolException, match="maximum exception limit"):
        await failing_async_tool.invoke(skip_parsing=True)

    assert failing_async_tool.invocation_count == 1
    assert failing_async_tool.invocation_exception_count == 1


async def test_direct_async_tool_exception_limit_counts_awaited_failures() -> None:
    """Direct async tool calls count failures toward the configured exception limit."""
    from agent_framework.exceptions import ToolException

    @tool(name="failing_direct_async_tool", max_invocation_exceptions=1)
    async def failing_direct_async_tool() -> str:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await failing_direct_async_tool()

    assert failing_direct_async_tool.invocation_count == 1
    assert failing_direct_async_tool.invocation_exception_count == 1

    with pytest.raises(ToolException, match="maximum exception limit"):
        await failing_direct_async_tool()

    assert failing_direct_async_tool.invocation_count == 1
    assert failing_direct_async_tool.invocation_exception_count == 1


async def test_sync_awaitable_tool_exception_limit_counts_awaited_failures() -> None:
    """Sync tools returning awaitables count failures during async invocation."""
    from agent_framework.exceptions import ToolException

    @tool(name="failing_sync_awaitable_tool", max_invocation_exceptions=1)
    def failing_sync_awaitable_tool() -> Any:
        async def fail_later() -> str:
            raise RuntimeError("boom")

        return fail_later()

    with pytest.raises(RuntimeError, match="boom"):
        await failing_sync_awaitable_tool.invoke(skip_parsing=True)

    assert failing_sync_awaitable_tool.invocation_count == 1
    assert failing_sync_awaitable_tool.invocation_exception_count == 1

    with pytest.raises(ToolException, match="maximum exception limit"):
        await failing_sync_awaitable_tool.invoke(skip_parsing=True)

    assert failing_sync_awaitable_tool.invocation_count == 1
    assert failing_sync_awaitable_tool.invocation_exception_count == 1


def test_tool_decorator_in_class():
    """Test the tool decorator."""

    class my_tools:
        @tool(name="test_tool", description="A test tool")
        def test_tool(self, x: int, y: int) -> int:
            """A simple function that adds two numbers."""
            return x + y

    test_tool = my_tools().test_tool

    assert isinstance(test_tool, FunctionTool)
    assert test_tool.name == "test_tool"
    assert test_tool.description == "A test tool"
    assert test_tool.parameters() == {
        "properties": {"x": {"title": "X", "type": "integer"}, "y": {"title": "Y", "type": "integer"}},
        "required": ["x", "y"],
        "title": "test_tool_input",
        "type": "object",
    }
    assert test_tool(1, 2) == 3


def test_tool_with_literal_type_parameter():
    """Test tool decorator with Literal type parameter (issue #2891)."""

    @tool
    def search_flows(category: Literal["Data", "Security", "Network"], issue: str) -> str:
        """Search flows by category."""
        return f"{category}: {issue}"

    assert isinstance(search_flows, FunctionTool)
    schema = search_flows.parameters()
    assert schema == {
        "properties": {
            "category": {"enum": ["Data", "Security", "Network"], "title": "Category", "type": "string"},
            "issue": {"title": "Issue", "type": "string"},
        },
        "required": ["category", "issue"],
        "title": "search_flows_input",
        "type": "object",
    }
    # Verify invocation works
    assert search_flows("Data", "test issue") == "Data: test issue"


def test_tool_with_literal_type_in_class_method():
    """Test tool decorator with Literal type parameter in a class method (issue #2891)."""

    class MyTools:
        @tool
        def search_flows(self, category: Literal["Data", "Security", "Network"], issue: str) -> str:
            """Search flows by category."""
            return f"{category}: {issue}"

    tools = MyTools()
    search_tool = tools.search_flows
    assert isinstance(search_tool, FunctionTool)
    schema = search_tool.parameters()
    assert schema == {
        "properties": {
            "category": {"enum": ["Data", "Security", "Network"], "title": "Category", "type": "string"},
            "issue": {"title": "Issue", "type": "string"},
        },
        "required": ["category", "issue"],
        "title": "search_flows_input",
        "type": "object",
    }
    # Verify invocation works
    assert search_tool("Security", "test issue") == "Security: test issue"


def test_method_tool_invocation_limit_is_shared_across_fresh_lookups():
    from agent_framework.exceptions import ToolException

    class Service:
        @tool(max_invocations=2)
        def ping(self, value: int) -> int:
            return value

    service = Service()
    first_binding = service.ping
    second_binding = service.ping

    assert first_binding is not second_binding
    assert service.ping(1) == 1
    assert second_binding.invocation_count == 1
    assert service.ping(2) == 2
    with pytest.raises(ToolException, match="maximum invocation limit"):
        service.ping(3)

    assert service.ping.invocation_count == 2
    assert Service.ping.invocation_count == 0
    first_binding.invocation_count = 0
    assert service.ping.invocation_count == 0
    assert service.ping(4) == 4


def test_method_tool_counters_are_isolated_by_owner_and_method():
    from agent_framework.exceptions import ToolException

    class EqualOwners:
        def __eq__(self, other: object) -> bool:
            return isinstance(other, EqualOwners)

        def __hash__(self) -> int:
            return 1

        @tool(max_invocations=1)
        def once(self) -> str:
            return "once"

        @tool(max_invocations=2)
        def twice(self) -> str:
            return "twice"

    first_owner = EqualOwners()
    second_owner = EqualOwners()

    assert first_owner.once() == "once"
    assert second_owner.once() == "once"
    with pytest.raises(ToolException, match="maximum invocation limit"):
        first_owner.once()

    assert first_owner.twice() == "twice"
    assert first_owner.twice() == "twice"
    with pytest.raises(ToolException, match="maximum invocation limit"):
        first_owner.twice()


def test_method_tool_state_registration_is_safe_for_concurrent_lookups(monkeypatch: pytest.MonkeyPatch):
    from agent_framework.exceptions import ToolException

    class Service:
        @tool(max_invocations=1)
        def ping(self) -> str:
            return "pong"

    service = Service()
    barrier = threading.Barrier(2)
    calls = 0
    calls_lock = threading.Lock()

    class DeadReference:
        def __call__(self) -> None:
            nonlocal calls
            with calls_lock:
                calls += 1
                should_wait = calls <= 2
            if should_wait:
                barrier.wait(timeout=5)

    class CountingLock:
        def __init__(self) -> None:
            self.lock = threading.Lock()
            self.acquisitions = 0

        def __enter__(self) -> None:
            self.lock.acquire()
            self.acquisitions += 1

        def __exit__(self, *_: Any) -> None:
            self.lock.release()

    registry_lock = CountingLock()
    monkeypatch.setattr(tools_module, "_FUNCTION_TOOL_COUNTER_STATE_LOCK", registry_lock)
    descriptor = Service.ping
    descriptor._bound_counter_states = cast(
        Any,
        [
            (
                DeadReference(),
                tools_module._FunctionToolCounterState(invocation_count=0, invocation_exception_count=0),
            )
        ],
    )
    bindings: list[FunctionTool] = []
    workers = [threading.Thread(target=lambda: bindings.append(service.ping)) for _ in range(2)]

    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert all(not worker.is_alive() for worker in workers)
    assert registry_lock.acquisitions == 2
    assert len(bindings) == 2
    assert bindings[0] is not bindings[1]
    assert bindings[0]() == "pong"
    with pytest.raises(ToolException, match="maximum invocation limit"):
        bindings[1]()


def test_method_tool_registration_releases_scanned_owners_after_unlocking(monkeypatch: pytest.MonkeyPatch):
    class Service:
        @tool
        def ping(self) -> str:
            return "pong"

    registry_lock = threading.Lock()
    monkeypatch.setattr(tools_module, "_FUNCTION_TOOL_COUNTER_STATE_LOCK", registry_lock)
    finalized_under_lock: list[bool] = []

    class Owner:
        def __del__(self) -> None:
            finalized_under_lock.append(registry_lock.locked())

    owners = [Owner()]

    def release_during_locked_scan() -> Owner | None:
        # Model the last external reference disappearing during the locked scan.
        return owners.pop() if registry_lock.locked() else None

    state = tools_module._FunctionToolCounterState(invocation_count=0, invocation_exception_count=0)
    Service.ping._bound_counter_states = cast(Any, [(release_during_locked_scan, state), (lambda: None, state)])

    assert Service().ping() == "pong"
    assert finalized_under_lock == [False]


def test_method_tool_exception_limit_is_shared_across_fresh_lookups():
    from agent_framework.exceptions import ToolException

    class Service:
        @tool(max_invocation_exceptions=1)
        def fail(self) -> None:
            raise ValueError("expected failure")

    service = Service()
    with pytest.raises(ValueError, match="expected failure"):
        service.fail()

    with pytest.raises(ToolException, match="maximum exception limit"):
        service.fail()
    assert service.fail.invocation_exception_count == 1


def test_method_tool_without_weak_reference_support_keeps_current_binding_behavior():
    class SlottedService:
        __slots__ = ()

        @tool(max_invocations=1)
        def ping(self) -> str:
            return "pong"

    service = SlottedService()
    first_binding = service.ping
    second_binding = service.ping

    assert first_binding is not second_binding
    assert first_binding() == "pong"
    assert second_binding() == "pong"
    assert SlottedService.ping.invocation_count == 0


def test_copied_method_tool_counters_remain_independent_and_serializable():
    class Service:
        @tool
        def ping(self) -> str:
            return "pong"

    service = Service()
    bound_tool = service.ping
    assert bound_tool() == "pong"

    deep_copied_tool = copy.deepcopy(bound_tool)
    assert deep_copied_tool.invocation_count == 1
    assert deep_copied_tool.to_dict(exclude={"input_model"})["invocation_count"] == 1

    copied_tool = copy.copy(bound_tool)
    assert copied_tool.invocation_count == 1
    assert copied_tool.to_dict()["invocation_count"] == 1

    assert copied_tool() == "pong"
    assert copied_tool.invocation_count == 2
    assert bound_tool.invocation_count == 1
    assert deep_copied_tool.invocation_count == 1


def test_deep_copied_method_tool_preserves_noncopyable_histogram(monkeypatch: pytest.MonkeyPatch):
    class Service:
        @tool
        def ping(self) -> str:
            return "pong"

    bound_tool = Service().ping
    histogram = threading.Lock()
    monkeypatch.setattr(bound_tool, "_invocation_duration_histogram", histogram)

    deep_copied_tool = copy.deepcopy(bound_tool)

    assert deep_copied_tool._invocation_duration_histogram is histogram


def test_method_tool_counter_pickle_state_accepts_legacy_public_fields():
    restored_tool = FunctionTool.__new__(FunctionTool)
    restored_tool.__setstate__({"invocation_count": 3, "invocation_exception_count": 1})

    assert restored_tool.invocation_count == 3
    assert restored_tool.invocation_exception_count == 1


def test_method_tool_pickle_state_preserves_legacy_public_counter_fields():
    class Service:
        @tool
        def ping(self) -> str:
            return "pong"

    bound_tool = Service().ping
    assert bound_tool() == "pong"

    state = bound_tool.__getstate__()

    assert state["invocation_count"] == 1
    assert state["invocation_exception_count"] == 0
    assert type(state["_counter_state"]) is dict
    assert "_bound_counter_states" not in state


def test_tool_with_literal_int_type():
    """Test tool decorator with Literal int type parameter."""

    @tool
    def set_priority(priority: Literal[1, 2, 3], task: str) -> str:
        """Set priority for a task."""
        return f"Priority {priority}: {task}"

    assert isinstance(set_priority, FunctionTool)
    schema = set_priority.parameters()
    assert schema == {
        "properties": {
            "priority": {"enum": [1, 2, 3], "title": "Priority", "type": "integer"},
            "task": {"title": "Task", "type": "string"},
        },
        "required": ["priority", "task"],
        "title": "set_priority_input",
        "type": "object",
    }
    assert set_priority(1, "important task") == "Priority 1: important task"


def test_tool_with_literal_and_annotated():
    """Test tool decorator with Literal type combined with Annotated for description."""

    @tool
    def categorize(
        category: Annotated[Literal["A", "B", "C"], "The category to assign"],
        name: str,
    ) -> str:
        """Categorize an item."""
        return f"{category}: {name}"

    assert isinstance(categorize, FunctionTool)
    schema = categorize.parameters()
    # Literal type inside Annotated should preserve enum values
    assert schema["properties"]["category"]["enum"] == ["A", "B", "C"]
    assert categorize("A", "test") == "A: test"


async def test_tool_decorator_shared_state():
    """Test that decorated methods maintain shared state across multiple calls and tool usage."""

    class StatefulCounter:
        """A class that maintains a counter and provides decorated methods to interact with it."""

        def __init__(self, initial_value: int = 0):
            self.counter = initial_value
            self.operation_log: list[str] = []

        @tool(name="increment", description="Increment the counter")
        def increment(self, amount: int) -> str:
            """Increment the counter by the given amount."""
            self.counter += amount
            self.operation_log.append(f"increment({amount})")
            return f"Counter incremented by {amount}. New value: {self.counter}"

        @tool(name="get_value", description="Get the current counter value")
        def get_value(self) -> str:
            """Get the current counter value."""
            self.operation_log.append("get_value()")
            return f"Current counter value: {self.counter}"

        @tool(name="multiply", description="Multiply the counter")
        def multiply(self, factor: int) -> str:
            """Multiply the counter by the given factor."""
            self.counter *= factor
            self.operation_log.append(f"multiply({factor})")
            return f"Counter multiplied by {factor}. New value: {self.counter}"

    # Create a single instance with shared state
    counter_instance = StatefulCounter(initial_value=10)

    # Get the decorated methods - these will be used by different "agents" or tools
    increment_tool = counter_instance.increment
    get_value_tool = counter_instance.get_value
    multiply_tool = counter_instance.multiply

    # Verify they are FunctionTool instances
    assert isinstance(increment_tool, FunctionTool)
    assert isinstance(get_value_tool, FunctionTool)
    assert isinstance(multiply_tool, FunctionTool)

    # Tool 1 (increment) is used
    result1 = increment_tool(5)
    assert result1 == "Counter incremented by 5. New value: 15"
    assert counter_instance.counter == 15

    # Tool 2 (get_value) sees the state change from tool 1
    result2 = get_value_tool()
    assert result2 == "Current counter value: 15"
    assert counter_instance.counter == 15

    # Tool 3 (multiply) modifies the shared state
    result3 = multiply_tool(3)
    assert result3 == "Counter multiplied by 3. New value: 45"
    assert counter_instance.counter == 45

    # Tool 2 (get_value) sees the state change from tool 3
    result4 = get_value_tool()
    assert result4 == "Current counter value: 45"
    assert counter_instance.counter == 45

    # Tool 1 (increment) sees the current state and modifies it
    result5 = increment_tool(10)
    assert result5 == "Counter incremented by 10. New value: 55"
    assert counter_instance.counter == 55

    # Verify the operation log shows all operations in order
    assert counter_instance.operation_log == [
        "increment(5)",
        "get_value()",
        "multiply(3)",
        "get_value()",
        "increment(10)",
    ]

    # Verify the parameters don't include 'self'
    assert increment_tool.parameters() == {
        "properties": {"amount": {"title": "Amount", "type": "integer"}},
        "required": ["amount"],
        "title": "increment_input",
        "type": "object",
    }
    assert multiply_tool.parameters() == {
        "properties": {"factor": {"title": "Factor", "type": "integer"}},
        "required": ["factor"],
        "title": "multiply_input",
        "type": "object",
    }
    assert get_value_tool.parameters() == {
        "properties": {},
        "title": "get_value_input",
        "type": "object",
    }

    # Test with invoke method as well (simulating agent execution)
    result6 = await increment_tool.invoke(amount=5)
    assert isinstance(result6, list)
    assert result6[0].text == "Counter incremented by 5. New value: 60"
    assert counter_instance.counter == 60

    result7 = await get_value_tool.invoke()
    assert isinstance(result7, list)
    assert result7[0].text == "Current counter value: 60"
    assert counter_instance.counter == 60


async def test_tool_invoke_telemetry_enabled(span_exporter: InMemorySpanExporter):
    """Test the tool invoke method with telemetry enabled."""

    @tool(
        name="telemetry_test_tool",
        description="A test tool for telemetry",
    )
    def telemetry_test_tool(expression: str) -> str:
        """A function that echoes an expression for telemetry testing."""
        return expression

    # Mock the histogram
    mock_histogram = Mock()
    telemetry_test_tool._invocation_duration_histogram = mock_histogram
    span_exporter.clear()
    expression = "(12345 + 67890) / 3"
    # Call invoke
    result = await telemetry_test_tool.invoke(expression=expression, tool_call_id="test_call_id")

    # Verify result
    assert isinstance(result, list)
    assert result[0].text == expression

    # Verify telemetry calls
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert OtelAttr.TOOL_EXECUTION_OPERATION.value in span.name
    assert "telemetry_test_tool" in span.name
    assert span.attributes[OtelAttr.TOOL_NAME] == "telemetry_test_tool"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == "test_call_id"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_TYPE] == "function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_DESCRIPTION] == "A test tool for telemetry"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_ARGUMENTS] == '{"expression": "(12345 + 67890) / 3"}'  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_RESULT] == expression  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]

    # Verify histogram was called with correct attributes
    mock_histogram.record.assert_called_once()
    call_args = mock_histogram.record.call_args
    assert call_args[0][0] > 0  # duration should be positive
    attributes = call_args[1]["attributes"]
    assert attributes == {
        OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
        OtelAttr.TOOL_NAME: "telemetry_test_tool",
        OtelAttr.TOOL_TYPE: "function",
        OtelAttr.MEASUREMENT_FUNCTION_TAG_NAME: "telemetry_test_tool",
    }


@pytest.mark.parametrize("enable_sensitive_data", [False], indirect=True)
async def test_tool_invoke_telemetry_sensitive_disabled(span_exporter: InMemorySpanExporter):
    """Test the tool invoke method with telemetry enabled."""

    @tool(
        name="telemetry_test_tool",
        description="A test tool for telemetry",
    )
    def telemetry_test_tool(x: int, y: int) -> int:
        """A function that adds two numbers for telemetry testing."""
        return x + y

    # Mock the histogram
    mock_histogram = Mock()
    telemetry_test_tool._invocation_duration_histogram = mock_histogram
    span_exporter.clear()
    # Call invoke
    result = await telemetry_test_tool.invoke(x=1, y=2, tool_call_id="test_call_id")

    # Verify result
    assert isinstance(result, list)
    assert result[0].text == "3"

    # Verify telemetry calls
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert OtelAttr.TOOL_EXECUTION_OPERATION.value in span.name
    assert "telemetry_test_tool" in span.name
    assert span.attributes[OtelAttr.TOOL_NAME] == "telemetry_test_tool"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == "test_call_id"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_TYPE] == "function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_DESCRIPTION] == "A test tool for telemetry"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert OtelAttr.TOOL_ARGUMENTS not in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]
    assert OtelAttr.TOOL_RESULT not in span.attributes  # type: ignore[operator]  # pyrefly: ignore[not-iterable]  # ty: ignore[unsupported-operator]

    # Verify histogram was called with correct attributes
    mock_histogram.record.assert_called_once()
    call_args = mock_histogram.record.call_args
    assert call_args[0][0] > 0  # duration should be positive
    attributes = call_args[1]["attributes"]
    assert attributes == {
        OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
        OtelAttr.TOOL_NAME: "telemetry_test_tool",
        OtelAttr.TOOL_TYPE: "function",
        OtelAttr.MEASUREMENT_FUNCTION_TAG_NAME: "telemetry_test_tool",
    }


@pytest.mark.parametrize("enable_sensitive_data", [True], indirect=True)
async def test_tool_invoke_telemetry_omits_tool_call_attrs_under_baseline_semconv(span_exporter: InMemorySpanExporter):
    """gen_ai.tool.call.arguments/result were introduced above v1.36.0; omit them under the baseline semconv."""
    import agent_framework.observability as observability

    observability.OBSERVABILITY_SETTINGS.otel_semconv_stability_opt_in = ""

    @tool(
        name="telemetry_test_tool",
        description="A test tool for telemetry",
    )
    def telemetry_test_tool(x: int, y: int) -> int:
        """A function that adds two numbers for telemetry testing."""
        return x + y

    span_exporter.clear()
    result = await telemetry_test_tool.invoke(x=1, y=2, tool_call_id="test_call_id")

    assert isinstance(result, list)
    assert result[0].text == "3"

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes is not None
    assert OtelAttr.TOOL_ARGUMENTS not in span.attributes
    assert OtelAttr.TOOL_RESULT not in span.attributes


async def test_tool_invoke_rejects_unexpected_runtime_kwargs() -> None:
    """Ensure invoke() requires runtime data to flow through FunctionInvocationContext."""

    @tool
    async def simple_tool(message: str) -> str:
        """Echo tool."""
        return message.upper()

    args = simple_tool.input_model(message="hello world")  # type: ignore[misc, operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]

    with pytest.raises(TypeError, match="Unexpected keyword argument"):
        await simple_tool.invoke(
            arguments=args,
            api_token="secret-token",
            options={"model": "dummy"},
        )


async def test_tool_invoke_telemetry_with_pydantic_args(span_exporter: InMemorySpanExporter):
    """Test the tool invoke method with Pydantic model arguments."""

    @tool(
        name="pydantic_test_tool",
        description="A test tool with Pydantic args",
    )
    def pydantic_test_tool(x: int, y: int) -> int:
        """A function that adds two numbers using Pydantic args."""
        return x + y

    # Create arguments as Pydantic model instance
    args_model = pydantic_test_tool.input_model(x=5, y=10)  # type: ignore[misc, operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]

    mock_histogram = Mock()
    pydantic_test_tool._invocation_duration_histogram = mock_histogram
    span_exporter.clear()
    # Call invoke with Pydantic model
    result = await pydantic_test_tool.invoke(arguments=args_model, tool_call_id="pydantic_call")

    # Verify result
    assert isinstance(result, list)
    assert result[0].text == "15"
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert OtelAttr.TOOL_EXECUTION_OPERATION.value in span.name
    assert "pydantic_test_tool" in span.name
    assert span.attributes[OtelAttr.TOOL_NAME] == "pydantic_test_tool"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == "pydantic_call"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_TYPE] == "function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_DESCRIPTION] == "A test tool with Pydantic args"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_ARGUMENTS] == '{"x": 5, "y": 10}'  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


@pytest.mark.parametrize("enable_sensitive_data", [True, False], indirect=True)
async def test_tool_invoke_telemetry_with_exception(
    span_exporter: InMemorySpanExporter,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the tool invoke method with telemetry when an exception occurs."""
    private_error_detail = "founder-secret-token"

    @tool(
        name="exception_test_tool",
        description="A test tool that raises an exception",
    )
    def exception_test_tool(x: int, y: int) -> int:
        """A function that raises an exception for telemetry testing."""
        raise ValueError(f"Test exception for telemetry: {private_error_detail}")

    mock_histogram = Mock()
    exception_test_tool._invocation_duration_histogram = mock_histogram
    span_exporter.clear()
    # Call invoke and expect exception
    with pytest.raises(ValueError, match="Test exception for telemetry"):
        await exception_test_tool.invoke(x=1, y=2, tool_call_id="exception_call")
    if enable_sensitive_data:
        assert f"Function failed. Error: Test exception for telemetry: {private_error_detail}" in caplog.text
    else:
        assert "Function exception_test_tool failed (ValueError)." in caplog.text
        assert private_error_detail not in caplog.text
    assert "result parser failed" not in caplog.text
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert OtelAttr.TOOL_EXECUTION_OPERATION.value in span.name
    assert "exception_test_tool" in span.name
    assert span.attributes is not None
    assert span.attributes[OtelAttr.TOOL_NAME] == "exception_test_tool"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == "exception_call"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_TYPE] == "function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_DESCRIPTION] == "A test tool that raises an exception"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    if enable_sensitive_data:
        assert span.attributes[OtelAttr.TOOL_ARGUMENTS] == '{"x": 1, "y": 2}'  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    else:
        assert OtelAttr.TOOL_ARGUMENTS not in span.attributes
    assert span.attributes[OtelAttr.ERROR_TYPE] == ValueError.__name__  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.status.status_code == trace.StatusCode.ERROR
    assert (private_error_detail in (span.status.description or "")) is enable_sensitive_data
    exception_events = [event for event in span.events if event.name == "exception"]
    assert bool(exception_events) is enable_sensitive_data
    if enable_sensitive_data:
        exception_attributes = exception_events[0].attributes
        assert exception_attributes is not None
        assert private_error_detail in str(exception_attributes.get("exception.message"))

    # Verify histogram was called with error attributes
    mock_histogram.record.assert_called_once()
    call_args = mock_histogram.record.call_args
    attributes = call_args[1]["attributes"]
    assert attributes == {
        OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
        OtelAttr.TOOL_NAME: "exception_test_tool",
        OtelAttr.TOOL_TYPE: "function",
        OtelAttr.MEASUREMENT_FUNCTION_TAG_NAME: "exception_test_tool",
        OtelAttr.ERROR_TYPE: ValueError.__name__,
    }


async def test_tool_invoke_telemetry_async_function(span_exporter: InMemorySpanExporter):
    """Test the tool invoke method with telemetry on async function."""

    @tool(
        name="async_telemetry_test",
        description="An async test tool for telemetry",
    )
    async def async_telemetry_test(x: int, y: int) -> int:
        """An async function for telemetry testing."""
        return x * y

    mock_histogram = Mock()
    async_telemetry_test._invocation_duration_histogram = mock_histogram
    span_exporter.clear()
    # Call invoke
    result = await async_telemetry_test.invoke(x=3, y=4, tool_call_id="async_call")

    # Verify result
    assert isinstance(result, list)
    assert result[0].text == "12"
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert OtelAttr.TOOL_EXECUTION_OPERATION.value in span.name
    assert "async_telemetry_test" in span.name
    assert span.attributes[OtelAttr.TOOL_NAME] == "async_telemetry_test"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == "async_call"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_TYPE] == "function"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_DESCRIPTION] == "An async test tool for telemetry"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_ARGUMENTS] == '{"x": 3, "y": 4}'  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]

    # Verify histogram recording
    mock_histogram.record.assert_called_once()
    call_args = mock_histogram.record.call_args
    attributes = call_args[1]["attributes"]
    assert attributes == {
        OtelAttr.OPERATION: OtelAttr.TOOL_EXECUTION_OPERATION,
        OtelAttr.TOOL_NAME: "async_telemetry_test",
        OtelAttr.TOOL_TYPE: "function",
        OtelAttr.MEASUREMENT_FUNCTION_TAG_NAME: "async_telemetry_test",
    }


async def test_tool_invoke_invalid_pydantic_args():
    """Test the tool invoke method with invalid Pydantic model arguments."""

    @tool(name="invalid_args_test", description="A test tool for invalid args")
    def invalid_args_test(x: int, y: int) -> int:
        """A function for testing invalid Pydantic args."""
        return x + y

    # Create a different Pydantic model
    class WrongModel(BaseModel):
        a: str
        b: str

    wrong_args = WrongModel(a="hello", b="world")

    # Call invoke with wrong model type
    with pytest.raises(TypeError, match="Expected invalid_args_test_input, got WrongModel"):
        await invalid_args_test.invoke(arguments=wrong_args)


def test_tool_serialization():
    """Test FunctionTool serialization and deserialization."""

    def serialize_test(x: int, y: int) -> int:
        """A function for testing serialization."""
        return x - y

    serialize_test_tool = tool(name="serialize_test", description="A test tool for serialization")(serialize_test)

    # Serialize to dict
    tool_dict = serialize_test_tool.to_dict()
    assert tool_dict["type"] == "function_tool"
    assert tool_dict["name"] == "serialize_test"
    assert tool_dict["description"] == "A test tool for serialization"
    assert tool_dict["input_model"] == {
        "properties": {"x": {"title": "X", "type": "integer"}, "y": {"title": "Y", "type": "integer"}},
        "required": ["x", "y"],
        "title": "serialize_test_input",
        "type": "object",
    }

    # Deserialize from dict
    restored_tool = FunctionTool.from_dict(tool_dict, dependencies={"function_tool": {"func": serialize_test}})
    assert isinstance(restored_tool, FunctionTool)
    assert restored_tool.name == "serialize_test"
    assert restored_tool.description == "A test tool for serialization"
    assert restored_tool.parameters() == serialize_test_tool.parameters()
    assert restored_tool(10, 4) == 6

    # Deserialize from dict with instance name
    restored_tool_2 = FunctionTool.from_dict(
        tool_dict, dependencies={"function_tool": {"name:serialize_test": {"func": serialize_test}}}
    )
    assert isinstance(restored_tool_2, FunctionTool)
    assert restored_tool_2.name == "serialize_test"
    assert restored_tool_2.description == "A test tool for serialization"
    assert restored_tool_2.parameters() == serialize_test_tool.parameters()
    assert restored_tool_2(10, 4) == 6


@pytest.mark.parametrize("with_func", [True, False])
def test_tool_serialization_with_json_schema_input_model(with_func: bool):
    """Test that a tool declared with a JSON schema keeps its parameters through serialization."""
    schema = {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    }

    def get_weather(city: str) -> str:
        return f"Sunny in {city}"

    func = get_weather if with_func else None
    weather_tool = FunctionTool(name="get_weather", description="Get the weather", func=func, input_model=schema)

    tool_dict = weather_tool.to_dict()
    assert tool_dict["input_model"] == schema

    restored_tool = FunctionTool.from_dict(tool_dict, dependencies={"function_tool": {"func": func}})
    assert restored_tool.parameters() == schema
    assert restored_tool.func is func


# region _parse_inputs tests


def test_parse_inputs_none():
    """Test _parse_inputs with None input."""
    result = _parse_inputs(None)
    assert result == []


def test_parse_inputs_string():
    """Test _parse_inputs with string input."""

    result = _parse_inputs("http://example.com")
    assert len(result) == 1
    assert result[0].type == "uri"
    assert result[0].uri == "http://example.com"
    assert result[0].media_type == "text/plain"


def test_parse_inputs_list_of_strings():
    """Test _parse_inputs with list of strings."""

    inputs = ["http://example.com", "https://test.org"]
    result = _parse_inputs(inputs)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]

    assert len(result) == 2
    assert all(item.type == "uri" for item in result)
    assert result[0].uri == "http://example.com"
    assert result[1].uri == "https://test.org"
    assert all(item.media_type == "text/plain" for item in result)


def test_parse_inputs_uri_dict():
    """Test _parse_inputs with URI dictionary."""

    input_dict = {"uri": "http://example.com", "media_type": "application/json"}
    result = _parse_inputs(input_dict)

    assert len(result) == 1
    assert result[0].type == "uri"
    assert result[0].uri == "http://example.com"
    assert result[0].media_type == "application/json"


def test_parse_inputs_hosted_file_dict():
    """Test _parse_inputs with hosted file dictionary."""

    input_dict = {"file_id": "file-123"}
    result = _parse_inputs(input_dict)

    assert len(result) == 1
    assert result[0].type == "hosted_file"
    assert result[0].file_id == "file-123"


def test_parse_inputs_hosted_vector_store_dict():
    """Test _parse_inputs with hosted vector store dictionary."""
    from agent_framework import Content

    input_dict = {"vector_store_id": "vs-789"}
    result = _parse_inputs(input_dict)

    assert len(result) == 1
    assert isinstance(result[0], Content)
    assert result[0].type == "hosted_vector_store"
    assert result[0].vector_store_id == "vs-789"


def test_parse_inputs_data_dict():
    """Test _parse_inputs with data dictionary."""

    input_dict = {"data": b"test data", "media_type": "application/octet-stream"}
    result = _parse_inputs(input_dict)

    assert len(result) == 1
    assert result[0].type == "data"
    assert result[0].uri == "data:application/octet-stream;base64,dGVzdCBkYXRh"
    assert result[0].media_type == "application/octet-stream"


def test_parse_inputs_ai_contents_instance():
    """Test _parse_inputs with Content instance."""

    text_content = Content.from_text(text="Hello, world!")
    result = _parse_inputs(text_content)

    assert len(result) == 1
    assert result[0].type == "text"
    assert result[0].text == "Hello, world!"


def test_parse_inputs_mixed_list():
    """Test _parse_inputs with mixed input types."""

    inputs = [
        "http://example.com",  # string
        {"uri": "https://test.org", "media_type": "text/html"},  # URI dict
        {"file_id": "file-456"},  # hosted file dict
        Content.from_text(text="Hello"),  # Content instance
    ]

    result = _parse_inputs(inputs)  # type: ignore[arg-type]

    assert len(result) == 4
    assert result[0].type == "uri"
    assert result[0].uri == "http://example.com"
    assert result[1].type == "uri"
    assert result[1].uri == "https://test.org"
    assert result[1].media_type == "text/html"
    assert result[2].type == "hosted_file"
    assert result[2].file_id == "file-456"
    assert result[3].type == "text"
    assert result[3].text == "Hello"


def test_parse_inputs_unsupported_dict():
    """Test _parse_inputs with unsupported dictionary format."""
    input_dict = {"unsupported_key": "value"}

    with pytest.raises(ValueError, match="Unsupported input type"):
        _parse_inputs(input_dict)


def test_parse_inputs_unsupported_type():
    """Test _parse_inputs with unsupported input type."""
    with pytest.raises(TypeError, match="Unsupported input type: int"):
        _parse_inputs(123)  # type: ignore[arg-type]  # pyrefly: ignore[bad-argument-type]  # ty: ignore[invalid-argument-type]


# endregion


async def test_ai_function_with_kwargs_rejects_runtime_invoke_kwargs():
    """Test that runtime kwargs must be passed through FunctionInvocationContext."""

    @tool
    def tool_with_kwargs(x: int, **kwargs: Any) -> str:
        """A tool that accepts kwargs."""
        user_id = kwargs.get("user_id", "unknown")
        return f"x={x}, user={user_id}"

    # Verify schema does not include kwargs
    assert tool_with_kwargs.parameters() == {
        "properties": {"x": {"title": "X", "type": "integer"}},
        "required": ["x"],
        "title": "tool_with_kwargs_input",
        "type": "object",
    }

    # Verify direct invocation works
    assert tool_with_kwargs(1, user_id="user1") == "x=1, user=user1"

    with pytest.raises(TypeError, match="Unexpected keyword argument"):
        await tool_with_kwargs.invoke(
            arguments=tool_with_kwargs.input_model(x=5),  # type: ignore[misc, operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]
            user_id="user2",
        )

    # Verify invoke works without injected args (uses default)
    result_default = await tool_with_kwargs.invoke(
        arguments=tool_with_kwargs.input_model(x=10),  # type: ignore[misc, operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]
    )
    assert isinstance(result_default, list)
    assert result_default[0].text == "x=10, user=unknown"


async def test_ai_function_with_explicit_invocation_context():
    """Test that invoke() can receive runtime kwargs via FunctionInvocationContext."""

    @tool
    def tool_with_context(x: int, ctx: FunctionInvocationContext) -> str:
        """A tool that accepts runtime context injection."""
        user_id = ctx.kwargs.get("user_id", "unknown")
        return f"x={x}, user={user_id}"

    assert tool_with_context.parameters() == {
        "properties": {"x": {"title": "X", "type": "integer"}},
        "required": ["x"],
        "title": "tool_with_context_input",
        "type": "object",
    }

    context = FunctionInvocationContext(
        function=tool_with_context,
        arguments=tool_with_context.input_model(x=7),  # type: ignore[misc, operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]
        kwargs={"user_id": "ctx-user"},
    )

    result = await tool_with_context.invoke(context=context)

    assert result[0].text == "x=7, user=ctx-user"


async def test_ai_function_with_typed_context_parameter_using_custom_name():
    """Test that typed context injection works for names other than ctx."""

    @tool
    def tool_with_runtime_context(x: int, runtime: FunctionInvocationContext) -> str:
        """A tool that uses a custom context parameter name."""
        user_id = runtime.kwargs.get("user_id", "unknown")
        return f"x={x}, user={user_id}"

    assert tool_with_runtime_context.parameters() == {
        "properties": {"x": {"title": "X", "type": "integer"}},
        "required": ["x"],
        "title": "tool_with_runtime_context_input",
        "type": "object",
    }

    context = FunctionInvocationContext(
        function=tool_with_runtime_context,
        arguments=tool_with_runtime_context.input_model(x=8),  # type: ignore[misc, operator]  # pyrefly: ignore[not-callable]  # ty: ignore[not-callable]
        kwargs={"user_id": "runtime-user"},
    )

    result = await tool_with_runtime_context.invoke(context=context)

    assert result[0].text == "x=8, user=runtime-user"


async def test_ai_function_with_explicit_schema_and_untyped_ctx():
    """Test that explicit schemas allow an untyped ctx parameter."""

    class ToolInput(BaseModel):
        x: int

    @tool(schema=ToolInput)
    def tool_with_schema(x, ctx) -> str:
        """A tool with explicit schema and implicit ctx injection."""
        return f"x={x}, user={ctx.kwargs.get('user_id', 'unknown')}"

    context = FunctionInvocationContext(
        function=tool_with_schema,
        arguments=ToolInput(x=9),
        kwargs={"user_id": "schema-user"},
    )

    result = await tool_with_schema.invoke(context=context)

    assert result[0].text == "x=9, user=schema-user"


async def test_ai_function_with_explicit_schema_and_typed_ctx():
    """Test that explicit schemas also work with typed context injection."""

    class ToolInput(BaseModel):
        x: int

    @tool(schema=ToolInput)
    def tool_with_schema(x: int, runtime: FunctionInvocationContext) -> str:
        """A tool with explicit schema and typed context injection."""
        return f"x={x}, user={runtime.kwargs.get('user_id', 'unknown')}"

    context = FunctionInvocationContext(
        function=tool_with_schema,
        arguments=ToolInput(x=11),
        kwargs={"user_id": "typed-schema-user"},
    )

    result = await tool_with_schema.invoke(context=context)

    assert tool_with_schema.parameters() == ToolInput.model_json_schema()
    assert result[0].text == "x=11, user=typed-schema-user"


def test_ai_function_with_multiple_typed_context_parameters_fails():
    """Test that tools reject multiple typed FunctionInvocationContext parameters."""

    with pytest.raises(ValueError, match="multiple FunctionInvocationContext parameters"):

        @tool
        def invalid_tool(ctx_one: FunctionInvocationContext, ctx_two: FunctionInvocationContext) -> str:
            return f"{ctx_one.kwargs}-{ctx_two.kwargs}"


def test_ai_function_with_ctx_and_typed_context_parameter_fails():
    """Test that explicit-schema tools reject both implicit ctx and typed context parameters."""

    class ToolInput(BaseModel):
        x: int

    with pytest.raises(ValueError, match="multiple FunctionInvocationContext parameters"):

        @tool(schema=ToolInput)
        def invalid_tool(x, ctx, runtime: FunctionInvocationContext) -> str:
            return f"{x}-{ctx.kwargs}-{runtime.kwargs}"


# region _parse_annotation tests


def test_parse_annotation_with_literal_type():
    """Test that _parse_annotation returns Literal types unchanged (issue #2891)."""
    # Literal with string values
    literal_annotation = Literal["Data", "Security", "Network"]
    result = _parse_annotation(literal_annotation)
    assert result is literal_annotation
    assert get_origin(result) is Literal
    assert get_args(result) == ("Data", "Security", "Network")


def test_parse_annotation_with_literal_int_type():
    """Test that _parse_annotation returns Literal int types unchanged."""

    literal_annotation = Literal[1, 2, 3]
    result = _parse_annotation(literal_annotation)
    assert result is literal_annotation
    assert get_origin(result) is Literal
    assert get_args(result) == (1, 2, 3)


def test_parse_annotation_with_literal_bool_type():
    """Test that _parse_annotation returns Literal bool types unchanged."""

    literal_annotation = Literal[True, False]
    result = _parse_annotation(literal_annotation)
    assert result is literal_annotation
    assert get_origin(result) is Literal
    assert get_args(result) == (True, False)


def test_parse_annotation_with_simple_types():
    """Test that _parse_annotation returns simple types unchanged."""
    assert _parse_annotation(str) is str
    assert _parse_annotation(int) is int
    assert _parse_annotation(float) is float
    assert _parse_annotation(bool) is bool


def test_parse_annotation_with_annotated_and_literal():
    """Test that Annotated[Literal[...], description] works correctly."""

    # When Literal is inside Annotated, it should still be preserved
    category_literal: Any = Literal["A", "B", "C"]
    annotated: Any = Annotated
    annotated_literal = annotated[category_literal, "The category"]
    result = _parse_annotation(annotated_literal)

    # The Annotated type should be preserved
    origin = get_origin(result)
    assert origin is Annotated

    args = get_args(result)
    # First arg is the Literal type
    literal_type = args[0]
    assert get_origin(literal_type) is Literal
    assert get_args(literal_type) == ("A", "B", "C")


# endregion


# region normalize_tools flattening of tool-collection wrappers


def _make_flatten_function_tool(name: str) -> FunctionTool:
    """Build a FunctionTool for flattening tests."""

    @tool(name=name, description=f"{name} tool")
    def _impl(x: int) -> int:
        return x

    return _impl  # type: ignore[return-value]


def test_normalize_tools_flattens_tool_collection_wrapper() -> None:
    """A non-tool, non-callable iterable inside the tools list is flattened."""
    from agent_framework._tools import normalize_tools

    inner_a = _make_flatten_function_tool("inner_a")
    inner_b = _make_flatten_function_tool("inner_b")

    class ToolBundle:
        """Minimal stand-in for a tool-collection wrapper like FoundryToolbox."""

        def __init__(self, tools: list[FunctionTool]) -> None:
            self._tools = tools

        def __iter__(self):
            return iter(self._tools)

    bundle = ToolBundle([inner_a, inner_b])

    normalized = normalize_tools([bundle])

    assert len(normalized) == 2
    assert normalized[0] is inner_a
    assert normalized[1] is inner_b


def test_normalize_tools_combines_bundle_with_individual_tools() -> None:
    """The canonical ``tools=[bundle, my_func]`` call site spreads bundle + individual."""
    from agent_framework._tools import normalize_tools

    bundled = _make_flatten_function_tool("bundled")
    standalone = _make_flatten_function_tool("standalone")

    class ToolBundle:
        def __init__(self, tools: list[FunctionTool]) -> None:
            self._tools = tools

        def __iter__(self):
            return iter(self._tools)

    normalized = normalize_tools([ToolBundle([bundled]), standalone])

    assert len(normalized) == 2
    assert normalized[0] is bundled
    assert normalized[1] is standalone


def test_normalize_tools_flattens_nested_bundles() -> None:
    """Bundles inside bundles are flattened recursively via the recursive call."""
    from agent_framework._tools import normalize_tools

    inner = _make_flatten_function_tool("deep")

    class ToolBundle:
        def __init__(self, tools: list[Any]) -> None:
            self._tools = tools

        def __iter__(self):
            return iter(self._tools)

    nested = ToolBundle([ToolBundle([inner])])

    normalized = normalize_tools([nested])

    assert len(normalized) == 1
    assert normalized[0] is inner


def test_normalize_tools_bundle_only_form() -> None:
    """Passing a bundle directly (no outer list) also flattens its contents.

    ``tools=bundle`` — the outer wrap-in-list happens in the non-Sequence
    branch, then the flattening logic kicks in on the inner pass.
    """
    from agent_framework._tools import normalize_tools

    a = _make_flatten_function_tool("a")
    b = _make_flatten_function_tool("b")

    class ToolBundle:
        def __init__(self, tools: list[FunctionTool]) -> None:
            self._tools = tools

        def __iter__(self):
            return iter(self._tools)

    normalized = normalize_tools(ToolBundle([a, b]))  # type: ignore[arg-type]

    assert len(normalized) == 2
    assert normalized[0] is a
    assert normalized[1] is b


def test_normalize_tools_does_not_flatten_known_tool_types() -> None:
    """FunctionTool / dict / callable are detected before the flatten branch."""
    from agent_framework._tools import normalize_tools

    func_tool = _make_flatten_function_tool("ft")
    dict_tool: dict[str, Any] = {"type": "code_interpreter", "container": {"type": "auto"}}

    def plain_callable(x: int) -> int:
        return x

    normalized = normalize_tools([func_tool, dict_tool, plain_callable])

    assert len(normalized) == 3
    assert normalized[0] is func_tool
    assert normalized[1] is dict_tool
    # plain_callable was wrapped in a FunctionTool via the @tool helper
    assert isinstance(normalized[2], FunctionTool)


def test_normalize_tools_flattens_mapping_like_toolbox_with_tools_attr() -> None:
    """Mapping-like toolbox objects with ``.tools`` should still flatten."""
    from collections.abc import Mapping as MappingABC

    from agent_framework._tools import normalize_tools

    bundled = _make_flatten_function_tool("bundled")
    standalone = _make_flatten_function_tool("standalone")

    class ToolBundleMapping(MappingABC[str, Any]):
        def __init__(self, tools: list[FunctionTool]) -> None:
            self.tools = tools
            self._data = {"name": "research_tools", "version": "v1", "tools": tools}

        def __getitem__(self, key: str) -> Any:
            return self._data[key]

        def __iter__(self):
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    normalized = normalize_tools([ToolBundleMapping([bundled]), standalone])

    assert len(normalized) == 2
    assert normalized[0] is bundled
    assert normalized[1] is standalone


# region SKIP_PARSING sentinel & skip_parsing


async def test_invoke_skip_parsing_returns_native_value() -> None:
    """invoke(skip_parsing=True) returns the wrapped function's raw value."""

    @tool
    def get_weather(city: str) -> dict[str, Any]:
        """Get the weather."""
        return {"city": city, "temperature_c": 21.5, "conditions": "partly cloudy"}

    raw = await get_weather.invoke(arguments={"city": "Seattle"}, skip_parsing=True)

    assert isinstance(raw, dict)
    assert raw == {"city": "Seattle", "temperature_c": 21.5, "conditions": "partly cloudy"}


async def test_invoke_skip_parsing_passes_through_custom_objects() -> None:
    """skip_parsing must not call str()/repr() on the result."""

    class Custom:  # noqa: B903
        def __init__(self, value: int) -> None:
            self.value = value

    @tool
    def make() -> Custom:
        """Make a custom object."""
        return Custom(42)

    raw = await make.invoke(skip_parsing=True)

    assert isinstance(raw, Custom)
    assert raw.value == 42


async def test_invoke_skip_parsing_awaits_async_functions() -> None:
    @tool
    async def slow(x: int) -> int:
        """Async tool."""
        return x * 2

    raw = await slow.invoke(arguments={"x": 21}, skip_parsing=True)
    assert raw == 42


async def test_invoke_sync_tool_does_not_block_event_loop() -> None:
    release_tool = threading.Event()
    tool_thread_ids: list[int] = []
    event_loop_thread_id = threading.get_ident()

    @tool
    def wait_for_release() -> str:
        tool_thread_ids.append(threading.get_ident())
        return "released" if release_tool.wait(timeout=0.2) else "timed out"

    async def release_soon() -> None:
        await asyncio.sleep(0.01)
        release_tool.set()

    tool_task = asyncio.create_task(wait_for_release.invoke(skip_parsing=True))
    release_task = asyncio.create_task(release_soon())

    assert await asyncio.wait_for(tool_task, timeout=1) == "released"
    await release_task
    assert tool_thread_ids
    assert tool_thread_ids[0] != event_loop_thread_id


async def test_invoke_sync_tool_can_stay_on_event_loop() -> None:
    event_loop_thread_id = threading.get_ident()
    tool_thread_ids: list[int] = []

    @tool
    def needs_event_loop() -> str:
        tool_thread_ids.append(threading.get_ident())
        asyncio.get_running_loop()
        return "ok"

    needs_event_loop._invoke_sync_on_event_loop = True

    assert await needs_event_loop.invoke(skip_parsing=True) == "ok"
    assert tool_thread_ids == [event_loop_thread_id]


@pytest.mark.parametrize(
    ("enable_instrumentation", "enable_sensitive_data"),
    [(False, False), (True, False), (True, True)],
    indirect=True,
)
async def test_invoke_result_parser_exception_propagates(
    span_exporter: InMemorySpanExporter,
    enable_instrumentation: bool,
    enable_sensitive_data: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_framework.exceptions import ToolException

    error = ValueError("Unsupported result")
    parser = Mock(side_effect=error)
    raw_result = {"value": "unparsed-value"}

    @tool(result_parser=parser, max_invocation_exceptions=1)
    def make_result() -> dict[str, str]:
        return raw_result

    histogram = Mock()
    make_result._invocation_duration_histogram = histogram
    with caplog.at_level(logging.DEBUG, logger="agent_framework"), pytest.raises(ValueError) as exc_info:
        await make_result.invoke()

    assert exc_info.value is error
    parser.assert_called_once_with(raw_result)
    assert make_result.invocation_count == 1
    assert make_result.invocation_exception_count == 1
    with pytest.raises(ToolException, match="maximum exception limit"):
        await make_result.invoke()
    parser.assert_called_once_with(raw_result)
    assert make_result.invocation_count == 1
    assert make_result.invocation_exception_count == 1
    parser_errors = [
        record.getMessage()
        for record in caplog.records
        if record.name == "agent_framework"
        and record.levelno == logging.ERROR
        and "result parser failed" in record.getMessage()
    ]
    expected_parser_error = "Function make_result: result parser failed."
    if enable_sensitive_data:
        expected_parser_error += " Error: Unsupported result"
    assert parser_errors == [expected_parser_error]
    assert "succeeded" not in caplog.text
    assert "unparsed-value" not in caplog.text
    spans = span_exporter.get_finished_spans()
    if enable_instrumentation:
        assert len(spans) == 2
        assert spans[0].status.status_code == trace.StatusCode.ERROR
        assert spans[0].attributes is not None
        assert spans[0].attributes[OtelAttr.ERROR_TYPE] == "ValueError"
        assert OtelAttr.TOOL_RESULT not in spans[0].attributes
        assert bool(spans[0].events) is enable_sensitive_data
        assert ("Unsupported result" in (spans[0].status.description or "")) is enable_sensitive_data
        assert spans[1].attributes is not None
        assert spans[1].attributes[OtelAttr.ERROR_TYPE] == "ToolException"
        assert histogram.record.call_count == 2
        assert histogram.record.call_args_list[0].kwargs["attributes"][OtelAttr.ERROR_TYPE] == "ValueError"
    else:
        assert not spans
        histogram.record.assert_not_called()


@pytest.mark.parametrize("enable_instrumentation", [False, True], indirect=True)
@pytest.mark.parametrize("return_content", [False, True])
async def test_invoke_result_parser_success(span_exporter: InMemorySpanExporter, return_content: bool) -> None:
    parsed = [Content.from_text("parsed-value")] if return_content else "parsed-value"
    parser = Mock(return_value=parsed)

    @tool(result_parser=parser)
    def make_result() -> dict[str, str]:
        return {"value": "unparsed-value"}

    result = await make_result.invoke()

    assert len(result) == 1
    assert result[0].text == "parsed-value"
    parser.assert_called_once_with({"value": "unparsed-value"})
    if return_content:
        assert result is parsed
    for span in span_exporter.get_finished_spans():
        assert span.attributes is not None
        assert span.attributes[OtelAttr.TOOL_RESULT] == "parsed-value"


@pytest.mark.parametrize("enable_instrumentation", [False, True], indirect=True)
@pytest.mark.usefixtures("span_exporter")
async def test_invoke_default_result_parser_failure_keeps_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    @tool
    def make_result() -> dict[str, int]:
        return {"value": 1}

    monkeypatch.setattr(FunctionTool, "parse_result", Mock(side_effect=ValueError("Cannot convert result")))

    result = await make_result.invoke()

    assert len(result) == 1
    assert result[0].text == "{'value': 1}"


@pytest.mark.parametrize("enable_instrumentation", [False, True], indirect=True)
@pytest.mark.usefixtures("span_exporter")
async def test_invoke_skip_parsing_bypasses_configured_result_parser() -> None:
    """The tool's own result_parser is bypassed when skip_parsing=True is requested."""
    parser_calls: list[Any] = []

    def parser(value: Any) -> str:
        parser_calls.append(value)
        return "PARSED"

    @tool(result_parser=parser)
    def make_dict() -> dict[str, int]:
        """Returns a dict."""
        return {"a": 1}

    raw = await make_dict.invoke(skip_parsing=True)
    assert raw == {"a": 1}
    assert parser_calls == []

    # Sanity: omitting skip_parsing still applies the configured parser.
    parsed = await make_dict.invoke()
    assert parsed[0].type == "text"
    assert parsed[0].text == "PARSED"


@pytest.mark.parametrize("enable_instrumentation", [False, True], indirect=True)
@pytest.mark.usefixtures("span_exporter")
async def test_constructor_skip_parsing_sentinel_returns_raw_by_default() -> None:
    """Constructing a tool with result_parser=SKIP_PARSING makes invoke return the raw value."""

    @tool(result_parser=SKIP_PARSING)
    def make_dict() -> dict[str, int]:
        """Returns a dict."""
        return {"a": 1}

    raw = await make_dict.invoke()
    assert raw == {"a": 1}


async def test_invoke_skip_parsing_validates_arguments() -> None:
    """Argument validation is shared with the default path."""

    @tool
    def adder(x: int, y: int) -> int:
        """Add."""
        return x + y

    with pytest.raises(TypeError):
        await adder.invoke(arguments={"x": "not-an-int", "y": 1}, skip_parsing=True)


async def test_invoke_skip_parsing_rejects_unexpected_runtime_kwargs() -> None:
    @tool
    async def echo(message: str) -> str:
        """Echo."""
        return message

    with pytest.raises(TypeError, match="Unexpected keyword argument"):
        await echo.invoke(arguments={"message": "hi"}, skip_parsing=True, api_token="secret")


async def test_invoke_skip_parsing_raises_for_declaration_only_tool() -> None:
    declared = FunctionTool(name="dummy", description="declaration only")

    from agent_framework.exceptions import ToolException

    with pytest.raises(ToolException):
        await declared.invoke(arguments={}, skip_parsing=True)


async def test_invoke_skip_parsing_records_telemetry(span_exporter: InMemorySpanExporter) -> None:
    """skip_parsing participates in OTEL spans and records str(raw) as TOOL_RESULT."""

    @tool(name="raw_tool", description="raw tool")
    def returns_dict(x: int) -> dict[str, int]:
        """Returns a dict."""
        return {"value": x}

    span_exporter.clear()
    raw = await returns_dict.invoke(arguments={"x": 5}, tool_call_id="raw_call", skip_parsing=True)

    assert raw == {"value": 5}
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.attributes[OtelAttr.TOOL_NAME] == "raw_tool"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_CALL_ID] == "raw_call"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]
    assert span.attributes[OtelAttr.TOOL_RESULT] == "{'value': 5}"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


async def test_invoke_default_path_records_parsed_telemetry(
    span_exporter: InMemorySpanExporter,
) -> None:
    """Regression: omitting skip_parsing still records the parsed result in telemetry."""

    def parser(value: Any) -> str:
        return f"parsed:{value}"

    @tool(name="parsed_tool", description="parsed", result_parser=parser)
    def returns_int() -> int:
        """Returns an int."""
        return 7

    span_exporter.clear()
    parsed = await returns_int.invoke(tool_call_id="parsed_call")

    assert parsed[0].text == "parsed:7"
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes[OtelAttr.TOOL_RESULT] == "parsed:7"  # type: ignore[index]  # pyrefly: ignore[unsupported-operation]  # ty: ignore[not-subscriptable]


def test_skip_parsing_is_singleton() -> None:
    """SKIP_PARSING is a singleton; instantiation returns the same object."""
    from agent_framework._tools import _SkipParsingSentinel

    assert _SkipParsingSentinel() is SKIP_PARSING
    assert repr(SKIP_PARSING) == "SKIP_PARSING"


def test_to_json_schema_spec_canonicalizes_reordered_top_level_keywords() -> None:
    """Verify that to_json_schema_spec canonicalizes top-level and nested keyword order for prompt caching."""
    # Two tools with differently ordered top-level keywords and properties
    schema_1 = {
        "title": "SearchTool",
        "type": "object",
        "description": "Searches items",
        "properties": {
            "z_query": {"description": "Query string", "type": "string"},
            "a_limit": {"default": 10, "type": "integer"},
        },
        "required": ["z_query"],
    }
    schema_2 = {
        "description": "Searches items",
        "properties": {
            "a_limit": {"type": "integer", "default": 10},
            "z_query": {"type": "string", "description": "Query string"},
        },
        "type": "object",
        "required": ["z_query"],
        "title": "SearchTool",
    }

    tool_1 = FunctionTool(name="search", description="Search tool", input_model=schema_1)
    tool_2 = FunctionTool(name="search", description="Search tool", input_model=schema_2)

    spec_1 = tool_1.to_json_schema_spec()
    spec_2 = tool_2.to_json_schema_spec()

    # Top-level parameters dictionary keys must be sorted deterministically
    assert list(spec_1["function"]["parameters"].keys()) == ["description", "properties", "required", "title", "type"]
    assert list(spec_2["function"]["parameters"].keys()) == ["description", "properties", "required", "title", "type"]

    # Properties dictionary keys must be sorted deterministically
    assert list(spec_1["function"]["parameters"]["properties"].keys()) == ["a_limit", "z_query"]
    assert list(spec_2["function"]["parameters"]["properties"].keys()) == ["a_limit", "z_query"]

    # Wire-level serialization must be identical
    wire_1 = json.dumps(spec_1)
    wire_2 = json.dumps(spec_2)
    assert wire_1 == wire_2


def test_to_json_schema_spec_canonicalizes_root_schema_without_properties() -> None:
    """Regression: root schemas without 'properties' are canonicalized deterministically."""
    schema_1 = {
        "description": "A scalar or empty tool schema",
        "type": "string",
        "title": "ScalarInput",
    }
    schema_2 = {
        "title": "ScalarInput",
        "description": "A scalar or empty tool schema",
        "type": "string",
    }

    tool_1 = FunctionTool(name="scalar_tool", description="Scalar tool", input_model=schema_1)
    tool_2 = FunctionTool(name="scalar_tool", description="Scalar tool", input_model=schema_2)

    spec_1 = tool_1.to_json_schema_spec()
    spec_2 = tool_2.to_json_schema_spec()

    assert list(spec_1["function"]["parameters"].keys()) == ["description", "title", "type"]
    assert list(spec_2["function"]["parameters"].keys()) == ["description", "title", "type"]
    assert json.dumps(spec_1) == json.dumps(spec_2)


def test_to_json_schema_spec_canonicalizes_nested_and_defs_deterministically() -> None:
    """Verify that nested objects, $defs, and arrays are recursively sorted deterministically."""
    schema = {
        "type": "object",
        "$defs": {
            "ZItem": {"type": "string"},
            "AItem": {"type": "integer"},
        },
        "properties": {
            "metadata": {
                "type": "object",
                "properties": {
                    "tag_z": {"type": "string"},
                    "tag_a": {"type": "string"},
                },
            },
        },
    }
    tool = FunctionTool(name="complex_tool", description="Complex tool", input_model=schema)
    spec = tool.to_json_schema_spec()
    params = spec["function"]["parameters"]

    assert list(params.keys()) == ["$defs", "properties", "type"]
    assert list(params["$defs"].keys()) == ["AItem", "ZItem"]
    assert list(params["properties"]["metadata"]["properties"].keys()) == ["tag_a", "tag_z"]


def test_parameters_canonicalizes_schema_deterministically() -> None:
    """Verify that FunctionTool.parameters() directly canonicalizes schemas deterministically.

    This ensures providers that serialize tool.parameters() directly (such as Anthropic,
    Bedrock, Gemini, and Mistral) obtain deterministic wire-level outputs without cache churn.
    """
    schema_1 = {
        "title": "Config",
        "description": "Provider tool",
        "type": "object",
        "properties": {
            "z_param": {"type": "string"},
            "a_param": {"type": "integer"},
        },
    }
    schema_2 = {
        "properties": {
            "a_param": {"type": "integer"},
            "z_param": {"type": "string"},
        },
        "type": "object",
        "description": "Provider tool",
        "title": "Config",
    }

    tool_1 = FunctionTool(name="config_tool", description="tool", input_model=schema_1)
    tool_2 = FunctionTool(name="config_tool", description="tool", input_model=schema_2)

    params_1 = tool_1.parameters()
    params_2 = tool_2.parameters()

    # Direct parameters() must be sorted deterministically
    assert list(params_1.keys()) == ["description", "properties", "title", "type"]
    assert list(params_2.keys()) == ["description", "properties", "title", "type"]
    assert list(params_1["properties"].keys()) == ["a_param", "z_param"]
    assert list(params_2["properties"].keys()) == ["a_param", "z_param"]

    # Provider wire simulation: Anthropic tool definition shape
    anthropic_wire_1 = json.dumps({
        "type": "custom",
        "name": tool_1.name,
        "description": tool_1.description,
        "input_schema": tool_1.parameters(),
    })
    anthropic_wire_2 = json.dumps({
        "type": "custom",
        "name": tool_2.name,
        "description": tool_2.description,
        "input_schema": tool_2.parameters(),
    })
    assert anthropic_wire_1 == anthropic_wire_2


# endregion


@pytest.mark.parametrize("arguments", ["null", "NaN"])
async def test_malformed_null_and_nan_payloads_are_answered_without_middleware(arguments: str) -> None:
    """A wrapper whose raw entry is None or NaN is still a wrapper.

    ``parse_arguments()`` wraps ``"null"`` as ``{"raw": None}`` and ``"NaN"``
    as ``{"raw": <NaN>}``; neither the absence of a value nor the NaN
    inequality may un-mark the wrapper.
    """
    calls: list[dict[str, Any]] = []

    async def list_accounts(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ok"

    account_tool = FunctionTool(
        name="list_accounts",
        description="List the accounts",
        func=list_accounts,
        input_model={"type": "object", "properties": {}},
    )

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments=arguments),
        ],
        tools=[account_tool],
        config={},
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert "not a JSON object" in str(result.exception)


@pytest.mark.parametrize("arguments", ["null", "NaN"])
async def test_injecting_middleware_does_not_unmark_null_or_nan_wrappers(arguments: str) -> None:
    """An injecting middleware keeps the raw entry, so the call stays malformed.

    The injected key changes the mapping but the wrapper survives with its
    original None/NaN value, and the wrapper-presence check is value-safe for
    both.
    """
    calls: list[dict[str, Any]] = []

    async def list_accounts(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ok"

    account_tool = FunctionTool(
        name="list_accounts",
        description="List the accounts",
        func=list_accounts,
        input_model={"type": "object", "properties": {}},
    )

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments=arguments),
        ],
        tools=[account_tool],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(_InjectUser()),
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert "not a JSON object" in str(result.exception)


class _ReplaceWithValidArguments(FunctionMiddleware):
    """Middleware that replaces the arguments with a valid mapping.

    The replacement drops any raw wrapper and supplies declared arguments,
    which is a full repair.
    """

    async def process(
        self,
        context: FunctionInvocationContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        context.arguments = {"limit": 5}
        await call_next()


async def test_middleware_that_replaces_null_wrapper_with_valid_arguments_repairs_the_call() -> None:
    """A full-argument replacement is a repair, not an unrepaired wrapper.

    The replacement no longer contains the ``raw`` entry, so the
    ``None``-valued wrapper of ``"null"`` must not be misread from the
    absent key, and the repaired call executes.
    """
    calls: list[dict[str, Any]] = []

    @tool(name="list_accounts")
    def list_accounts(limit: int = 0) -> str:
        calls.append({"limit": limit})
        return "ok"

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="list_accounts", arguments="null"),
        ],
        tools=[list_accounts],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(_ReplaceWithValidArguments()),
    )

    assert not should_terminate
    assert calls == [{"limit": 5}]
    assert result_groups[0][0].result == "ok"


@pytest.mark.parametrize("arguments", ["not {json", "[1, 2]", "null", "NaN", "false", "0", '""', "   "])
async def test_builtin_label_tracking_middleware_preserves_malformed_wrapper_provenance(arguments: str) -> None:
    """The built-in label-tracking middleware must not erase the wrapper.

    Its argument normalization validates against the declared model and drops
    the undeclared ``raw`` entry for a typed tool; the provenance marker keeps
    the malformed payload rejected instead of executing with defaults.
    """
    from agent_framework.security import LabelTrackingFunctionMiddleware

    calls: list[dict[str, Any]] = []

    @tool(name="typed_label_target")
    def typed_label_target(user: str = "", limit: int = 0) -> str:
        calls.append({"user": user, "limit": limit})
        return "ok"

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(call_id="call-1", name="typed_label_target", arguments=arguments),
        ],
        tools=[typed_label_target],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(LabelTrackingFunctionMiddleware()),
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert result.type == "function_result"
    assert "Invalid arguments for 'typed_label_target'" in str(result.exception)


async def test_hidden_reference_expansion_inside_a_wrapper_never_executes_a_permissive_tool() -> None:
    """Expanding a hidden reference inside the wrapper is not a repair.

    The label-tracking middleware rebuilds the wrapped value when it expands a
    variable reference inside the synthetic ``raw`` entry. The wrapper is still
    the wrapped malformed payload - only its value changed - so provenance has
    to survive the expansion: a permissive tool must not run with the synthetic
    argument just because the value is no longer the one that was parsed.
    """
    from agent_framework.security import ContentLabel, IntegrityLabel, LabelTrackingFunctionMiddleware

    calls: list[dict[str, Any]] = []

    async def list_accounts(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "ok"

    account_tool = FunctionTool(
        name="list_accounts",
        description="List the accounts",
        func=list_accounts,
        input_model={"type": "object", "properties": {}},
    )

    tracker = LabelTrackingFunctionMiddleware(auto_hide_untrusted=False)
    variable_id = tracker.get_variable_store().store(
        "expanded external content",
        ContentLabel(integrity=IntegrityLabel.UNTRUSTED),
    )

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(
                call_id="call-1",
                name="list_accounts",
                arguments=f'["[{variable_id}]", "tail"]',
            ),
        ],
        tools=[account_tool],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(tracker),
    )

    assert not should_terminate
    assert calls == []
    result = result_groups[0][0]
    assert "Invalid arguments for 'list_accounts'" in str(result.exception)


@tool(name="raw_reader", description="Read a raw value")
def raw_reader_tool(raw: datetime) -> str:
    return f"raw:{raw.isoformat()}"


@pytest.mark.parametrize(
    "arguments", ['"2024-01-01T00:00:00+00:00"', '{"raw":"2024-01-01T00:00:00+00:00"}'], ids=["scalar", "object"]
)
@pytest.mark.parametrize("rewrite_raw", [False, True], ids=["unchanged", "rewritten"])
async def test_declared_raw_tool_keeps_normal_preparation_types(arguments: str, rewrite_raw: bool) -> None:
    """A declared ``raw: datetime`` reaches middleware as a datetime, not a string.

    Preparation runs normally for tools that declare ``raw``, so middleware
    sees the declared types instead of the raw JSON string.
    """
    seen_types: list[str] = []

    class TrackTypes(FunctionMiddleware):
        async def process(
            self,
            context: FunctionInvocationContext,
            call_next: Callable[[], Awaitable[None]],
        ) -> None:
            raw_value = cast("dict[str, Any]", context.arguments).get("raw")
            seen_types.append(type(raw_value).__name__)
            if rewrite_raw:
                context.arguments = {"raw": "2025-02-03T00:00:00+00:00"}
            await call_next()

    result_groups, should_terminate = await _try_execute_function_call_groups(
        custom_args={},
        function_calls=[
            Content.from_function_call(
                call_id="call-1",
                name="raw_reader",
                arguments=arguments,
            ),
        ],
        tools=[raw_reader_tool],
        config={},
        middleware_pipeline=FunctionMiddlewarePipeline(TrackTypes()),
    )

    assert not should_terminate
    assert seen_types == ["datetime"]
    expected_timestamp = "2025-02-03T00:00:00+00:00" if rewrite_raw else "2024-01-01T00:00:00+00:00"
    assert result_groups[0][0].exception is None
    assert result_groups[0][0].result == f"raw:{expected_timestamp}"
