# Get Started with Agent Framework for .NET

This folder contains a progressive set of .NET 11 file-based app samples that introduce the core
concepts of **Agent Framework** one step at a time—without per-sample `.csproj` files.

## Prerequisites

- [.NET 11 SDK](https://dotnet.microsoft.com/download/dotnet/11.0)
- For samples 1–4, a Microsoft Foundry project endpoint and Azure CLI sign-in (`az login`):

```bash
export FOUNDRY_PROJECT_ENDPOINT="https://your-account.services.ai.azure.com/api/projects/your-project"
export FOUNDRY_MODEL="gpt-5.4-mini" # optional, defaults to gpt-5.4-mini
```

Sample 5 (`05_first_workflow.cs`) runs entirely locally and requires no Azure credentials.

## Samples

| # | File | What you'll learn |
|---|------|-------------------|
| 1 | [01_hello_agent.cs](01_hello_agent.cs) | Create and run your first agent (non-streaming and streaming). |
| 2 | [02_add_tools.cs](02_add_tools.cs) | Add function tools with `AIFunctionFactory.Create`. |
| 3 | [03_multi_turn.cs](03_multi_turn.cs) | Maintain multi-turn conversations with `AgentSession`. |
| 4 | [04_memory.cs](04_memory.cs) | Store and inject session memory with a custom `AIContextProvider`. |
| 5 | [05_first_workflow.cs](05_first_workflow.cs) | Build a workflow with executors and edges. |

For Azure Functions hosting, see [06_host_your_agent](06_host_your_agent/README.md).

## Running a Sample

From this directory:

```bash
dotnet 01_hello_agent.cs
```

Or from anywhere in the repository:

```bash
dotnet run dotnet/samples/01-get-started/01_hello_agent.cs
```

These samples reference the local repository source projects via `#:project` directives and use
shared settings from [samples/Directory.Build.props](../Directory.Build.props). To convert any
sample into a traditional `.csproj` project, run `dotnet project convert <sample>.cs`.
