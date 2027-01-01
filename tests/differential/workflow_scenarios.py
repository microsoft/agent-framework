# Copyright (c) Microsoft. All rights reserved.

import asyncio
import json
import os
from pathlib import Path

from agent_framework.declarative import WorkflowFactory

FIXTURES = Path(__file__).with_name("workflow_fixtures")
ROUTING_YAML = (FIXTURES / "routing.yaml").read_text(encoding="utf-8")
LOOP_YAML = (FIXTURES / "loop.yaml").read_text(encoding="utf-8")
ACTIVITY_YAML = (FIXTURES / "send_activity.yaml").read_text(encoding="utf-8")


def activity_yaml(text: str) -> str:
    """Keep authored whitespace inside a quoted YAML scalar."""
    return ACTIVITY_YAML.replace("__AUTHORED_TEXT__", json.dumps(text), 1)


def loop_yaml(items: list[int], *, dotnet: bool) -> str:
    """Supply the SDK-specific Foreach field names without changing the loop body."""
    if dotnet:
        bindings = [f"items: ={items}", "value: Local.LoopValue", "index: Local.LoopIndex"]
    else:
        bindings = [f"source: ={items}", "itemName: LoopValue", "indexName: LoopIndex"]
    return LOOP_YAML.replace("# FOREACH_BINDINGS", "\n      ".join(bindings), 1)


async def python_activities(yaml_text: str, workflow_input: str) -> list[object]:
    """Run the public YAML workflow and return its ordered activity outputs."""
    workflow = WorkflowFactory(env_file=os.devnull).create_workflow_from_yaml(yaml_text)
    async with asyncio.timeout(10):
        return (await workflow.run(workflow_input)).get_outputs()
