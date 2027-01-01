# Copyright (c) Microsoft. All rights reserved.

"""
MCP Tool via YAML Declaration

This sample demonstrates how to create agents with MCP (Model Context Protocol)
tools using YAML declarations and the declarative AgentFactory.

Key Features Demonstrated:
1. Loading agent definitions from YAML using AgentFactory
2. Configuring MCP tools with different authentication methods:
   - API key authentication (OpenAI.Responses provider)
   - Microsoft Foundry connection references (Foundry provider)

Authentication Options:
- OpenAI.Responses: Supports inline API key auth via headers
- Foundry: Uses project-backed chat with Foundry connections for secure credential storage
  (no secrets passed in API calls - connection name references pre-configured auth)

Prerequisites:
- `pip install agent-framework-openai agent-framework-declarative`
- `AgentFactory` is experimental and emits an `ExperimentalWarning` on first use.
- For OpenAI example: Set OPENAI_API_KEY and GITHUB_PAT environment variables.
  PowerFx `=Env.*` expansion requires Python <3.14 and the .NET runtime; on Python 3.14+
  (or when PowerFx is unavailable), this sample falls back to reading GITHUB_PAT directly
  from the environment so the literal `=Env.GITHUB_PAT` is never sent as a bearer token.
- For the Azure AI example, install `agent-framework-foundry`, run `az login`, and set
  FOUNDRY_PROJECT_ENDPOINT to the project that contains the GitHub MCP connection.
"""

import asyncio
import os
import sys

from agent_framework.declarative import AgentFactory
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Example 1: OpenAI.Responses with API key authentication
# Uses inline API key - suitable for OpenAI provider which supports headers
YAML_OPENAI_WITH_API_KEY = """
kind: Prompt
name: GitHubAgent
displayName: GitHub Assistant
description: An agent that can interact with GitHub using the MCP protocol
instructions: |
  You are a helpful assistant that can interact with GitHub.
  You can search for repositories, read file contents, and check issues.
  Always be clear about what operations you're performing.

model:
  id: gpt-4o
  provider: OpenAI.Responses  # Uses OpenAI's Responses API (requires OPENAI_API_KEY env var)

tools:
  - kind: mcp
    name: github-mcp
    description: GitHub MCP tool for repository operations
    url: https://api.githubcopilot.com/mcp/
    connection:
      kind: key
      apiKey: =Env.GITHUB_PAT  # PowerFx syntax to read from environment variable
    approvalMode: never
    allowedTools:
      - get_file_contents
      - get_me
      - search_repositories
      - search_code
      - list_issues
"""

# Example 2: Azure AI with Foundry connection reference
# No secrets in YAML - references a pre-configured Foundry connection by name
# The connection stores credentials securely in Microsoft Foundry
YAML_AZURE_AI_WITH_FOUNDRY_CONNECTION = """
kind: Prompt
name: GitHubAgent
displayName: GitHub Assistant
description: An agent that can interact with GitHub using the MCP protocol
instructions: |
  You are a helpful assistant that can interact with GitHub.
  You can search for repositories, read file contents, and check issues.
  Always be clear about what operations you're performing.

model:
  id: gpt-4o
  provider: Foundry

tools:
  - kind: mcp
    name: github-mcp
    description: GitHub MCP tool for repository operations
    url: https://api.githubcopilot.com/mcp/
    connection:
      kind: remote
      authenticationMode: oauth
      name: github-mcp-oauth-connection  # References a Foundry connection
    approvalMode: never
    allowedTools:
      - get_file_contents
      - get_me
      - search_repositories
      - search_code
      - list_issues
"""


async def wait_for_enter(prompt: str) -> None:
    """Wait for Enter without leaving a blocked read behind when cancelled (Ctrl-C).

    ``asyncio.to_thread(input)`` cannot be interrupted: its thread keeps the process alive until Enter is pressed.

    Raises:
        EOFError: If standard input is closed or is not interactive.
    """
    if not sys.stdin.isatty():
        raise EOFError
    print(prompt, end="", flush=True)
    if sys.platform == "win32":
        import msvcrt

        # The Windows event loop cannot watch the console, so poll for key presses.
        while True:
            while msvcrt.kbhit():
                if msvcrt.getwch() in "\r\n":
                    print()
                    return
            await asyncio.sleep(0.1)
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    loop.add_reader(sys.stdin, ready.set)
    try:
        await ready.wait()
    finally:
        loop.remove_reader(sys.stdin)
    if not sys.stdin.readline():
        raise EOFError


async def run_openai_example():
    """Run the OpenAI.Responses example with API key auth."""
    print("=" * 60)
    print("Example 1: OpenAI.Responses with API Key Authentication")
    print("=" * 60)

    github_pat = os.environ.get("GITHUB_PAT")
    if not github_pat:
        raise RuntimeError("Set the GITHUB_PAT environment variable before running the OpenAI MCP example.")

    factory = AgentFactory(
        safe_mode=False,  # Allow PowerFx env var resolution (=Env.VAR_NAME)
    )

    print("\nCreating agent from YAML definition...")
    agent = factory.create_agent_from_yaml(YAML_OPENAI_WITH_API_KEY)

    # PowerFx is installed only on Python <3.14 (and requires the .NET runtime).
    # If `=Env.GITHUB_PAT` was not expanded, substitute GITHUB_PAT from the environment.
    tools = agent.default_options.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict) and tool.get("type") == "mcp":
                headers = tool.get("headers")
                if isinstance(headers, dict) and headers.get("Authorization") == "Bearer =Env.GITHUB_PAT":
                    headers["Authorization"] = f"Bearer {github_pat}"

    async with agent:
        query = "What is my GitHub username?"
        print(f"\nUser: {query}")
        response = await agent.run(query)
        print(f"\nAgent: {response.text}")


async def run_azure_ai_example():
    """Run the Azure AI example with Foundry connection.

    Prerequisites:
    1. Create a Foundry connection named 'github-mcp-oauth-connection' in your
       Azure AI project with OAuth credentials for GitHub
    2. Set the FOUNDRY_PROJECT_ENDPOINT environment variable to your Foundry project endpoint
    """
    print("=" * 60)
    print("Example 2: Azure AI with Foundry Connection Reference")
    print("=" * 60)

    from azure.identity import AzureCliCredential

    factory = AgentFactory(client_kwargs={"credential": AzureCliCredential()})

    print("\nCreating agent from YAML definition...")
    # Use async method for provider-based agent creation
    agent = await factory.create_agent_from_yaml_async(YAML_AZURE_AI_WITH_FOUNDRY_CONNECTION)

    async with agent:
        session = agent.create_session()
        query = "What is my GitHub username?"
        print(f"\nUser: {query}")
        response = await agent.run(query, session=session)

        # First-use OAuth connections can return an oauth_consent_request item.
        # Print the consent URL, wait for browser authorization, and re-run on the same session.
        while consent_requests := [
            request for request in response.user_input_requests if request.type == "oauth_consent_request"
        ]:
            print("\nOAuth consent is required before the agent can access GitHub.")
            for request in consent_requests:
                if request.consent_link:
                    print(f"Open this URL in your browser to authorize access:\n{request.consent_link}")
            try:
                await wait_for_enter("\nComplete consent in your browser, then press Enter to continue...")
            except EOFError:
                print("\nNo interactive input available; re-run this sample after completing OAuth consent.")
                return
            response = await agent.run(query, session=session)

        print(f"\nAgent: {response.text}")


async def main():
    """Run the MCP tool examples."""
    # Run the OpenAI example
    await run_openai_example()

    # Run the Azure AI example (uncomment to run)
    # Requires: Foundry connection set up and FOUNDRY_PROJECT_ENDPOINT env var
    # await run_azure_ai_example()


if __name__ == "__main__":
    asyncio.run(main())
