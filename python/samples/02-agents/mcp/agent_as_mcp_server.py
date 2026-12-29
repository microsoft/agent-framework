# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "agent-framework-hosting-mcp",
#     "agent-framework-openai",
#     "anyio",
#     "mcp>=2.2.0,<3",
#     "python-dotenv",
# ]
# ///
# Run with: uv run agent_as_mcp_server.py

# Copyright (c) Microsoft. All rights reserved.

from typing import Annotated, Any

import anyio
from agent_framework import Agent, tool
from agent_framework.openai import OpenAIChatClient
from agent_framework_hosting_mcp import AgentMCPTool
from dotenv import load_dotenv
from mcp import types
from mcp.server import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

# Load environment variables from .env file
load_dotenv()

"""
This sample demonstrates how to expose an Agent as an MCP server over stdio.

`AgentMCPTool` from the `agent-framework-hosting-mcp` package generates the MCP tool
definition, runs the agent, and converts the response to native MCP content. The
application owns the MCP `Server` and its transport. This replaces the deprecated
`Agent.as_mcp_server()` method.

To run this sample, set up your MCP host (like Claude Desktop or VSCode GitHub Copilot Agents)
with the following configuration:
```json
{
    "servers": {
        "agent-framework": {
            "command": "uv",
            "args": [
                "--directory=<path to project>/agent-framework/python/samples/02-agents/mcp",
                "run",
                "agent_as_mcp_server.py"
            ],
            "env": {
                "OPENAI_API_KEY": "<OpenAI API key>",
                "OPENAI_MODEL": "<OpenAI Responses model ID>",
            }
        }
    }
}
```
"""


# NOTE: approval_mode="never_require" is for sample brevity. Use "always_require" in production; see samples/02-agents/tools/function_tool_with_approval.py and samples/02-agents/tools/function_tool_with_approval_and_sessions.py.
@tool(approval_mode="never_require")
def get_specials() -> Annotated[str, "Returns the specials from the menu."]:
    return """
        Special Soup: Clam Chowder
        Special Salad: Cobb Salad
        Special Drink: Chai Tea
        """


@tool(approval_mode="never_require")
def get_item_price(
    menu_item: Annotated[str, "The name of the menu item."],
) -> Annotated[str, "Returns the price of the menu item."]:
    return "$9.99"


async def run() -> None:
    # Define an agent
    # Agent's name and description provide better context for AI model
    agent = Agent(
        client=OpenAIChatClient(),
        name="RestaurantAgent",
        description="Answer questions about the menu.",
        tools=[get_specials, get_item_price],
    )

    # Expose the agent as a single MCP tool on an app-owned MCP server
    agent_tool = AgentMCPTool(agent, argument_description="The question about the menu.")

    async def list_tools(
        _ctx: ServerRequestContext[Any], _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return await agent_tool.list_tools()

    async def call_tool(_ctx: ServerRequestContext[Any], params: types.CallToolRequestParams) -> types.CallToolResult:
        return await agent_tool.call_tool(params.name, params.arguments)

    server = Server("RestaurantAgent", on_list_tools=list_tools, on_call_tool=call_tool)

    # Run server over stdio
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(run)
