// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Hosting.OpenAI.Conversations.Models;
using Microsoft.Agents.AI.Hosting.OpenAI.Models;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.DependencyInjection;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Conversations;

/// <summary>
/// Handles route requests for OpenAI Conversations API endpoints.
/// </summary>
internal sealed class ConversationsHttpHandler
{
    private readonly IConversationStorage _storage;
    private readonly IConversationStorage _unwrappedStorage;
    private readonly IAgentConversationIndex? _conversationIndex;
    private readonly IAgentConversationIndex? _unwrappedIndex;

    /// <summary>
    /// Initializes a new instance of the <see cref="ConversationsHttpHandler"/> class.
    /// </summary>
    /// <param name="storage">The conversation storage service.</param>
    /// <param name="conversationIndex">Optional conversation index service.</param>
    public ConversationsHttpHandler(IConversationStorage storage, IAgentConversationIndex? conversationIndex)
    {
        this._storage = storage ?? throw new ArgumentNullException(nameof(storage));
        this._conversationIndex = conversationIndex;

        // Unwrap any pre-wrapped internal scoping decorators so HTTP requests apply the caller's
        // explicit IsolationKeyContext directly rather than letting decorators fall back to Empty context.
        IConversationStorage unwrappedStorage = storage;
        while (unwrappedStorage is IsolationKeyScopedConversationStorage scopedStorage)
        {
            unwrappedStorage = scopedStorage.InnerStorage;
        }

        this._unwrappedStorage = unwrappedStorage;

        IAgentConversationIndex? unwrappedIndex = conversationIndex;
        while (unwrappedIndex is IsolationKeyScopedAgentConversationIndex scopedIndex)
        {
            unwrappedIndex = scopedIndex.InnerIndex;
        }

        this._unwrappedIndex = unwrappedIndex;
    }

    /// <summary>
    /// Lists conversations by agent ID.
    /// </summary>
    public async Task<IResult> ListConversationsByAgentAsync(
        HttpContext httpContext,
        [FromQuery] string? agent_id,
        CancellationToken cancellationToken)
    {
        if (string.IsNullOrEmpty(agent_id))
        {
            return Results.BadRequest(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = "agent_id query parameter is required.",
                    Type = "invalid_request_error"
                }
            });
        }

        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);
        IAgentConversationIndex? conversationIndex = this.GetIndex(isolationKey);

        // Return empty list if conversation index is not registered
        if (conversationIndex == null)
        {
            return Results.Ok(new ListResponse<Conversation>
            {
                Data = [],
                HasMore = false
            });
        }

        var conversationIdsResponse = await conversationIndex.GetConversationIdsAsync(agent_id, cancellationToken).ConfigureAwait(false);

        // Fetch full conversation objects for this caller only
        var conversations = new List<Conversation>();
        foreach (var rawConversationId in conversationIdsResponse.Data)
        {
            string conversationId;
            if (isolationKey is not null)
            {
                if (!IsolationKeyResolver.IsInScope(rawConversationId, isolationKey))
                {
                    continue;
                }

                conversationId = IsolationKeyResolver.UnscopeId(rawConversationId, isolationKey);
            }
            else
            {
                conversationId = rawConversationId;
            }

            var conversation = await this.GetConversationCoreAsync(conversationId, isolationKey, cancellationToken).ConfigureAwait(false);
            if (conversation is not null)
            {
                conversations.Add(conversation);
            }
        }

        return Results.Ok(new ListResponse<Conversation>
        {
            Data = conversations,
            HasMore = false
        });
    }

    /// <summary>
    /// Creates a new conversation.
    /// </summary>
    public async Task<IResult> CreateConversationAsync(
        HttpContext httpContext,
        [FromBody] CreateConversationRequest request,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        Dictionary<string, string> metadata = request.Metadata ?? [];
        var idGenerator = new IdGenerator(responseId: null, conversationId: null);
        var conversation = new Conversation
        {
            Id = idGenerator.ConversationId,
            CreatedAt = DateTimeOffset.UtcNow.ToUnixTimeSeconds(),
            Metadata = metadata
        };

        var created = await this.CreateConversationCoreAsync(conversation, isolationKey, cancellationToken).ConfigureAwait(false);

        // Add initial items if provided
        if (request.Items is { Count: > 0 })
        {
            List<ItemResource> itemsToAdd = [.. request.Items.Select(itemParam => itemParam.ToItemResource(idGenerator))];
            await this.GetStorage(isolationKey).AddItemsAsync(IsolationKeyResolver.ScopeId(created.Id, isolationKey), itemsToAdd, cancellationToken).ConfigureAwait(false);
        }

        // Add to conversation index if available and agent_id is provided in metadata
        IAgentConversationIndex? conversationIndex = this.GetIndex(isolationKey);
        if (conversationIndex != null && created.Metadata.TryGetValue("agent_id", out var agentId) && !string.IsNullOrEmpty(agentId))
        {
            await conversationIndex.AddConversationAsync(agentId, IsolationKeyResolver.ScopeId(created.Id, isolationKey), cancellationToken).ConfigureAwait(false);
        }

        return Results.Ok(created);
    }

    /// <summary>
    /// Retrieves a conversation by ID.
    /// </summary>
    public async Task<IResult> GetConversationAsync(
        HttpContext httpContext,
        string conversationId,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var conversation = await this.GetConversationCoreAsync(conversationId, isolationKey, cancellationToken).ConfigureAwait(false);
        return conversation is not null
            ? Results.Ok(conversation)
            : Results.NotFound(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = $"Conversation '{conversationId}' not found.",
                    Type = "invalid_request_error"
                }
            });
    }

    /// <summary>
    /// Updates a conversation's metadata.
    /// </summary>
    public async Task<IResult> UpdateConversationAsync(
        HttpContext httpContext,
        string conversationId,
        [FromBody] UpdateConversationRequest request,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var existing = await this.GetConversationCoreAsync(conversationId, isolationKey, cancellationToken).ConfigureAwait(false);
        if (existing is null)
        {
            return Results.NotFound(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = $"Conversation '{conversationId}' not found.",
                    Type = "invalid_request_error"
                }
            });
        }

        var updated = existing with
        {
            Metadata = request.Metadata
        };

        var result = await this.UpdateConversationCoreAsync(updated, isolationKey, cancellationToken).ConfigureAwait(false);
        return Results.Ok(result);
    }

    /// <summary>
    /// Deletes a conversation and all its messages.
    /// </summary>
    public async Task<IResult> DeleteConversationAsync(
        HttpContext httpContext,
        string conversationId,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        // Get conversation first to retrieve agent_id for index removal
        var conversation = await this.GetConversationCoreAsync(conversationId, isolationKey, cancellationToken).ConfigureAwait(false);

        var deleted = await this.GetStorage(isolationKey).DeleteConversationAsync(IsolationKeyResolver.ScopeId(conversationId, isolationKey), cancellationToken).ConfigureAwait(false);
        if (!deleted)
        {
            return Results.NotFound(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = $"Conversation '{conversationId}' not found.",
                    Type = "invalid_request_error"
                }
            });
        }

        // Remove from conversation index if available and agent_id was present in metadata
        IAgentConversationIndex? conversationIndex = this.GetIndex(isolationKey);
        if (conversationIndex != null && conversation?.Metadata.TryGetValue("agent_id", out var agentId) == true && !string.IsNullOrEmpty(agentId))
        {
            await conversationIndex.RemoveConversationAsync(agentId, IsolationKeyResolver.ScopeId(conversationId, isolationKey), cancellationToken).ConfigureAwait(false);
        }

        return Results.Ok(new DeleteResponse
        {
            Id = conversationId,
            Object = "conversation.deleted",
            Deleted = true
        });
    }

    /// <summary>
    /// Adds items to a conversation.
    /// </summary>
    public async Task<IResult> CreateItemsAsync(
        HttpContext httpContext,
        string conversationId,
        [FromBody] CreateItemsRequest request,
        [FromQuery] string[]? include,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var conversation = await this.GetConversationCoreAsync(conversationId, isolationKey, cancellationToken).ConfigureAwait(false);
        if (conversation is null)
        {
            return Results.NotFound(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = $"Conversation '{conversationId}' not found.",
                    Type = "invalid_request_error"
                }
            });
        }

        var idGenerator = new IdGenerator(responseId: null, conversationId: conversationId);
        List<ItemResource> createdItems = [.. request.Items.Select(itemParam => itemParam.ToItemResource(idGenerator))];
        await this.GetStorage(isolationKey).AddItemsAsync(IsolationKeyResolver.ScopeId(conversationId, isolationKey), createdItems, cancellationToken).ConfigureAwait(false);

        return Results.Ok(new ListResponse<ItemResource>
        {
            Data = createdItems,
            FirstId = createdItems.Count > 0 ? createdItems[0].Id : null,
            LastId = createdItems.Count > 0 ? createdItems[^1].Id : null,
            HasMore = false
        });
    }

    /// <summary>
    /// Lists items in a conversation.
    /// </summary>
    public async Task<IResult> ListItemsAsync(
        HttpContext httpContext,
        string conversationId,
        [FromQuery] int? limit,
        [FromQuery] string? order,
        [FromQuery] string? after,
        [FromQuery] string[]? include,
        CancellationToken cancellationToken)
    {
        // Validate limit parameter
        if (limit is < 1)
        {
            return Results.BadRequest(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = "Invalid value for 'limit': must be a positive integer.",
                    Type = "invalid_request_error",
                    Code = "invalid_value"
                }
            });
        }

        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var conversation = await this.GetConversationCoreAsync(conversationId, isolationKey, cancellationToken).ConfigureAwait(false);
        if (conversation is null)
        {
            return Results.NotFound(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = $"Conversation '{conversationId}' not found.",
                    Type = "invalid_request_error"
                }
            });
        }

        var result = await this.GetStorage(isolationKey).ListItemsAsync(IsolationKeyResolver.ScopeId(conversationId, isolationKey), limit, ParseOrder(order), after, cancellationToken).ConfigureAwait(false);
        return Results.Ok(result);
    }

    /// <summary>
    /// Retrieves a specific item.
    /// </summary>
    public async Task<IResult> GetItemAsync(
        HttpContext httpContext,
        string conversationId,
        string itemId,
        [FromQuery] string[]? include,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var item = await this.GetStorage(isolationKey).GetItemAsync(IsolationKeyResolver.ScopeId(conversationId, isolationKey), itemId, cancellationToken).ConfigureAwait(false);
        return item is not null
            ? Results.Ok(item)
            : Results.NotFound(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = $"Item '{itemId}' not found in conversation '{conversationId}'.",
                    Type = "invalid_request_error"
                }
            });
    }

    /// <summary>
    /// Deletes a specific item.
    /// </summary>
    public async Task<IResult> DeleteItemAsync(
        HttpContext httpContext,
        string conversationId,
        string itemId,
        CancellationToken cancellationToken)
    {
        string? isolationKey = await ResolveIsolationKeyAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var deleted = await this.GetStorage(isolationKey).DeleteItemAsync(IsolationKeyResolver.ScopeId(conversationId, isolationKey), itemId, cancellationToken).ConfigureAwait(false);
        if (!deleted)
        {
            return Results.NotFound(new ErrorResponse
            {
                Error = new ErrorDetails
                {
                    Message = $"Item '{itemId}' not found in conversation '{conversationId}'.",
                    Type = "invalid_request_error"
                }
            });
        }

        return Results.Ok(new DeleteResponse
        {
            Id = itemId,
            Object = "conversation.item.deleted",
            Deleted = true
        });
    }

    private static async ValueTask<string?> ResolveIsolationKeyAsync(HttpContext httpContext, CancellationToken cancellationToken)
    {
        // Resolve the provider from RequestServices per request so scoped providers work consistently
        // with AG-UI and without ambient IHttpContextAccessor lookups.
        IsolationKeyProvider? provider = httpContext.RequestServices.GetService<IsolationKeyProvider>();
        if (provider is null)
        {
            return null;
        }

        var isolationContext = new IsolationKeyContext(
            user: httpContext.User,
            services: httpContext.RequestServices,
            rawRepresentation: httpContext);
        return await IsolationKeyResolver.ResolveStrictKeyAsync(provider, isolationContext, cancellationToken).ConfigureAwait(false);
    }

    private IConversationStorage GetStorage(string? isolationKey)
        => isolationKey is null ? this._storage : this._unwrappedStorage;

    private IAgentConversationIndex? GetIndex(string? isolationKey)
        => isolationKey is null ? this._conversationIndex : this._unwrappedIndex;

    private async Task<Conversation> CreateConversationCoreAsync(Conversation conversation, string? isolationKey, CancellationToken cancellationToken)
    {
        Conversation toStore = isolationKey is null
            ? conversation
            : conversation with { Id = IsolationKeyResolver.ScopeId(conversation.Id, isolationKey) };

        Conversation created = await this.GetStorage(isolationKey).CreateConversationAsync(toStore, cancellationToken).ConfigureAwait(false);

        return isolationKey is null
            ? created
            : created with { Id = IsolationKeyResolver.UnscopeId(created.Id, isolationKey) };
    }

    private async Task<Conversation?> GetConversationCoreAsync(string conversationId, string? isolationKey, CancellationToken cancellationToken)
    {
        Conversation? conversation = await this.GetStorage(isolationKey).GetConversationAsync(
            IsolationKeyResolver.ScopeId(conversationId, isolationKey),
            cancellationToken).ConfigureAwait(false);

        return conversation is null || isolationKey is null
            ? conversation
            : conversation with { Id = IsolationKeyResolver.UnscopeId(conversation.Id, isolationKey) };
    }

    private async Task<Conversation?> UpdateConversationCoreAsync(Conversation conversation, string? isolationKey, CancellationToken cancellationToken)
    {
        Conversation toStore = isolationKey is null
            ? conversation
            : conversation with { Id = IsolationKeyResolver.ScopeId(conversation.Id, isolationKey) };

        Conversation? updated = await this.GetStorage(isolationKey).UpdateConversationAsync(toStore, cancellationToken).ConfigureAwait(false);

        return updated is null || isolationKey is null
            ? updated
            : updated with { Id = IsolationKeyResolver.UnscopeId(updated.Id, isolationKey) };
    }

    private static SortOrder? ParseOrder(string? order)
    {
        if (order is null)
        {
            return null;
        }

        return string.Equals(order, "asc", StringComparison.OrdinalIgnoreCase) ? SortOrder.Ascending : SortOrder.Descending;
    }
}
