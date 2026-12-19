---
status: accepted
contact: sergeymenshykh
date: 2026-12-03
deciders: sergeymenshykh
consulted: baywet, westey-m
---

# .NET hosting: keep slim agent and workflow host builders

## Context and Problem Statement

`Microsoft.Agents.AI.Hosting` lets an ASP.NET Core app expose AI agents over protocols such as OpenAI
Responses, A2A, and AG-UI. Its preview API includes `IHostedAgentBuilder`, a fluent helper for registering
an agent and its hosting services, and the closely related `IHostedWorkflowBuilder` for workflows. A public
API review raised concerns about `IHostedAgentBuilder`.

**Question:** Should `IHostedAgentBuilder` and `IHostedWorkflowBuilder` stay in the public hosting API? If
they stay, what must change?

### Key terms

- **Hosting**: exposing an `AIAgent` to callers over a protocol such as OpenAI Responses, A2A, or AG-UI.
- **DI (dependency injection)**: the .NET service registry (`IServiceCollection`). Code registers services
  at startup and resolves them later.
- **Keyed registration**: a DI registration identified by a key, for example
  `AddKeyedSingleton<AIAgent>("pirate", ...)`. Hosting uses the **agent name** as the key.
- **Lifetime**: how long a service instance lives: `Singleton` (one per app), `Scoped` (one per request),
  or `Transient` (new each time).
- **Session store**: saves conversation state between requests.
- **Isolation**: a session store that shows each caller only their own sessions.

### What `IHostedAgentBuilder` is

`AddAIAgent(...)` registers an agent and returns an `IHostedAgentBuilder`. The builder holds the agent
name, the service collection, and the agent's lifetime. Its extension methods use them to register more
services for the same agent.

**Without the builder**, you repeat the agent name and must know which services hosting looks up by it:

```csharp
webAppBuilder.Services.AddKeyedSingleton<AIAgent>("pirate", (sp, key) => /* ... */);
webAppBuilder.Services.AddKeyedSingleton<AITool>("pirate", AIFunctionFactory.Create(GetWeather));
webAppBuilder.Services.AddKeyedSingleton<AgentSessionStore>("pirate", new InMemoryAgentSessionStore());
webAppBuilder.Services.AddA2AServer("pirate");

app.MapA2AJsonRpc("pirate", "/a2a/pirate");
```

**With the builder**, you write the name once:

```csharp
IHostedAgentBuilder pirateHostedAgentBuilder = webAppBuilder.AddAIAgent("pirate", "You are a pirate.")
    .WithAITool(AIFunctionFactory.Create(GetWeather))
    .WithInMemorySessionStore()
    .AddA2AServer();

app.MapA2AJsonRpc(pirateHostedAgentBuilder, "/a2a/pirate");
```

The builder adds no new capability: everything it does can also be written with keyed registrations. The
only gap on the plain DI side is that OpenAI Responses and Chat Completions cannot yet be mapped by agent
name (see Option 3).

### Extension method groups

The builder methods fall into three groups.

**1. Create** methods register an agent and return a builder for it:

```csharp
IHostedAgentBuilder pirateHostedAgentBuilder = webAppBuilder.AddAIAgent("pirate", "You are a pirate.");     // a ChatClientAgent from instructions
IHostedAgentBuilder helperHostedAgentBuilder = webAppBuilder.AddAIAgent("helper", (sp, name) => /* ... */); // any AIAgent from a factory
IHostedAgentBuilder flowHostedAgentBuilder = webAppBuilder.AddWorkflow("flow", /* ... */).AddAsAIAgent();   // a workflow exposed as an agent
```

**2. Configure** methods register services for that agent, such as tools, a session store, or a protocol
server. Each returns the builder, so calls can be chained:

```csharp
pirateHostedAgentBuilder
    .WithAITool(AIFunctionFactory.Create(GetWeather))  // tool
    .WithInMemorySessionStore()                        // session store
    .AddA2AServer();                                   // protocol server
```

**3. Expose** methods map HTTP endpoints that let clients call the agent. They use the builder only to get
the agent name:

```csharp
WebApplication app = webAppBuilder.Build();
app.MapOpenAIResponses(pirateHostedAgentBuilder);
app.MapA2AJsonRpc(pirateHostedAgentBuilder, "/a2a/pirate");
app.MapAGUIServer(pirateHostedAgentBuilder, "/agui/pirate");
```

### Problems raised in the API review

1. **A second, incomplete way to build agents, mixed with hosting.** One builder chain both builds the
   agent and configures how it is hosted:

   | Concern | APIs that use the builder |
   |---|---|
   | Building the agent | `AddAIAgent` overloads that take instructions or a chat client, `WithAITool`, `WithAITools` |
   | Hosting the agent | `With*SessionStore`, `AddA2AServer`, `Map*` |

   The name `IHostedAgentBuilder` suggests that it builds agents, so users expect every agent feature
   there. It covers tools, but not context providers, chat history providers, or future agent features.
2. **Tools behave differently by overload.** `WithAITool` works with the `ChatClientAgent` convenience
   overloads, but the custom factory overload does not use the registered tools. The factory must look
   them up and pass them to the agent itself, as the
   [AG-UI sample](../../dotnet/samples/05-end-to-end/AGUIClientServer/AGUIServer/Program.cs) does:

   ```csharp
   webAppBuilder
       .AddAIAgent("helper", (services, name) =>
       {
           return new ChatClientAgent(
               chatClient, "Be helpful", name,
               tools: services.GetKeyedServices<AITool>(name).ToList());
       })
       .WithAITool(new WeatherTool());
   ```

   Without `tools:`, the weather tool is registered but the agent can't use it. A workflow agent created
   with `AddWorkflow(...).AddAsAIAgent()` also ignores keyed tools.
3. **Generic names hide specific types.** Four of the five `AddAIAgent` overloads always create a
   `ChatClientAgent`.
4. **Limited real extensibility.** Third parties can add extension methods, but they can only register
   keyed services that hosting already knows how to consume.
5. **Lifetimes, keys and defaults are hidden.** With the builder, you can't tell from your own code what
   gets registered, under which key, for how long, or with which defaults:

   ```csharp
   webAppBuilder.AddAIAgent("pirate", "You are a pirate.")  // Agent lifetime: Singleton, by default.
       .WithAITool(AIFunctionFactory.Create(GetWeather))   // Keyed by "pirate", Singleton.
       .WithInMemorySessionStore();                        // Wrapped with isolation, by default.
   ```

   With plain keyed DI (see "Without the builder" above), the key and lifetime are written in each call,
   and nothing is added silently.

## Decision Drivers

- **One clear model**: one predictable way to register and host agents, which behaves the same for every
  kind of agent.
- **Separation of concerns**: building an agent and hosting it are configured separately.
- **Transparency**: API names and user code show what is created, under which key, for how long, and with
  which defaults.
- **Low maintenance**: ideally, new agent features work in hosting without new builder methods.
- **Ease of use**: common scenarios need little code and are easy to discover.

## Considered Options

- **Option 1**: Keep the builder as it is
- **Option 2**: Keep a slim, hosting-only builder
- **Option 3**: Remove the builders and use plain keyed DI

### Option 1: Keep the builder as it is

Both builders stay unchanged.

**Pros**

- It needs no work and no migration.
- The agent name is written once. Later calls read it from the builder.
- The pattern is familiar to .NET developers: `services.AddHttpClient("github")` and Aspire's
  `builder.AddRedis("cache")` also return a builder for one named item.

**Cons**

- Every problem listed above remains, including `WithAITool` having no effect for some agents.

### Option 2: Keep a slim, hosting-only builder

The user builds the agent completely in a factory. The builder only handles hosting.

```csharp
IAgentHostBuilder pirateAgentHostBuilder = webAppBuilder
    // Building the agent: chat client, instructions, and tools are all set in the factory.
    .AddAIAgent("pirate", (sp, name) =>
    {
        return new ChatClientAgent(
            sp.GetRequiredService<IChatClient>(),
            instructions: "You are a pirate.",
            name: name,
            tools: [AIFunctionFactory.Create(GetWeather)]);
    })
    // Hosting the agent: only hosting methods are available on the builder.
    .WithInMemorySessionStore()
    .AddA2AServer();
```

Changes:

1. Remove `WithAITool` and `WithAITools`, and the tool lifetime check that exists only for them, leaving
   only hosting methods on the builder. The factory passes tools to the agent.
2. Rename the `AddAIAgent` overloads that create a `ChatClientAgent` to `AddChatClientAgent`. Keep the
   factory-based `AddAIAgent` overload, which works with any `AIAgent`.
3. Clean up the builder's members: remove the `Lifetime` property if nothing still needs it, and rename
   `ServiceCollection` to `Services`, matching other .NET builders such as `IHttpClientBuilder.Services`.
4. Rename `IHostedAgentBuilder` and `IHostedWorkflowBuilder`, as described below.

**Pros**

- Users keep the fluent style and the agent name is written once.
- Hosting methods remain easy to find through IntelliSense.
- Methods on the builder only configure hosting.
- Breaking changes are acceptable, because the API is experimental. Users of `WithAITool` and the renamed
  `AddAIAgent` overloads must still update their agent registrations.

**Cons**

- There are still two ways to call every hosting API: with the builder or with a name.
- Little value remains: the builder mostly carries the agent name.
- The chain still mixes concerns: `AddAIAgent` and `AddChatClientAgent` register the agent, and
  `AddChatClientAgent` also configures it with instructions and a chat client, before the hosting methods
  that follow.

### Option 3: Remove the builders and use plain keyed DI

Users register the agent and its hosting services with keyed DI, then map endpoints by agent name. The
safeguards the builder provides move into hosting itself, so they protect every user. The workflow builder
is removed too, because it only leads into the agent builder.

Required work:

1. Remove `IHostedAgentBuilder`, its extension methods, the `AddAIAgent` overloads, the builder overloads
   of `Map*` and `AddA2AServer`, and `WithAzureBlobSessionStore`.
2. Add name-based overloads `MapOpenAIResponses(agentName, path, ...)` and
   `MapOpenAIChatCompletions(agentName, path = null, ...)`. An overload
   `MapOpenAIResponses(responsesPath)` already exists, with the path as its first parameter. So
   `MapOpenAIResponses("pirate")` would map the route `pirate`, not the `pirate` agent. To avoid this, the
   new overload's `path` is required, and callers pass `path: null` for the default route.
3. Add isolation in hosting for OpenAI Responses, as A2A and AG-UI already do, with one documented default
   and a clear opt-out.
4. Remove `IHostedWorkflowBuilder`, `AddWorkflow`, and `AddAsAIAgent`. Users register the workflow as a
   keyed agent, as shown in "Before and after".

**Pros**

- There is one model: create the agent, register it under its name, and map it by name.
- Building the agent and hosting it are separate steps.
- Tools, context providers, chat history providers, and future agent features work without hosting
  changes.
- Registrations and lifetimes are visible in user code.
- Isolation applies no matter how the agent is registered.
- A convenience API can be added later without breaking users if real demand appears.
- Breaking changes are acceptable, because the API is experimental. Current users must still rewrite their
  builder calls.

**Cons**

- Hosting options are harder to find. With the builder, autocomplete lists them after `AddAIAgent(...)`.
  Without it, users must learn from documentation which services to register under the agent's name.
- A session store registered under the wrong key, for example `"Pirate"` instead of `"pirate"`, is
  silently ignored, so the agent's sessions are not saved. The builder makes this mistake impossible.
- There is more setup code: each store and protocol is a separate DI call.
- The builder's tool lifetime check is lost. Standard DI scope validation catches the same mistakes, but is
  on by default only in the Development environment.

### Before and after

| | With builder | Without builder |
|---|---|---|
| Agent and tools | `AddAIAgent(...)` + `WithAITool(...)` | `AddKeyedSingleton<AIAgent>(name, ...)`, tools passed to the agent |
| Session store | `.WithInMemorySessionStore()` | `AddKeyedSingleton<AgentSessionStore>(name, new InMemoryAgentSessionStore())` |
| Workflow as agent | `AddWorkflow(name, ...).AddAsAIAgent()` | `AddKeyedSingleton<AIAgent>(name, ...)`, returning `workflow.AsAIAgent(...)` |
| Session isolation | Added by session-store methods | Added by hosting |
| A2A server | `.AddA2AServer()` | `AddA2AServer(name)`, which already exists |
| Endpoint | `MapA2AJsonRpc(pirateHostedAgentBuilder, path)` | `MapA2AJsonRpc(name, path)`, which already exists |
| Agent name | Written once | Repeated in every call |

The example below is adapted from the `AspNetAgentAuthorization` sample, which hosts an expense approval
agent. Its tools are methods on `ExpenseService`, which comes from DI. Both versions below start with the
same setup:

```csharp
// Services the tools depend on, plus OpenAI Responses support.
webAppBuilder.Services.AddHttpContextAccessor();
webAppBuilder.Services.AddSingleton<IUserContext, KeycloakUserContext>();
webAppBuilder.Services.AddSingleton<ExpenseService>();
webAppBuilder.AddOpenAIResponses();

// Identifies each signed-in caller, so session isolation can keep their sessions separate.
webAppBuilder.Services.UseClaimsBasedAgentIsolation();

IChatClient chatClient = new OpenAIClient(apiKey).GetChatClient(model).AsIChatClient();
```

Before, with the builder:

```csharp
// Register the agent (group 1), its tools and session store (group 2).
IHostedAgentBuilder expenseHostedAgentBuilder = webAppBuilder
    .AddAIAgent("ExpenseApprovalAgent", "You are an expense approval assistant. ...", chatClient)
    .WithAITool(sp => AIFunctionFactory.Create(sp.GetRequiredService<ExpenseService>().ListPendingExpenses))
    .WithAITool(sp => AIFunctionFactory.Create(sp.GetRequiredService<ExpenseService>().ApproveExpense))
    .WithInMemorySessionStore();   // Registered under "ExpenseApprovalAgent" and wrapped with isolation.

WebApplication app = webAppBuilder.Build();

// Expose the agent (group 3).
app.MapOpenAIResponses(expenseHostedAgentBuilder);
```

After, without the builder:

```csharp
// Register the agent. Its tools are passed to the constructor.
webAppBuilder.Services.AddSingleton<AIAgent>(sp =>
{
    ExpenseService expenseService = sp.GetRequiredService<ExpenseService>();

    return new ChatClientAgent(
        chatClient,
        name: "ExpenseApprovalAgent",
        instructions: "You are an expense approval assistant. ...",
        tools:
        [
            AIFunctionFactory.Create(expenseService.ListPendingExpenses),
            AIFunctionFactory.Create(expenseService.ApproveExpense),
        ]);
});

// Register the session store under the agent name. Hosting adds isolation (Option 3, required work item 3).
webAppBuilder.Services.AddKeyedSingleton<AgentSessionStore>("ExpenseApprovalAgent", new InMemoryAgentSessionStore());

WebApplication app = webAppBuilder.Build();

// Expose the finished agent. Hosting finds the session store by the agent's name.
AIAgent agent = app.Services.GetRequiredService<AIAgent>();
app.MapOpenAIResponses(agent);
```

## Option 2: renaming `IHostedAgentBuilder`

After Option 2, the builder only configures hosting, but the name `IHostedAgentBuilder` suggests that it
builds agents. This is the confusion behind problem 1.

| Option | Name | Pros | Cons |
|---|---|---|---|
| A | Keep `IHostedAgentBuilder` | No change for users | Still suggests that it builds agents |
| B | Rename to `IAgentHostingBuilder` | Says it configures hosting | Users must update the type name where they declare it |
| C | Rename to `IAgentHostBuilder` | Says it configures the agent's host, like `WebHostBuilder` | Users must update the type name where they declare it |

Chosen: **option C**. The API is experimental, so the rename is cheap now.

## Option 2: what to do with `IHostedWorkflowBuilder`

A **workflow** connects several agents or steps into one process, for example running agents in sequence.
`AddWorkflow(name, factory)` registers a `Workflow` under the name and returns an `IHostedWorkflowBuilder`.
Like the agent builder, it only holds the name and the app builder. Its only method, `AddAsAIAgent()`,
registers the workflow as an agent under the same name and returns an `IHostedAgentBuilder`. The workflow
builder exists to lead into the agent builder, so its future depends on the agent builder's.

Today's API:

```csharp
public interface IHostedWorkflowBuilder
{
    string Name { get; }                                    // The workflow name; also the default agent name.
    IHostApplicationBuilder HostApplicationBuilder { get; } // The app builder that AddWorkflow was called on.
}

// Registers the workflow under `name` and returns a workflow builder.
IHostedWorkflowBuilder AddWorkflow(this IHostApplicationBuilder builder, name, factory, lifetime = Singleton);

// Registers the workflow as an agent under the workflow name and returns the agent builder.
IHostedAgentBuilder AddAsAIAgent(this IHostedWorkflowBuilder builder, lifetime = Singleton, includeWorkflowOutputsInResponse = false);

// Same, but registers the agent under `name`.
IHostedAgentBuilder AddAsAIAgent(this IHostedWorkflowBuilder builder, name, lifetime = Singleton, includeWorkflowOutputsInResponse = false);
```

Usage:

```csharp
// Register a workflow named "flow" that runs the writer, then the editor.
IHostedWorkflowBuilder flowHostedWorkflowBuilder = webAppBuilder.AddWorkflow("flow", (sp, name) =>
{
    return AgentWorkflowBuilder.BuildSequential(workflowName: name, agents: [writerAgent, editorAgent]);
});

// Register the workflow as an agent named "flow".
IHostedAgentBuilder flowHostedAgentBuilder = flowHostedWorkflowBuilder.AddAsAIAgent();

WebApplication app = webAppBuilder.Build();

// Expose the workflow agent over the OpenAI Responses protocol.
app.MapOpenAIResponses(flowHostedAgentBuilder);
```

Under Option 2, the workflow builder hosts nothing itself. After `IHostedAgentBuilder` is renamed to
`IAgentHostBuilder` (see the previous section), its name no longer matches either.

| Option | Name | Pros | Cons |
|---|---|---|---|
| A | Keep `IHostedWorkflowBuilder` | No change for users | Doesn't match `IAgentHostBuilder` |
| B | Rename to `IWorkflowHostBuilder` | Matches the agent builder's name | Suggests hosting methods, but it has none |
| C | Remove it: `AddWorkflow` returns `IHostApplicationBuilder` | One less type; the agent is created in a factory, like any other agent | One extra `AddAIAgent` call |

With option C, `AddWorkflow` stays an extension method on `IHostApplicationBuilder`. It registers the
workflow under its name, checks the workflow's name, and returns the app builder so the agent can be added
next:

```csharp
IAgentHostBuilder flowAgentHostBuilder = webAppBuilder
    .AddWorkflow("flow", (sp, name) =>
    {
        return AgentWorkflowBuilder.BuildSequential(workflowName: name, agents: [writerAgent, editorAgent]);
    })
    .AddAIAgent("flow", (sp, name) =>
    {
        return sp.GetRequiredKeyedService<Workflow>(name)
            .AsAIAgent(name: name, executionEnvironment: InProcessExecution.Concurrent);
    });
```

Chosen: **option B**. It keeps the current `AddWorkflow(...).AddAsAIAgent()` convenience and names the
workflow builder consistently with `IAgentHostBuilder`. `AddAsAIAgent` returns `IAgentHostBuilder`. Before
finalizing the name, confirm that `IWorkflowHostBuilder` doesn't conflict with an existing public type.

## Decision Outcome

Chosen option: **Option 2, keep a slim, hosting-only builder**:

> Retain the fluent builder model, but restrict it to a thin, hosting-oriented API. Remove
> agent-configuration behavior that produces inconsistent or implicit semantics, make registered agent
> types explicit in API names, and keep the builder experimental during RC so its shape can evolve based
> on feedback before GA.

- Option 1 was rejected because every problem listed above remains.
- Option 3 was not chosen because hosting options become much harder to discover. Users must know which
  services and keys hosting expects, instead of finding the hosting methods through IntelliSense.

### Consequences

- The renames and removals break current users of the experimental API. The builders stay experimental
  during the release candidate (RC) period, so their shape can still change before general availability
  (GA).
- Isolation is not part of this change. It is handled by separate hosting changes, which make isolation
  strict by default: missing isolation configuration does not silently produce an unsafe setup.
