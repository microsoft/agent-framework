// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using AGUI.Abstractions;
using AGUI.Server;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;

namespace Microsoft.Agents.AI.Hosting.AGUI.AspNetCore;

/// <summary>
/// Provides extension methods for mapping AG-UI agents to ASP.NET Core endpoints.
/// </summary>
/// <remarks>
/// The pipeline that converts <see cref="ChatResponseUpdate"/> streams into AG-UI events is provided by
/// the public AG-UI .NET SDK (<c>ChatResponseUpdateAGUIExtensions.AsAGUIEventStreamAsync</c>).
/// This class layers Agent Framework concerns (<see cref="AgentSessionStore"/> persistence and caller-scoped
/// session isolation) on top of that pipeline.
/// </remarks>
public static class AGUIEndpointRouteBuilderExtensions
{
    /// <summary>
    /// Maps an AG-UI agent endpoint using an agent registered in dependency injection via <see cref="IAgentHostBuilder"/>.
    /// </summary>
    /// <param name="endpoints">The endpoint route builder.</param>
    /// <param name="agentBuilder">The agent host builder that identifies the agent registration.</param>
    /// <param name="pattern">The URL pattern for the endpoint.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for the mapped endpoint.</returns>
    /// <remarks>
    /// <para>
    /// The agent and its session store are resolved for each request as described in
    /// <see cref="MapAGUIServer(IEndpointRouteBuilder, string, string)"/>, so the registered lifetime of the agent is
    /// honored. Persisted sessions are partitioned by the registration name.
    /// </para>
    /// <para>
    /// See <see cref="MapAGUIServer(IEndpointRouteBuilder, string, AIAgent)"/> for authentication,
    /// authorization, and caller-scoped session isolation requirements.
    /// </para>
    /// </remarks>
    public static IEndpointConventionBuilder MapAGUIServer(
        this IEndpointRouteBuilder endpoints,
        IAgentHostBuilder agentBuilder,
        [StringSyntax("route")] string pattern)
    {
        ArgumentNullException.ThrowIfNull(endpoints);
        ArgumentNullException.ThrowIfNull(agentBuilder);

        return endpoints.MapAGUIServer(agentBuilder.Name, pattern);
    }

    /// <summary>
    /// Maps an AG-UI agent endpoint using a named agent registered in dependency injection.
    /// </summary>
    /// <param name="endpoints">The endpoint route builder.</param>
    /// <param name="agentName">The name of the keyed agent registration to resolve from dependency injection.</param>
    /// <param name="pattern">The URL pattern for the endpoint.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for the mapped endpoint.</returns>
    /// <remarks>
    /// <para>
    /// The keyed <see cref="AIAgent"/>, its keyed <see cref="AgentSessionStore"/>, and the
    /// <see cref="IsolationKeyProvider"/> are resolved from <see cref="HttpContext.RequestServices"/>
    /// for each request, so the configured DI lifetime of the agent registration is honored.
    /// Persisted sessions are partitioned by <paramref name="agentName"/>, which remains stable across
    /// scoped or transient agent instances.
    /// </para>
    /// <para>
    /// See <see cref="MapAGUIServer(IEndpointRouteBuilder, string, AIAgent)"/> for authentication,
    /// authorization, and caller-scoped session isolation requirements.
    /// </para>
    /// </remarks>
    public static IEndpointConventionBuilder MapAGUIServer(
        this IEndpointRouteBuilder endpoints,
        string agentName,
        [StringSyntax("route")] string pattern)
    {
        ArgumentNullException.ThrowIfNull(endpoints);
        ArgumentNullException.ThrowIfNull(agentName);

        HostedAgentResolution.EnsureAgentRegistered(endpoints.ServiceProvider, agentName);

        return MapAGUIServerCore(endpoints, pattern, context =>
        {
            var agent = context.RequestServices.GetRequiredKeyedService<AIAgent>(agentName);
            return (agent, agentName);
        });
    }

    /// <summary>
    /// Maps an AG-UI agent endpoint that selects the agent to invoke for each request.
    /// </summary>
    /// <param name="endpoints">The endpoint route builder.</param>
    /// <param name="pattern">The URL pattern for the endpoint.</param>
    /// <param name="agentSelector">
    /// A delegate invoked once per request that returns the agent to invoke, or <see langword="null"/> when
    /// no agent matches the request. The delegate can use route values, claims, headers, and
    /// <see cref="HttpContext.RequestServices"/> to select or resolve the agent.
    /// </param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for the mapped endpoint.</returns>
    /// <remarks>
    /// <para>
    /// When <paramref name="agentSelector"/> returns <see langword="null"/>, the endpoint responds with
    /// <c>404 Not Found</c> without loading session state.
    /// </para>
    /// <para>
    /// The selected agent's <see cref="AIAgent.Name"/> is its stable logical identity: it is used to resolve the
    /// keyed <see cref="AgentSessionStore"/> from <see cref="HttpContext.RequestServices"/> and to partition
    /// persisted sessions, so conversations continue across requests even when the selector returns a new agent
    /// instance each time. The selected agent must therefore have a non-empty name, and agents that must not
    /// share persisted sessions must have different names.
    /// </para>
    /// <para>
    /// Selection is not an authorization boundary. Enforce authorization with ASP.NET Core authorization
    /// policies, or return <see langword="null"/> from <paramref name="agentSelector"/> for agents the caller must
    /// not reach. See <see cref="MapAGUIServer(IEndpointRouteBuilder, string, AIAgent)"/> for authentication,
    /// authorization, and caller-scoped session isolation requirements.
    /// </para>
    /// </remarks>
    public static IEndpointConventionBuilder MapAGUIServer(
        this IEndpointRouteBuilder endpoints,
        [StringSyntax("route")] string pattern,
        Func<HttpContext, AIAgent?> agentSelector)
    {
        ArgumentNullException.ThrowIfNull(endpoints);
        ArgumentNullException.ThrowIfNull(agentSelector);

        return MapAGUIServerCore(endpoints, pattern, context =>
        {
            if (agentSelector(context) is not { } agent)
            {
                return null;
            }

            return (agent, HostedAgentResolution.GetSelectedAgentName(agent));
        });
    }

    /// <summary>
    /// Maps an AG-UI agent endpoint.
    /// </summary>
    /// <param name="endpoints">The endpoint route builder.</param>
    /// <param name="pattern">The URL pattern for the endpoint.</param>
    /// <param name="aiAgent">The agent instance.</param>
    /// <returns>An <see cref="IEndpointConventionBuilder"/> for the mapped endpoint.</returns>
    /// <exception cref="ArgumentException">The <see cref="AIAgent.Name"/> of <paramref name="aiAgent"/> is empty or consists only of whitespace.</exception>
    /// <exception cref="ArgumentNullException">The <see cref="AIAgent.Name"/> of <paramref name="aiAgent"/> is <see langword="null"/>.</exception>
    /// <remarks>
    /// <para>
    /// If an <see cref="AgentSessionStore"/> is registered in dependency injection keyed by the agent's name,
    /// it will be used to persist conversation sessions across requests using the AG-UI thread ID as the
    /// conversation identifier. If no session store is registered, sessions are ephemeral (not persisted).
    /// The supplied agent instance is used for every request, while the session store is resolved from
    /// <see cref="HttpContext.RequestServices"/> for each request.
    /// </para>
    /// <para>
    /// The agent's <see cref="AIAgent.Name"/> is its stable logical identity: it keys the session store and partitions
    /// persisted sessions, as it does for the named, hosted, and selector mappings. The same agent exposed through
    /// several mappings therefore continues the same conversations for a given thread ID, and so does any agent
    /// instance with the same name that uses the same session store. Agents that must not share persisted sessions must
    /// have different names.
    /// </para>
    /// <para>
    /// <strong>AG-UI context.</strong> Each non-empty <c>RunAgentInput.Context</c> collection is forwarded
    /// as one additional trailing <see cref="ChatRole.User"/> message. The message starts with
    /// <c>AG-UI context (client-provided data):</c>; each context entry follows as a JSON object with
    /// <c>description</c> and <c>value</c> string properties, one entry per line (newline-delimited JSON).
    /// This client-provided grounding data is not promoted to system instructions and must be treated as
    /// untrusted input. If a continuation request already contains the same most-recent AG-UI context
    /// message, the endpoint does not append a duplicate.
    /// </para>
    /// <para>
    /// <strong>Trust model.</strong> The AG-UI <c>RunAgentInput.ThreadId</c> arrives
    /// from the wire and is treated as a chain-resume identifier, not as an authorization
    /// token. Multi-user hosts must register an <see cref="IsolationKeyProvider"/> that
    /// derives a stable, unique caller identity from trusted authentication, not from request
    /// fields such as <c>ThreadId</c>. For ASP.NET Core claims-based isolation, register
    /// <c>AddHttpContextAccessor()</c> and <c>UseClaimsBasedAgentIsolation(...)</c> from
    /// <c>Microsoft.Agents.AI.Hosting.AspNetCore</c>.
    /// </para>
    /// <para>
    /// Session keys contain the thread ID and the agent's identity, and session lookups and saves add the
    /// caller's isolation key from the provider. When a provider is registered, missing or blank isolation keys are rejected
    /// instead of falling back to shared storage. Without a provider, keys carry no isolation partition:
    /// any caller who knows a thread ID can access that persisted session. This shared mode is unsafe for
    /// multi-user hosts. A session store registered with <c>WithSessionStore(...)</c> uses the isolation
    /// settings it was registered with.
    /// </para>
    /// <para>
    /// Isolation does not authenticate callers or authorize access to the agent or its tools.
    /// This method does not require authorization automatically. Configure ASP.NET Core
    /// authentication and authorization, and call <c>RequireAuthorization()</c> (or apply an
    /// appropriate policy) on the returned endpoint builder. Requiring authentication alone
    /// does not isolate persisted sessions; multi-user hosts need both controls. Clients must
    /// supply their credentials on every request, including continuation and approval requests.
    /// </para>
    /// </remarks>
    public static IEndpointConventionBuilder MapAGUIServer(
        this IEndpointRouteBuilder endpoints,
        [StringSyntax("route")] string pattern,
        AIAgent aiAgent)
    {
        ArgumentNullException.ThrowIfNull(endpoints);
        ArgumentNullException.ThrowIfNull(aiAgent);

        // The agent is identified by its name, like the named, hosted, and selector mappings, so the same agent
        // exposed through several mappings continues the same conversations, also after the application restarts.
        ArgumentException.ThrowIfNullOrWhiteSpace(aiAgent.Name, nameof(aiAgent) + "." + nameof(aiAgent.Name));
        string agentName = aiAgent.Name;
        return MapAGUIServerCore(endpoints, pattern, _ => (aiAgent, agentName));
    }

    private static IEndpointConventionBuilder MapAGUIServerCore(
        IEndpointRouteBuilder endpoints,
        string pattern,
        Func<HttpContext, (AIAgent Agent, string AgentName)?> agentResolver)
    {
        IEndpointConventionBuilder endpoint = endpoints.MapPost(pattern, async (
            [FromBody] RunAgentInput? input,
            [FromServices] IOptions<Microsoft.AspNetCore.Http.Json.JsonOptions> jsonOptions,
            HttpContext context,
            CancellationToken cancellationToken) =>
        {
            if (input is null)
            {
                return Results.BadRequest();
            }

            // Resolve the agent before any session state is loaded so an unmatched selection never touches storage.
            if (agentResolver(context) is not { } resolved)
            {
                return Results.NotFound();
            }

#pragma warning disable MAAI001
            FeatureUsage.MarkUsed((int)FeatureIndex.HostingAgent);
#pragma warning restore MAAI001

            var jsonSerializerOptions = jsonOptions.Value.SerializerOptions;
            var streamOptions = context.GetEndpoint()?.Metadata.GetMetadata<AGUIStreamOptions>()
                ?? context.RequestServices.GetService<IOptions<AGUIStreamOptions>>()?.Value;

            var ctx = input.ToChatRequestContext(jsonSerializerOptions, streamOptions);
            IEnumerable<ChatMessage> modelMessages = ctx.Messages;

            // AG-UI context is client-provided grounding data, not trusted instructions. Add it as
            // a separate user message so agents that accept arbitrary AIAgent inputs can consume it.
            if (ctx.Input.Context is { Count: > 0 } contextItems)
            {
                var contextLines = new List<string> { "AG-UI context (client-provided data):" };
                foreach (AGUIContext item in contextItems)
                {
                    contextLines.Add($"{{\"description\":\"{JsonEncodedText.Encode(item.Description ?? string.Empty)}\",\"value\":\"{JsonEncodedText.Encode(item.Value ?? string.Empty)}\"}}");
                }

                ChatMessage contextMessage = new(ChatRole.User, string.Join("\n", contextLines));
                ChatMessage markedContextMessage = contextMessage.WithAgentRequestMessageSource(
                    new AgentRequestMessageSourceType("AGUIContext"),
                    "AGUIContext");
                ChatMessage? mostRecentGeneratedContext = ctx.Messages.LastOrDefault(IsAGUIContextMessage);
                if (mostRecentGeneratedContext?.Text != contextMessage.Text)
                {
                    modelMessages = [.. ctx.Messages, markedContextMessage];
                }
            }

            // AG-UI continuation is keyed by thread id. When the client does not supply one, generate a
            // stable id and write it back onto the input so the persisted session, the RUN_STARTED /
            // RUN_FINISHED events, and any continuation the client sends back all agree on the same id.
            var threadId = string.IsNullOrWhiteSpace(ctx.Input.ThreadId) ? Guid.NewGuid().ToString("N") : ctx.Input.ThreadId;
            ctx.Input.ThreadId = threadId;

            (AIAgent agent, string agentName) = resolved;
            AgentSessionStoreKey sessionKey = new AgentSessionStoreKey(threadId).WithPartition(
                AgentSessionStoreKey.AgentIdPartitionName,
                agentName);

            // The isolation settings and key provider are read from the request's services, so a key provider
            // registered with a per-request lifetime gets the current caller.
            var isolationFactory = IsolationKeyScopedAgentSessionStoreFactory.Create(context.RequestServices, agentName);

            // Without a registered store, sessions are ephemeral, but isolation rules still apply.
            AgentSessionStore registeredStore =
                context.RequestServices.GetKeyedService<AgentSessionStore>(agentName) ?? new NoopAgentSessionStore();

            // The caller's isolation key is read once and used for both the load and the save.
            AgentSessionStore sessionStore = await isolationFactory
                .CreateStoreAsync(registeredStore, cancellationToken).ConfigureAwait(false);
            var session = await sessionStore.GetOrCreateSessionAsync(agent, sessionKey, cancellationToken).ConfigureAwait(false);

            var events = agent
                .RunStreamingAsync(
                    modelMessages,
                    session: session,
                    options: new ChatClientAgentRunOptions { ChatOptions = ctx.ChatOptions },
                    cancellationToken: cancellationToken)
                .AsChatResponseUpdatesAsync()
                .AsAGUIEventStreamAsync(ctx, cancellationToken);

            // Wrap the event stream to save the session after streaming completes.
            var eventsWithSessionSave = SaveSessionAfterStreamingAsync(events, sessionStore, agent, sessionKey, session, cancellationToken);

            // The framework provides a first-class SSE result that flows through the
            // configured ASP.NET Core JsonSerializerOptions (which AddAGUIServer() augments with
            // AGUIJsonSerializerContext via the resolver chain).
            return TypedResults.ServerSentEvents(eventsWithSessionSave);
        });

        MarkFeatureUsed();
        return endpoint;
    }

    private static bool IsAGUIContextMessage(ChatMessage message) =>
        message.GetAgentRequestMessageSourceType() == new AgentRequestMessageSourceType("AGUIContext") &&
        message.GetAgentRequestMessageSourceId() == "AGUIContext";

    private static void MarkFeatureUsed()
    {
#pragma warning disable MAAI001
        FeatureUsage.MarkUsed((int)FeatureIndex.HostingAGUI);
#pragma warning restore MAAI001
    }

    private static async IAsyncEnumerable<BaseEvent> SaveSessionAfterStreamingAsync(
        IAsyncEnumerable<BaseEvent> events,
        AgentSessionStore sessionStore,
        AIAgent agent,
        AgentSessionStoreKey sessionKey,
        AgentSession session,
        [EnumeratorCancellation] CancellationToken cancellationToken)
    {
        await foreach (BaseEvent evt in events.ConfigureAwait(false))
        {
            yield return evt;
        }

        await sessionStore.SaveSessionAsync(agent, sessionKey, session, cancellationToken).ConfigureAwait(false);
    }
}
