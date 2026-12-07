// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.AgentServer.Responses;
using Microsoft.AspNetCore.Builder;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using OpenAI.Responses;

#pragma warning disable OPENAI001 // Experimental Responses API surfaces

namespace Microsoft.Agents.AI.Foundry.Hosting.Responses.UnitTests;

/// <summary>
/// In-memory <see cref="ResponsesProvider"/> for unit tests that host a local <c>TestServer</c>
/// without testing on-disk <c>FileResponsesProvider</c> persistence.
/// </summary>
internal sealed class TestResponsesProvider : ResponsesProvider
{
    private readonly ConcurrentDictionary<string, ResponseResult> _responses = new();
    private readonly ConcurrentDictionary<string, IReadOnlyList<ResponseItem>> _inputItems = new();

    /// <summary>
    /// Configures a local <see cref="WebApplicationBuilder"/> test host to persist responses in memory
    /// and ignore process-wide <c>FOUNDRY_HOSTING_ENVIRONMENT</c> mutations from concurrent tests.
    /// </summary>
    internal static void ConfigureIsolatedLocalHost(WebApplicationBuilder builder)
    {
        // Override any process-wide FOUNDRY_HOSTING_ENVIRONMENT set by concurrent tests so
        // HostedProtocolCompatibilityFilter treats this host as local, and register an in-memory
        // ResponsesProvider before AddFoundryResponses so FileResponsesProvider never writes to or
        // cleans up *.json.tmp files in the shared ~/.agentserver/responses/partitions-v1/anonymous
        // directory while other test hosts run in parallel.
        builder.Configuration.AddInMemoryCollection(
            new Dictionary<string, string?>
            {
                [ServiceCollectionExtensions.FoundryHostingEnvironmentKey] = null,
            });
        builder.Services.AddSingleton<ResponsesProvider>(new TestResponsesProvider());
    }

    public override Task CreateResponseAsync(
        CreateResponsePersistRequest request,
        PlatformContext context,
        CancellationToken cancellationToken = default)
    {
        this._responses[request.Response.Id] = request.Response;
        this._inputItems[request.Response.Id] = request.InputItems.ToList();
        return Task.CompletedTask;
    }

    public override Task<ResponseResult> GetResponseAsync(
        string responseId,
        PlatformContext context,
        CancellationToken cancellationToken = default)
    {
        if (!this._responses.TryGetValue(responseId, out ResponseResult? response))
        {
            throw new ResourceNotFoundException($"Response '{responseId}' not found.");
        }

        return Task.FromResult(response);
    }

    public override Task UpdateResponseAsync(
        ResponseResult response,
        PlatformContext context,
        CancellationToken cancellationToken = default)
    {
        if (!this._responses.ContainsKey(response.Id))
        {
            throw new ResourceNotFoundException($"Response '{response.Id}' not found.");
        }

        this._responses[response.Id] = response;
        return Task.CompletedTask;
    }

    public override Task DeleteResponseAsync(
        string responseId,
        PlatformContext context,
        CancellationToken cancellationToken = default)
    {
        if (!this._responses.TryRemove(responseId, out _))
        {
            throw new ResourceNotFoundException($"Response '{responseId}' not found.");
        }

        this._inputItems.TryRemove(responseId, out _);
        return Task.CompletedTask;
    }

    public override Task<ResponseItemCollectionPage> GetInputItemsAsync(
        string responseId,
        PlatformContext context,
        int limit = 20,
        bool ascending = false,
        string? after = null,
        string? before = null,
        CancellationToken cancellationToken = default)
    {
        if (!this._inputItems.TryGetValue(responseId, out IReadOnlyList<ResponseItem>? items))
        {
            throw new ResourceNotFoundException($"Response '{responseId}' not found.");
        }

        var page = new ResponseItemCollectionPage();
        foreach (ResponseItem item in items)
        {
            page.Data.Add(item);
        }

        return Task.FromResult(page);
    }

    public override Task<IEnumerable<ResponseItem?>> GetItemsAsync(
        IEnumerable<string> itemIds,
        PlatformContext context,
        CancellationToken cancellationToken = default)
        => Task.FromResult(itemIds.Select(static _ => (ResponseItem?)null));

    public override Task<IEnumerable<string>> GetHistoryItemIdsAsync(
        string? previousResponseId,
        string? conversationId,
        int limit,
        PlatformContext context,
        CancellationToken cancellationToken = default)
        => Task.FromResult<IEnumerable<string>>([]);
}
