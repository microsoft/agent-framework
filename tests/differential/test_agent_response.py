# Copyright (c) Microsoft. All rights reserved.

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from hypothesis import given, settings

from scenarios import Scenario, python_response, scenarios

SEEDS = [json.loads(line) for line in Path(__file__).with_name("seeds.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("scenario", SEEDS)
def test_seeded_agent_response(dotnet_exchange: Callable[[str, object], object], scenario: Scenario) -> None:
    assert python_response(scenario) == dotnet_exchange("agent_response", scenario)


@settings(max_examples=200, deadline=None)
@given(scenario=scenarios)
def test_generated_agent_response(dotnet_exchange: Callable[[str, object], object], scenario: Scenario) -> None:
    assert python_response(scenario) == dotnet_exchange("agent_response", scenario)
