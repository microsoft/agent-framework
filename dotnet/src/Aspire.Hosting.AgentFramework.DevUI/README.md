# Aspire.Hosting.AgentFramework.DevUI library

Provides extension methods and resource definitions for an Aspire AppHost to configure a DevUI resource for testing and debugging AI agents built with [Microsoft Agent Framework](https://github.com/microsoft/agent-framework).

> [!WARNING]
> DevUI and its aggregator are for trusted development environments, not production authentication gateways. Protect backend agent endpoints independently; protecting the Aspire dashboard or UI does not automatically protect those routes. Follow the [shared hosting guide](../../samples/04-hosting/README.md#development-tools) for backend authorization, caller isolation, and client/proxy credential requirements.

The aggregator binds only to loopback and includes limited browser-request protections: every request must use
`localhost` or a loopback IP address in its `Host` header, and state-changing requests with a mismatched or invalid
`Origin` or `Sec-Fetch-Site: cross-site` are rejected. Non-browser clients that send neither header continue to work.
Every aggregator response includes `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY` so
other sites cannot embed DevUI in a frame (clickjacking).
These checks reduce local DNS-rebinding and cross-site request risks, but they do not provide authentication,
authorization, multi-user isolation, or protection for the backend services. Use the aggregator only for local,
trusted development. After validating the incoming browser request, the aggregator does not forward browser
provenance headers such as `Origin` or `Sec-Fetch-*` on its server-to-server backend hop; application credentials
such as `Authorization` are forwarded.

## Getting started

### Prerequisites

Agent services must expose the OpenAI Responses and Conversations API endpoints. This is compatible with services using [Microsoft Agent Framework](https://github.com/microsoft/agent-framework) with `MapOpenAIResponses()` and `MapOpenAIConversations()` mapped.

### Install the package

In your AppHost project, install the Aspire Agent Framework DevUI Hosting library with [NuGet](https://www.nuget.org):

```dotnetcli
dotnet add package Aspire.Hosting.AgentFramework.DevUI
```

## Usage example

Then, in the _AppHost.cs_ file of `AppHost`, add a DevUI resource and connect it to your agent services using the following methods:

```csharp
var writerAgent = builder.AddProject<Projects.WriterAgent>("writer-agent")
    .WithHttpHealthCheck("/health");

var editorAgent = builder.AddProject<Projects.EditorAgent>("editor-agent")
    .WithHttpHealthCheck("/health");

var devui = builder.AddDevUI("devui")
    .WithAgentService(writerAgent, agents: [new("writer", "Writes short stories")])
    .WithAgentService(editorAgent, agents: [new("editor", "Edits and formats stories")])
    .WaitFor(writerAgent)
    .WaitFor(editorAgent);
```

Each `AgentEntityInfo` `Id` (e.g. `"writer"`, `"editor"`) must match the name passed to `AddAIAgent` in the corresponding agent service. The Aspire resource name (e.g. `"writer-agent"`) is independent and is used as the entity ID prefix the aggregator routes by. If you omit the `agents:` argument, `WithAgentService` will assume a single agent named after the Aspire resource — see the [Agent discovery](#agent-discovery) section below.

Each agent service only needs to map the standard OpenAI API endpoints — no custom discovery endpoints are required:

```csharp
// In the agent service's Program.cs
builder.AddChatClientAgent("writer", "You write short stories.");
builder.Services.AddOpenAIResponses();
builder.Services.AddOpenAIConversations();

var app = builder.Build();

app.MapOpenAIResponses();
app.MapOpenAIConversations();
```

## How it works

`AddDevUI` starts an **in-process aggregator** inside the AppHost — no external container image is needed. The aggregator is a lightweight Kestrel server that:

1. **Serves the DevUI frontend** from the embedded resources of the `Microsoft.Agents.AI.DevUI` package, which this package depends on. Agent services don't need to call `MapDevUI()`.
2. **Aggregates entities** from all configured agent service backends into a single `/v1/entities` listing. Each entity ID is prefixed with the backend name to ensure uniqueness across services (e.g., `writer-agent/writer`, `editor-agent/editor`).
3. **Routes requests** to the correct backend based on the entity ID prefix. When DevUI sends a `POST /v1/responses` or `/v1/conversations` request, the aggregator strips the prefix and forwards it to the appropriate service.
4. **Streams SSE responses** for the `/v1/responses` endpoint, so agent responses stream back to the DevUI frontend in real time.
5. **Correlates OpenTelemetry traces** with each response when the Aspire Dashboard telemetry API is available. The aggregator propagates a unique W3C trace context to the selected agent service, retrieves matching spans from the dashboard after the response completes, and displays them in DevUI's Traces tab.

The aggregator publishes its URL to the Aspire dashboard, where it appears as a clickable link.

## Tracing

Tracing is enabled automatically when the running Aspire Dashboard exposes its telemetry API, available in Aspire 13.2 and later. DevUI checks this capability at startup, so older or unavailable dashboards do not delay agent responses or produce trace errors in the UI.

Agent services must still be configured to emit and export OpenTelemetry spans to Aspire. This normally means using Aspire service defaults and registering the Agent Framework activity sources used by the service. The aggregator keeps the dashboard API key server-side; it is never returned to the browser.

Aspire commonly exports spans in batches, so trace events may appear shortly after an answer completes. Trace retrieval works for streaming and non-streaming responses, happens in the background, and does not keep the chat response in a streaming state.

DevUI merges trace snapshots throughout a bounded polling window of about six seconds. Spans exported after that window may be missing. For non-streaming responses, the aggregator forwards the body as it arrives and captures the top-level response ID from only the first 64 KiB. An ID outside that prefix leaves the response unchanged but cannot be correlated with traces.

OpenTelemetry attributes can contain sensitive prompts, responses, tool arguments, or results when sensitive-data capture is enabled. Only enable sensitive telemetry in an appropriately secured development environment.

## Agent discovery

By default, `WithAgentService` declares a single agent named after the Aspire resource. This is convenient when the resource name and the agent name are the same:

```csharp
var writerAgent = builder.AddProject<Projects.WriterAgent>("writer")
    .WithHttpHealthCheck("/health");

builder.AddDevUI("devui")
    .WithAgentService(writerAgent); // matches builder.AddAIAgent("writer", ...) in WriterAgent
```

Provide explicit `agents` metadata when the agent name differs from the resource name (as in the [Usage example](#usage-example) above) or when a single service hosts multiple agents:

```csharp
builder.AddDevUI("devui")
    .WithAgentService(multiAgentService, agents:
    [
        new("writer", "Writes short stories"),
        new("editor", "Edits and formats stories"),
    ]);
```

Agent metadata is declared at the AppHost level so the aggregator builds the entity listing directly — agent services don't need a `/v1/entities` endpoint.

## Configuration

### Custom entity ID prefix

By default, entity IDs are prefixed with the Aspire resource name. You can specify a custom prefix:

```csharp
builder.AddDevUI("devui")
    .WithAgentService(myService, entityIdPrefix: "custom-prefix");
```

### Custom port

You can specify a fixed host port for the DevUI web interface:

```csharp
builder.AddDevUI("devui", port: 8090);
```

## Polyglot AppHost support

`AddDevUI`, `WithAgentService`, `DevUIResource`, and `AgentEntityInfo` are exported through the Aspire Type System (ATS), so polyglot Aspire AppHosts (such as TypeScript AppHosts) can register DevUI and wire up agent backends:

```ts
const devui = await builder.addDevUI("devui");
await devui.withAgentService(writerAgent, {
  agents: [{ id: "writer", description: "Writes short stories" }],
});
```

## Additional documentation

* https://github.com/microsoft/agent-framework
* https://github.com/microsoft/agent-framework/tree/main/dotnet/src/Microsoft.Agents.AI.DevUI

## Feedback & contributing

https://github.com/dotnet/aspire
