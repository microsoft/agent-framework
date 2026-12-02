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

namespace Microsoft.Agents.AI.Hosting.OpenAI.Conversations;

/// <summary>
/// Handles route requests for OpenAI Conversations API endpoints.
/// </summary>
internal sealed class ConversationsHttpHandler
{
    private readonly IConversationStorage _storage;
    private readonly IAgentConversationIndex? _conversationIndex;
    private readonly IsolationKeyResolver _isolationKeyResolver;

    /// <summary>
    /// Initializes a new instance of the <see cref="ConversationsHttpHandler"/> class.
    /// </summary>
    /// <param name="storage">The conversation storage service.</param>
    /// <param name="conversationIndex">Optional conversation index service.</param>
    /// <param name="isolationKeyResolver">The resolver used to scope operations to the calling principal.</param>
    public ConversationsHttpHandler(
        IConversationStorage storage,
        IAgentConversationIndex? conversationIndex,
        IsolationKeyResolver isolationKeyResolver)
    {
        this._storage = storage ?? throw new ArgumentNullException(nameof(storage));
        this._conversationIndex = conversationIndex;
        this._isolationKeyResolver = isolationKeyResolver ?? throw new ArgumentNullException(nameof(isolationKeyResolver));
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

        var (storage, conversationIndex) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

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

        // Fetch full conversation objects
        var conversations = new List<Conversation>();
        foreach (var conversationId in conversationIdsResponse.Data)
        {
            var conversation = await storage.GetConversationAsync(conversationId, cancellationToken).ConfigureAwait(false);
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
        var (storage, conversationIndex) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        Dictionary<string, string> metadata = request.Metadata ?? [];
        var idGenerator = new IdGenerator(responseId: null, conversationId: null);
        var conversation = new Conversation
        {
            Id = idGenerator.ConversationId,
            CreatedAt = DateTimeOffset.UtcNow.ToUnixTimeSeconds(),
            Metadata = metadata
        };

        var created = await storage.CreateConversationAsync(conversation, cancellationToken).ConfigureAwait(false);

        // Add initial items if provided
        if (request.Items is { Count: > 0 })
        {
            List<ItemResource> itemsToAdd = [.. request.Items.Select(itemParam => itemParam.ToItemResource(idGenerator))];
            await storage.AddItemsAsync(created.Id, itemsToAdd, cancellationToken).ConfigureAwait(false);
        }

        // Add to conversation index if available and agent_id is provided in metadata
        if (conversationIndex != null && created.Metadata.TryGetValue("agent_id", out var agentId) && !string.IsNullOrEmpty(agentId))
        {
            await conversationIndex.AddConversationAsync(agentId, created.Id, cancellationToken).ConfigureAwait(false);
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
        var (storage, _) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var conversation = await storage.GetConversationAsync(conversationId, cancellationToken).ConfigureAwait(false);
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
        var (storage, _) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var existing = await storage.GetConversationAsync(conversationId, cancellationToken).ConfigureAwait(false);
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

        var result = await storage.UpdateConversationAsync(updated, cancellationToken).ConfigureAwait(false);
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
        var (storage, conversationIndex) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        // Get conversation first to retrieve agent_id for index removal
        var conversation = await storage.GetConversationAsync(conversationId, cancellationToken).ConfigureAwait(false);

        var deleted = await storage.DeleteConversationAsync(conversationId, cancellationToken).ConfigureAwait(false);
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
        if (conversationIndex != null && conversation?.Metadata.TryGetValue("agent_id", out var agentId) == true && !string.IsNullOrEmpty(agentId))
        {
            await conversationIndex.RemoveConversationAsync(agentId, conversationId, cancellationToken).ConfigureAwait(false);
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
        var (storage, _) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var conversation = await storage.GetConversationAsync(conversationId, cancellationToken).ConfigureAwait(false);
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
        await storage.AddItemsAsync(conversationId, createdItems, cancellationToken).ConfigureAwait(false);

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

        var (storage, _) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var conversation = await storage.GetConversationAsync(conversationId, cancellationToken).ConfigureAwait(false);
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

        var result = await storage.ListItemsAsync(conversationId, limit, ParseOrder(order), after, cancellationToken).ConfigureAwait(false);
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
        var (storage, _) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var item = await storage.GetItemAsync(conversationId, itemId, cancellationToken).ConfigureAwait(false);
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
        var (storage, _) = await this.GetScopedServicesAsync(httpContext, cancellationToken).ConfigureAwait(false);

        var deleted = await storage.DeleteItemAsync(conversationId, itemId, cancellationToken).ConfigureAwait(false);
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

    private async ValueTask<(IConversationStorage Storage, IAgentConversationIndex? ConversationIndex)> GetScopedServicesAsync(
        HttpContext httpContext,
        CancellationToken cancellationToken)
    {
        // Resolve the isolation key once from the active HttpContext so storage and index operations
        // avoid ambient context lookups and do not invoke the provider repeatedly within the same request.
        var isolationContext = new AgentIsolationContext(httpContext.User, httpContext.RequestServices, rawRepresentation: httpContext);
        string? isolationKey = await this._isolationKeyResolver.GetKeyAsync(isolationContext, cancellationToken).ConfigureAwait(false);
        if (isolationKey is null)
        {
            return (this._storage, this._conversationIndex);
        }

        IsolationKeyResolver resolvedKey = IsolationKeyResolver.ForResolvedKey(isolationKey);
        IConversationStorage scopedStorage = this._storage is IsolationKeyScopedConversationStorage
            ? this._storage
            : new IsolationKeyScopedConversationStorage(this._storage, resolvedKey);
        IAgentConversationIndex? scopedIndex = this._conversationIndex is null or IsolationKeyScopedAgentConversationIndex
            ? this._conversationIndex
            : new IsolationKeyScopedAgentConversationIndex(this._conversationIndex, resolvedKey);

        return (scopedStorage, scopedIndex);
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
