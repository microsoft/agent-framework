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

    public AIAgentResponseExecutor(
        AIAgent agent,
        string registrationKey,
        IServiceScopeFactory scopeFactory,
        OpenAIResponsesMapOptions? mapOptions = null)
    {
        ArgumentNullException.ThrowIfNull(agent);
        ArgumentException.ThrowIfNullOrEmpty(registrationKey);
        ArgumentNullException.ThrowIfNull(scopeFactory);

        this._agent = agent;
        this._registrationKey = registrationKey;
        this._scopeFactory = scopeFactory;
        this._mapOptions = mapOptions ?? new OpenAIResponsesMapOptions();
    }

    public AIAgentResponseExecutor(
        string registrationKey,
        IServiceScopeFactory scopeFactory,
        OpenAIResponsesMapOptions? mapOptions = null)
    {
        ArgumentException.ThrowIfNullOrEmpty(registrationKey);
        ArgumentNullException.ThrowIfNull(scopeFactory);

        this._registrationKey = registrationKey;
        this._scopeFactory = scopeFactory;
        this._mapOptions = mapOptions ?? new OpenAIResponsesMapOptions();
    }

    public async ValueTask<ResponseError?> ValidateRequestAsync(
        CreateResponse request,
        ResolvedIsolationKey isolationKey = default,
        CancellationToken cancellationToken = default)
    {
        AsyncServiceScope scope = this._scopeFactory.CreateAsyncScope();
        await using (scope.ConfigureAwait(false))
        {
            IServiceProvider services = scope.ServiceProvider;
            (AIAgent agent, AgentSessionStore? sessionStore) = this.ResolveAgent(services);
            ResponseError? sessionError =
                AgentResponseExecution.ValidateSessionRequirements(request, sessionStore is not null);
            return sessionError
                ?? this.ValidateRunOptions(request)
                ?? await AgentResponseExecution.ValidatePendingApprovalResponsesAsync(
                    agent,
                    async ct =>
                    {
                        if (sessionStore is null)
                        {
                            return null;
                        }

                        AgentSessionStore scopedStore = isolationKey.IsResolved
                            ? IsolationKeyScopedAgentSessionStoreFactory
                                .CreateForDeferredProvider(services, this._registrationKey, isolationKey.HasProvider)
                                .CreateStore(sessionStore, isolationKey.Key)
                            : await IsolationKeyScopedAgentSessionStoreFactory
                                .Create(services, this._registrationKey)
                                .CreateStoreAsync(sessionStore, new IsolationKeyContext(services: services), ct)
                                .ConfigureAwait(false);
                        return new ResponseSessionStorage(scopedStore, this._registrationKey);
                    },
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
            IServiceProvider services = scope.ServiceProvider;
            (AIAgent agent, AgentSessionStore? sessionStore) = this.ResolveAgent(services);

            // Background work detaches from the originating HTTP request, so the run's store uses the
            // immutable isolation key captured before detaching without resolving providers in this scope.
            ResponseSessionStorage? sessionStorage = sessionStore is null
                ? null
                : new ResponseSessionStorage(
                    IsolationKeyScopedAgentSessionStoreFactory
                        .CreateForDeferredProvider(services, this._registrationKey, context.HasIsolationKeyProvider || context.IsolationKey is not null)
                        .CreateStore(sessionStore, context.IsolationKey),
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
