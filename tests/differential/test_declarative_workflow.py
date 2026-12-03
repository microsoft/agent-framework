# Copyright (c) Microsoft. All rights reserved.

import asyncio
import json
from collections.abc import Callable
from itertools import takewhile
from typing import Literal, TypedDict

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from workflow_scenarios import FIXTURES, ROUTING_YAML, loop_yaml, python_activities


class RoutingSeed(TypedDict):
    kind: Literal["routing"]
    input: str
    expected: list[str]


class LoopSeed(TypedDict):
    kind: Literal["loop"]
    items: list[int]
    expected: list[str]


SEEDS = [json.loads(line) for line in (FIXTURES / "seeds.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("seed", SEEDS)
def test_seeded_declarative_workflow(
    dotnet_exchange: Callable[[str, object], object], seed: RoutingSeed | LoopSeed
) -> None:
    if seed["kind"] == "routing":
        python_yaml = dotnet_yaml = ROUTING_YAML
        workflow_input = seed["input"]
    else:
        python_yaml = loop_yaml(seed["items"], dotnet=False)
        dotnet_yaml = loop_yaml(seed["items"], dotnet=True)
        workflow_input = "start"

    python = asyncio.run(python_activities(python_yaml, workflow_input))
    dotnet = dotnet_exchange("declarative_workflow", {"yaml": dotnet_yaml, "input": workflow_input})
    assert python == dotnet == seed["expected"]


@settings(max_examples=100, deadline=None)
@given(items=st.lists(st.integers(min_value=-25, max_value=25), max_size=8))
def test_generated_declarative_loop(dotnet_exchange: Callable[[str, object], object], items: list[int]) -> None:
    python = asyncio.run(python_activities(loop_yaml(items, dotnet=False), "start"))
    dotnet = dotnet_exchange("declarative_workflow", {"yaml": loop_yaml(items, dotnet=True), "input": "start"})

    expected = [
        f"Item {index}: {item}" for index, item in takewhile(lambda pair: pair[1] != 0, enumerate(items)) if item > 0
    ]
    assert python == dotnet == [*expected, "Done"]
