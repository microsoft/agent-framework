// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;

#pragma warning disable MAAI001 // Session storage types are experimental.

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses;

/// <summary>
/// Response executor that uses an AIAgent to execute responses locally.
/// This is the default implementation for local execution.
/// </summary>
internal sealed class AIAgentResponseExecutor : IResponseExecutor
{
    private readonly AIAgent? _agent;
    private readonly string _registrationKey;
    private readonly IServiceScopeFactory _scopeFactory;
    private readonly OpenAIResponsesMapOptions _mapOptions;
    private readonly IsolationKeyScopedAgentSessionStoreFactory _isolationFactory;

    public AIAgentResponseExecutor(
        AIAgent agent,
        string registrationKey,
        IServiceScopeFactory scopeFactory,
        IsolationKeyScopedAgentSessionStoreFactory isolationFactory,
        OpenAIResponsesMapOptions? mapOptions = null)
    {
        ArgumentNullException.ThrowIfNull(agent);
        ArgumentException.ThrowIfNullOrEmpty(registrationKey);
        ArgumentNullException.ThrowIfNull(scopeFactory);
        ArgumentNullException.ThrowIfNull(isolationFactory);

        this._agent = agent;
        this._registrationKey = registrationKey;
        this._scopeFactory = scopeFactory;
        this._isolationFactory = isolationFactory;
        this._mapOptions = mapOptions ?? new OpenAIResponsesMapOptions();
    }

    public AIAgentResponseExecutor(
        string registrationKey,
        IServiceScopeFactory scopeFactory,
        IsolationKeyScopedAgentSessionStoreFactory isolationFactory,
        OpenAIResponsesMapOptions? mapOptions = null)
    {
        ArgumentException.ThrowIfNullOrEmpty(registrationKey);
        ArgumentNullException.ThrowIfNull(scopeFactory);
        ArgumentNullException.ThrowIfNull(isolationFactory);

        this._registrationKey = registrationKey;
        this._scopeFactory = scopeFactory;
        this._isolationFactory = isolationFactory;
        this._mapOptions = mapOptions ?? new OpenAIResponsesMapOptions();
    }

    public async ValueTask<ResponseError?> ValidateRequestAsync(
        CreateResponse request,
        CancellationToken cancellationToken = default)
    {
        AsyncServiceScope scope = this._scopeFactory.CreateAsyncScope();
        await using (scope.ConfigureAwait(false))
        {
            (AIAgent agent, AgentSessionStore? sessionStore) = this.ResolveAgent(scope.ServiceProvider);
            ResponseError? sessionError =
                AgentResponseExecution.ValidateSessionRequirements(request, sessionStore is not null);
            return sessionError
                ?? this.ValidateRunOptions(request)
                ?? await AgentResponseExecution.ValidatePendingApprovalResponsesAsync(
                    agent,
                    // Validation runs during the HTTP request, so the provider can identify the caller.
                    async ct => sessionStore is null
                        ? null
                        : new ResponseSessionStorage(
                            await this._isolationFactory.CreateStoreAsync(sessionStore, ct).ConfigureAwait(false),
                            this._registrationKey),
                    request,
                    cancellationToken).ConfigureAwait(false);
        }
    }

    internal ResponseError? ValidateRunOptions(CreateResponse request)
    {
        try
        {
            // Map options during validation so that unsupported request settings are surfaced
            // as a clean request error rather than an unhandled exception during execution.
            _ = this._mapOptions.RunOptionsFactory(request.ToRequestInfo());
            return null;
        }
        catch (NotSupportedException ex)
        {
            return new ResponseError
            {
                Code = "unsupported_parameter",
                Message = ex.Message
            };
        }
    }

    public async IAsyncEnumerable<StreamingResponseEvent> ExecuteAsync(
        AgentInvocationContext context,
        CreateResponse request,
        IReadOnlyList<ChatMessage>? conversationHistory = null,
        [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        // The scope surrounds the full enumeration so background execution retains scoped
        // agents and stores through session persistence after the HTTP request has returned.
        AsyncServiceScope scope = this._scopeFactory.CreateAsyncScope();
        await using (scope.ConfigureAwait(false))
        {
            (AIAgent agent, AgentSessionStore? sessionStore) = this.ResolveAgent(scope.ServiceProvider);

            // Background work cannot safely query IHttpContextAccessor after the request has ended, so the run's
            // store uses the trusted isolation key captured by InMemoryResponsesService before detaching.
            ResponseSessionStorage? sessionStorage = sessionStore is null
                ? null
                : new ResponseSessionStorage(
                    this._isolationFactory.CreateStore(sessionStore, context.IsolationKey),
                    this._registrationKey);

            // Agent selection is fixed by the endpoint. The remaining response execution behavior is
            // shared with request-routed hosted agents.
            await foreach (StreamingResponseEvent streamingEvent in AgentResponseExecution.ExecuteAsync(
                agent, sessionStorage, this._mapOptions, context, request, conversationHistory, cancellationToken).ConfigureAwait(false))
            {
                yield return streamingEvent;
            }
        }
    }

    private (AIAgent Agent, AgentSessionStore? SessionStore) ResolveAgent(IServiceProvider services)
    {
        AIAgent agent = this._agent ??
            services.GetRequiredKeyedService<AIAgent>(this._registrationKey);
        AgentSessionStore? sessionStore =
            services.GetKeyedService<AgentSessionStore>(this._registrationKey);
        return (agent, sessionStore);
    }
}
