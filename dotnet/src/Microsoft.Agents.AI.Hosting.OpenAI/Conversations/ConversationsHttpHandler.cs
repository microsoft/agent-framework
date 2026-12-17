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
    private readonly IAgentConversationIndex? _conversationIndex;
    private readonly bool _storageAlreadyScoped;
    private readonly bool _indexAlreadyScoped;

    /// <summary>
    /// Initializes a new instance of the <see cref="ConversationsHttpHandler"/> class.
    /// </summary>
    /// <param name="storage">The conversation storage service.</param>
    /// <param name="conversationIndex">Optional conversation index service.</param>
    public ConversationsHttpHandler(IConversationStorage storage, IAgentConversationIndex? conversationIndex)
    {
        this._storage = storage ?? throw new ArgumentNullException(nameof(storage));
        this._conversationIndex = conversationIndex;
        this._storageAlreadyScoped = storage is IsolationKeyScopedConversationStorage;
        this._indexAlreadyScoped = conversationIndex is IsolationKeyScopedAgentConversationIndex;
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

        // Return empty list if conversation index is not registered
        if (this._conversationIndex == null)
        {
            return Results.Ok(new ListResponse<Conversation>
            {
                Data = [],
                HasMore = false
            });
        }

        var conversationIdsResponse = await this._conversationIndex.GetConversationIdsAsync(agent_id, cancellationToken).ConfigureAwait(false);

        // Fetch full conversation objects for this caller only
        var conversations = new List<Conversation>();
        foreach (var rawConversationId in conversationIdsResponse.Data)
        {
            string conversationId;
            if (!this._indexAlreadyScoped && isolationKey is not null)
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
            await this._storage.AddItemsAsync(this.ScopeStorageId(created.Id, isolationKey), itemsToAdd, cancellationToken).ConfigureAwait(false);
        }

        // Add to conversation index if available and agent_id is provided in metadata
        if (this._conversationIndex != null && created.Metadata.TryGetValue("agent_id", out var agentId) && !string.IsNullOrEmpty(agentId))
        {
            await this._conversationIndex.AddConversationAsync(agentId, this.ScopeIndexId(created.Id, isolationKey), cancellationToken).ConfigureAwait(false);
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

        var deleted = await this._storage.DeleteConversationAsync(this.ScopeStorageId(conversationId, isolationKey), cancellationToken).ConfigureAwait(false);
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
        if (this._conversationIndex != null && conversation?.Metadata.TryGetValue("agent_id", out var agentId) == true && !string.IsNullOrEmpty(agentId))
        {
            await this._conversationIndex.RemoveConversationAsync(agentId, this.ScopeIndexId(conversationId, isolationKey), cancellationToken).ConfigureAwait(false);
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
        await this._storage.AddItemsAsync(this.ScopeStorageId(conversationId, isolationKey), createdItems, cancellationToken).ConfigureAwait(false);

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

        var result = await this._storage.ListItemsAsync(this.ScopeStorageId(conversationId, isolationKey), limit, ParseOrder(order), after, cancellationToken).ConfigureAwait(false);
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

        var item = await this._storage.GetItemAsync(this.ScopeStorageId(conversationId, isolationKey), itemId, cancellationToken).ConfigureAwait(false);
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

        var deleted = await this._storage.DeleteItemAsync(this.ScopeStorageId(conversationId, isolationKey), itemId, cancellationToken).ConfigureAwait(false);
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

    private string ScopeStorageId(string conversationId, string? isolationKey)
        => this._storageAlreadyScoped || isolationKey is null
            ? conversationId
            : IsolationKeyResolver.ScopeId(conversationId, isolationKey);

    private string ScopeIndexId(string conversationId, string? isolationKey)
        => this._indexAlreadyScoped || isolationKey is null
            ? conversationId
            : IsolationKeyResolver.ScopeId(conversationId, isolationKey);

    private async Task<Conversation> CreateConversationCoreAsync(Conversation conversation, string? isolationKey, CancellationToken cancellationToken)
    {
        Conversation toStore = this._storageAlreadyScoped || isolationKey is null
            ? conversation
            : conversation with { Id = IsolationKeyResolver.ScopeId(conversation.Id, isolationKey) };

        Conversation created = await this._storage.CreateConversationAsync(toStore, cancellationToken).ConfigureAwait(false);

        return this._storageAlreadyScoped || isolationKey is null
            ? created
            : created with { Id = IsolationKeyResolver.UnscopeId(created.Id, isolationKey) };
    }

    private async Task<Conversation?> GetConversationCoreAsync(string conversationId, string? isolationKey, CancellationToken cancellationToken)
    {
        Conversation? conversation = await this._storage.GetConversationAsync(
            this.ScopeStorageId(conversationId, isolationKey),
            cancellationToken).ConfigureAwait(false);

        return conversation is null || this._storageAlreadyScoped || isolationKey is null
            ? conversation
            : conversation with { Id = IsolationKeyResolver.UnscopeId(conversation.Id, isolationKey) };
    }

    private async Task<Conversation?> UpdateConversationCoreAsync(Conversation conversation, string? isolationKey, CancellationToken cancellationToken)
    {
        Conversation toStore = this._storageAlreadyScoped || isolationKey is null
            ? conversation
            : conversation with { Id = IsolationKeyResolver.ScopeId(conversation.Id, isolationKey) };

        Conversation? updated = await this._storage.UpdateConversationAsync(toStore, cancellationToken).ConfigureAwait(false);

        return updated is null || this._storageAlreadyScoped || isolationKey is null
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
