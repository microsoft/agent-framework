// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Text.Json;
using Azure.AI.Extensions.OpenAI;
using Microsoft.Extensions.AI;
using OpenAI.Responses;

#pragma warning disable OPENAI001, AAIP002, SCME0001

namespace Microsoft.Agents.AI.Foundry;

/// <summary>
/// Translates Microsoft Foundry <c>oauth_consent_request</c> response items and stream events into
/// typed <see cref="FoundryOAuthConsentRequestContent"/> items for both non-streaming and streaming
/// responses.
/// </summary>
internal static class FoundryOAuthConsentAdapter
{
    private const string OAuthConsentRequestItemType = "oauth_consent_request";
    private const string OAuthConsentRequestedEventType = "response.oauth_consent_requested";
    private const string OutputItemDoneEventType = "response.output_item.done";

    /// <summary>
    /// Validates that <paramref name="consentLink"/> is an absolute HTTPS URI with a valid host and
    /// no user info, whitespace, control characters, or backslashes.
    /// </summary>
    internal static bool IsValidConsentLink([NotNullWhen(true)] Uri? consentLink)
    {
        // Reject backslashes and control/whitespace characters on OriginalString because Uri normalizes
        // backslashes to forward slashes and may alter whitespace, which could cause the validated URI
        // to differ from the raw string consumers render or pass to browsers.
        if (consentLink?.IsAbsoluteUri != true
            || ContainsDisallowedCharacters(consentLink.OriginalString)
            || !string.Equals(consentLink.Scheme, Uri.UriSchemeHttps, StringComparison.OrdinalIgnoreCase)
            || !string.IsNullOrEmpty(consentLink.UserInfo)
            || consentLink.HostNameType == UriHostNameType.Unknown
            || string.IsNullOrEmpty(consentLink.Host))
        {
            return false;
        }

        return true;
    }

    /// <summary>
    /// Attempts to parse and validate a raw consent link string as an absolute HTTPS <see cref="Uri"/>.
    /// </summary>
    internal static bool TryParseValidConsentLink(string? rawLink, [NotNullWhen(true)] out Uri? consentLink)
    {
        consentLink = null;

        if (string.IsNullOrWhiteSpace(rawLink) || ContainsDisallowedCharacters(rawLink!))
        {
            return false;
        }

        if (!Uri.TryCreate(rawLink, UriKind.Absolute, out Uri? parsed) || !IsValidConsentLink(parsed))
        {
            return false;
        }

        consentLink = parsed;
        return true;
    }

    /// <summary>
    /// Adapts a non-streaming <see cref="ChatResponse"/> in place, replacing raw placeholder
    /// <see cref="AIContent"/> entries backed by Foundry <c>oauth_consent_request</c> response items
    /// with typed <see cref="FoundryOAuthConsentRequestContent"/> instances.
    /// </summary>
    internal static void AdaptResponse(ChatResponse response)
    {
        if (response.Messages is not { Count: > 0 })
        {
            return;
        }

        foreach (ChatMessage message in response.Messages)
        {
            if (message?.Contents is { Count: > 0 })
            {
                _ = AdaptContents(message.Contents, response.ResponseId, out _);
            }
        }
    }

    /// <summary>
    /// Replaces placeholder <see cref="AIContent"/> items backed by <c>oauth_consent_request</c>
    /// <see cref="ResponseItem"/> objects with <see cref="FoundryOAuthConsentRequestContent"/>.
    /// Invalid or non-HTTPS consent items are removed so untrusted links are never surfaced.
    /// </summary>
    /// <returns>
    /// <see langword="true"/> if at least one <c>oauth_consent_request</c> placeholder item was encountered
    /// (whether translated or dropped because its consent link was invalid); otherwise <see langword="false"/>.
    /// </returns>
    internal static bool AdaptContents(
        IList<AIContent> contents,
        string? fallbackResponseId,
        out FoundryOAuthConsentRequestContent? firstCreated)
    {
        bool foundConsentItem = false;
        firstCreated = null;

        for (int i = 0; i < contents.Count; i++)
        {
            AIContent? content = contents[i];

            // Only inspect plain base AIContent placeholders produced by OpenAIResponsesChatClient for
            // unrecognized ResponseItem instances. Skipping typed subclasses avoids reflection/JSON work
            // on normal text, reasoning, and tool content and prevents re-processing already-adapted items.
            if (content is null
                || content.GetType() != typeof(AIContent)
                || content.RawRepresentation is not ResponseItem item
                || !IsOAuthConsentRequestItem(item))
            {
                continue;
            }

            foundConsentItem = true;

            if (TryCreateContentFromResponseItem(item, fallbackResponseId, out FoundryOAuthConsentRequestContent? consentContent))
            {
                contents[i] = consentContent;
                firstCreated ??= consentContent;
            }
            else
            {
                // Drop placeholder entries whose consent_link is missing or fails HTTPS validation
                // so downstream raw-representation fallbacks cannot accidentally surface an unsafe link.
                contents.RemoveAt(i);
                i--;
            }
        }

        return foundConsentItem;
    }

    internal static bool IsOAuthConsentRequestItem([NotNullWhen(true)] ResponseItem? item)
    {
        if (item is null)
        {
            return false;
        }

        return item is OAuthConsentRequestResponseItem
            || string.Equals(item.Kind.ToString(), OAuthConsentRequestItemType, StringComparison.Ordinal);
    }

    internal static bool TryCreateContentFromResponseItem(
        ResponseItem item,
        string? fallbackResponseId,
        [NotNullWhen(true)] out FoundryOAuthConsentRequestContent? consentContent)
    {
        consentContent = null;

        if (item is OAuthConsentRequestResponseItem typedItem)
        {
            if (!IsValidConsentLink(typedItem.ConsentLink))
            {
                return false;
            }

            string? responseId = TryGetItemResponseId(typedItem) ?? NormalizeOptionalString(fallbackResponseId);
            consentContent = new FoundryOAuthConsentRequestContent(
                typedItem.ConsentLink,
                typedItem.Id,
                typedItem.ServerLabel,
                responseId)
            {
                RawRepresentation = typedItem,
            };

            return true;
        }

        // OpenAIResponsesChatClient calls the protocol CreateResponseAsync(BinaryContent, RequestOptions)
        // overload on non-streaming calls, bypassing ProjectResponsesClient's typed response normalization.
        // As a result, oauth_consent_request items arrive as internal unknown ResponseItem instances whose
        // fields live in their JSON payload. Serialize via IPersistableModel to avoid reflection (AOT-safe),
        // validate the consent link, and normalize RawRepresentation to the public SDK type.
        if (!TryWriteModelJson(item, out BinaryData? itemJson))
        {
            return false;
        }

        return TryParseConsentItemJson(itemJson, item, fallbackResponseId, out consentContent);
    }

    internal static bool TryCreateContentFromStreamEvent(
        StreamingResponseUpdate update,
        string? fallbackResponseId,
        [NotNullWhen(true)] out FoundryOAuthConsentRequestContent? consentContent)
    {
        consentContent = null;

        // Typed StreamingResponseOutputItemDoneUpdate instances expose their Item directly; check it
        // up front so ordinary completed messages and tool calls never pay for JSON serialization or
        // DOM parsing.
        if (update is StreamingResponseOutputItemDoneUpdate typedDoneUpdate)
        {
            return IsOAuthConsentRequestItem(typedDoneUpdate.Item)
                && TryCreateContentFromResponseItem(typedDoneUpdate.Item, fallbackResponseId, out consentContent);
        }

        string kind = update.Kind.ToString();
        bool isTopLevelConsentEvent = string.Equals(kind, OAuthConsentRequestedEventType, StringComparison.Ordinal);
        bool isUnknownOutputItemDone = string.Equals(kind, OutputItemDoneEventType, StringComparison.Ordinal);

        if (!isTopLevelConsentEvent && !isUnknownOutputItemDone)
        {
            return false;
        }

        if (!TryWriteModelJson(update, out BinaryData? eventJson)
            || !TryParseJsonObject(eventJson, out JsonDocument? document))
        {
            return false;
        }

        using (document)
        {
            JsonElement root = document.RootElement;
            string? outerResponseId = TryGetStringProperty(root, "response_id") ?? NormalizeOptionalString(fallbackResponseId);

            if (isUnknownOutputItemDone)
            {
                if (!root.TryGetProperty("item", out JsonElement itemElement)
                    || itemElement.ValueKind != JsonValueKind.Object
                    || !string.Equals(TryGetStringProperty(itemElement, "type"), OAuthConsentRequestItemType, StringComparison.Ordinal))
                {
                    return false;
                }

                return TryParseConsentJsonElement(
                    itemElement,
                    BinaryData.FromString(itemElement.GetRawText()),
                    rawFallback: update,
                    outerResponseId,
                    normalizeAsResponseItem: true,
                    out consentContent);
            }

            // Top-level response.oauth_consent_requested events carry fields directly on the event,
            // or occasionally nested inside an "item" object.
            if (root.TryGetProperty("item", out JsonElement nestedItem)
                && nestedItem.ValueKind == JsonValueKind.Object
                && TryGetStringProperty(nestedItem, "consent_link") is not null)
            {
                bool isTypedItem = string.Equals(
                    TryGetStringProperty(nestedItem, "type"),
                    OAuthConsentRequestItemType,
                    StringComparison.Ordinal);

                return TryParseConsentJsonElement(
                    nestedItem,
                    BinaryData.FromString(nestedItem.GetRawText()),
                    rawFallback: update,
                    outerResponseId,
                    normalizeAsResponseItem: isTypedItem,
                    out consentContent);
            }

            return TryParseConsentJsonElement(
                root,
                itemJson: null,
                rawFallback: update,
                outerResponseId,
                normalizeAsResponseItem: false,
                out consentContent);
        }
    }

    internal static bool TryParseJsonObject(BinaryData json, [NotNullWhen(true)] out JsonDocument? document)
    {
        try
        {
            JsonDocument parsed = JsonDocument.Parse(json);
            if (parsed.RootElement.ValueKind == JsonValueKind.Object)
            {
                document = parsed;
                return true;
            }

            parsed.Dispose();
        }
        catch (JsonException)
        {
            // Ignore malformed JSON payloads and treat them as non-matching.
        }

        document = null;
        return false;
    }

    private static bool TryParseConsentItemJson(
        BinaryData itemJson,
        ResponseItem rawItem,
        string? fallbackResponseId,
        [NotNullWhen(true)] out FoundryOAuthConsentRequestContent? consentContent)
    {
        consentContent = null;

        if (!TryParseJsonObject(itemJson, out JsonDocument? document))
        {
            return false;
        }

        using (document)
        {
            JsonElement root = document.RootElement;
            if (!string.Equals(TryGetStringProperty(root, "type"), OAuthConsentRequestItemType, StringComparison.Ordinal))
            {
                return false;
            }

            return TryParseConsentJsonElement(
                root,
                itemJson,
                rawFallback: rawItem,
                fallbackResponseId,
                normalizeAsResponseItem: true,
                out consentContent);
        }
    }

    private static bool TryParseConsentJsonElement(
        JsonElement element,
        BinaryData? itemJson,
        object rawFallback,
        string? fallbackResponseId,
        bool normalizeAsResponseItem,
        [NotNullWhen(true)] out FoundryOAuthConsentRequestContent? consentContent)
    {
        consentContent = null;

        string? rawLink = TryGetStringProperty(element, "consent_link");
        if (!TryParseValidConsentLink(rawLink, out Uri? consentLink))
        {
            return false;
        }

        string? requestId = TryGetStringProperty(element, "id");
        string? serverLabel = TryGetStringProperty(element, "server_label");
        string? responseId = TryGetStringProperty(element, "response_id") ?? NormalizeOptionalString(fallbackResponseId);

        object rawRepresentation = normalizeAsResponseItem && itemJson is not null
            ? TryNormalizeToOAuthConsentItem(itemJson, rawFallback)
            : rawFallback;

        consentContent = new FoundryOAuthConsentRequestContent(
            consentLink,
            requestId,
            serverLabel,
            responseId)
        {
            RawRepresentation = rawRepresentation,
        };

        return true;
    }

    private static object TryNormalizeToOAuthConsentItem(BinaryData itemJson, object fallback)
    {
        try
        {
            return ModelReaderWriter.Read<OAuthConsentRequestResponseItem>(
                itemJson,
                ModelReaderWriterOptions.Json,
                AzureAIExtensionsOpenAIContext.Default) ?? fallback;
        }
        catch (Exception ex) when (ex is JsonException or FormatException or InvalidOperationException or UriFormatException)
        {
            return fallback;
        }
    }

    private static bool TryWriteModelJson<TModel>(TModel model, [NotNullWhen(true)] out BinaryData? json)
        where TModel : IPersistableModel<TModel>
    {
        try
        {
            json = model.Write(ModelReaderWriterOptions.Json);
            return true;
        }
        catch (Exception ex) when (ex is FormatException or InvalidOperationException or NotSupportedException)
        {
            json = null;
            return false;
        }
    }

    private static string? TryGetItemResponseId(ResponseItem item)
    {
        try
        {
            return NormalizeOptionalString(item.ResponseId);
        }
        catch (Exception ex) when (ex is FormatException or InvalidOperationException or KeyNotFoundException)
        {
            return null;
        }
    }

    private static string? TryGetStringProperty(JsonElement element, string propertyName)
    {
        if (element.TryGetProperty(propertyName, out JsonElement property)
            && property.ValueKind == JsonValueKind.String)
        {
            return NormalizeOptionalString(property.GetString());
        }

        return null;
    }

    private static string? NormalizeOptionalString(string? value) =>
        string.IsNullOrWhiteSpace(value) ? null : value;

    private static bool ContainsDisallowedCharacters(string value)
    {
        foreach (char character in value)
        {
            if (char.IsWhiteSpace(character) || char.IsControl(character) || character == '\\')
            {
                return true;
            }
        }

        return false;
    }
}

/// <summary>
/// Per-stream state machine that adapts streaming <see cref="ChatResponseUpdate"/> chunks from
/// <see cref="FoundryChatClient"/> into typed <see cref="FoundryOAuthConsentRequestContent"/> items
/// while preventing duplicates across paired <c>response.output_item.added</c> and
/// <c>response.output_item.done</c> events.
/// </summary>
internal sealed class FoundryOAuthConsentStreamAdapter
{
    private string? _lastResponseId;
    private string? _lastConversationId;
    private string? _lastModelId;
    private DateTimeOffset? _lastCreatedAt;
    private List<PendingAddedConsent>? _pendingAdded;

    /// <summary>
    /// Flushes any pending <c>response.output_item.added</c> consent items before a terminal response
    /// lifecycle update when the service omitted a matching <c>response.output_item.done</c> event.
    /// </summary>
    internal bool TryTakePendingBeforeTerminal(
        ChatResponseUpdate chunk,
        [NotNullWhen(true)] out List<ChatResponseUpdate>? pendingUpdates)
    {
        if (this._pendingAdded is not { Count: > 0 }
            || chunk.RawRepresentation is not (StreamingResponseCompletedUpdate
                or StreamingResponseIncompleteUpdate
                or StreamingResponseFailedUpdate))
        {
            pendingUpdates = null;
            return false;
        }

        this.TrackChunkMetadata(chunk);
        pendingUpdates = this.DrainPendingUpdates();
        return true;
    }

    /// <summary>
    /// Adapts a single streaming <see cref="ChatResponseUpdate"/> in place.
    /// </summary>
    internal void AdaptChunk(ChatResponseUpdate chunk)
    {
        this.TrackChunkMetadata(chunk);
        string? effectiveResponseId = !string.IsNullOrWhiteSpace(chunk.ResponseId)
            ? chunk.ResponseId
            : this._lastResponseId;

        if (chunk.RawRepresentation is StreamingResponseOutputItemAddedUpdate addedUpdate)
        {
            // Foundry typically emits output_item.added followed by output_item.done for the same
            // oauth_consent_request item. Record added items as pending rather than emitting immediately
            // so paired streams produce exactly one consent content on output_item.done (matching MEAI's
            // behavior for MCP approval and tool call items), while added-only streams still flush before
            // the terminal event or stream end.
            if (FoundryOAuthConsentAdapter.IsOAuthConsentRequestItem(addedUpdate.Item)
                && FoundryOAuthConsentAdapter.TryCreateContentFromResponseItem(
                    addedUpdate.Item,
                    effectiveResponseId,
                    out FoundryOAuthConsentRequestContent? addedConsent))
            {
                this._pendingAdded ??= new List<PendingAddedConsent>(1);
                this._pendingAdded.Add(new PendingAddedConsent(
                    addedUpdate.OutputIndex,
                    addedConsent.RequestId,
                    addedUpdate,
                    addedConsent));
            }

            return;
        }

        if (chunk.RawRepresentation is StreamingResponseOutputItemDoneUpdate doneUpdate)
        {
            // Ordinary completed non-consent items (messages, tool calls, etc.) do not carry OAuth
            // consent requests; exit immediately so they never fall through to the JSON fallback.
            if (!FoundryOAuthConsentAdapter.IsOAuthConsentRequestItem(doneUpdate.Item))
            {
                return;
            }

            this.RemoveMatchingPending(doneUpdate.OutputIndex, doneUpdate.Item.Id);

            FoundryOAuthConsentRequestContent? createdFromPlaceholder = null;
            bool adaptedPlaceholder = chunk.Contents is { Count: > 0 }
                && FoundryOAuthConsentAdapter.AdaptContents(
                    chunk.Contents,
                    effectiveResponseId,
                    out createdFromPlaceholder);

            if (adaptedPlaceholder)
            {
                if (createdFromPlaceholder is not null)
                {
                    this.ApplyConsentChunkMetadata(chunk, createdFromPlaceholder);
                }

                return;
            }

            // Fallback for custom/mocked inner clients that surface StreamingResponseOutputItemDoneUpdate
            // without a placeholder AIContent in Contents.
            if (FoundryOAuthConsentAdapter.TryCreateContentFromResponseItem(
                doneUpdate.Item,
                effectiveResponseId,
                out FoundryOAuthConsentRequestContent? createdFromDone))
            {
                chunk.Contents.Add(createdFromDone);
                this.ApplyConsentChunkMetadata(chunk, createdFromDone);
            }

            return;
        }

        // Adapt any placeholder AIContent backed by a consent ResponseItem even when RawRepresentation
        // is not a StreamingResponseOutputItemDoneUpdate (for example, synthetic or wrapped clients).
        if (chunk.Contents is { Count: > 0 }
            && FoundryOAuthConsentAdapter.AdaptContents(
                chunk.Contents,
                effectiveResponseId,
                out FoundryOAuthConsentRequestContent? createdFromContent))
        {
            if (createdFromContent is not null)
            {
                this.RemoveMatchingPending(outputIndex: null, createdFromContent.RequestId);
                this.ApplyConsentChunkMetadata(chunk, createdFromContent);
            }

            return;
        }

        // Handle top-level response.oauth_consent_requested events or unknown output_item.done stream events
        // deserialized by the OpenAI SDK as InternalUnknownResponseStreamEvent.
        if (chunk.RawRepresentation is StreamingResponseUpdate rawUpdate
            && FoundryOAuthConsentAdapter.TryCreateContentFromStreamEvent(
                rawUpdate,
                effectiveResponseId,
                out FoundryOAuthConsentRequestContent? createdFromEvent))
        {
            this.RemoveMatchingPending(outputIndex: null, createdFromEvent.RequestId);
            chunk.Contents.Add(createdFromEvent);
            this.ApplyConsentChunkMetadata(chunk, createdFromEvent);
        }
    }

    /// <summary>
    /// Flushes any pending <c>response.output_item.added</c> consent items that remained unfinalized
    /// when the stream completed without a terminal lifecycle event or <c>response.output_item.done</c>.
    /// </summary>
    internal bool TryTakeRemainingPending([NotNullWhen(true)] out List<ChatResponseUpdate>? pendingUpdates)
    {
        if (this._pendingAdded is not { Count: > 0 })
        {
            pendingUpdates = null;
            return false;
        }

        pendingUpdates = this.DrainPendingUpdates();
        return true;
    }

    private void TrackChunkMetadata(ChatResponseUpdate chunk)
    {
        if (!string.IsNullOrWhiteSpace(chunk.ResponseId))
        {
            this._lastResponseId = chunk.ResponseId;
        }

        if (!string.IsNullOrWhiteSpace(chunk.ConversationId))
        {
            this._lastConversationId = chunk.ConversationId;
        }

        if (!string.IsNullOrWhiteSpace(chunk.ModelId))
        {
            this._lastModelId = chunk.ModelId;
        }

        if (chunk.CreatedAt.HasValue)
        {
            this._lastCreatedAt = chunk.CreatedAt;
        }
    }

    private void RemoveMatchingPending(int? outputIndex, string? itemId)
    {
        if (this._pendingAdded is null)
        {
            return;
        }

        for (int i = this._pendingAdded.Count - 1; i >= 0; i--)
        {
            PendingAddedConsent pending = this._pendingAdded[i];
            bool sameOutputIndex = outputIndex.HasValue && pending.OutputIndex == outputIndex.Value;
            bool sameRequestId = !string.IsNullOrWhiteSpace(itemId)
                && string.Equals(pending.RequestId, itemId, StringComparison.Ordinal);

            if (sameOutputIndex || sameRequestId)
            {
                this._pendingAdded.RemoveAt(i);
            }
        }
    }

    private List<ChatResponseUpdate> DrainPendingUpdates()
    {
        List<PendingAddedConsent> pendingItems = this._pendingAdded!;
        this._pendingAdded = null;

        var updates = new List<ChatResponseUpdate>(pendingItems.Count);
        foreach (PendingAddedConsent pending in pendingItems)
        {
            FoundryOAuthConsentRequestContent content = pending.Content;
            string? resolvedResponseId = content.ResponseId ?? this._lastResponseId;
            if (content.ResponseId is null && resolvedResponseId is not null)
            {
                content = new FoundryOAuthConsentRequestContent(
                    content.ConsentLink,
                    content.RequestId,
                    content.ServerLabel,
                    resolvedResponseId)
                {
                    RawRepresentation = content.RawRepresentation,
                };
            }

            updates.Add(new ChatResponseUpdate(ChatRole.Assistant, [content])
            {
                ResponseId = resolvedResponseId,
                ConversationId = this._lastConversationId,
                ModelId = this._lastModelId,
                CreatedAt = this._lastCreatedAt,
                RawRepresentation = pending.AddedUpdate,
            });
        }

        return updates;
    }

    private void ApplyConsentChunkMetadata(ChatResponseUpdate chunk, FoundryOAuthConsentRequestContent consentContent)
    {
        // OpenAIResponsesChatClient only sets lastRole when a message or function_call item was seen
        // earlier in the stream. When a response stops immediately on an oauth_consent_request item,
        // chunk.Role arrives as null; default to Assistant so streaming matches non-streaming responses.
        chunk.Role ??= ChatRole.Assistant;

        if (string.IsNullOrWhiteSpace(chunk.ResponseId) && consentContent.ResponseId is not null)
        {
            chunk.ResponseId = consentContent.ResponseId;
        }

        if (string.IsNullOrWhiteSpace(this._lastResponseId) && consentContent.ResponseId is not null)
        {
            this._lastResponseId = consentContent.ResponseId;
        }
    }

    private readonly struct PendingAddedConsent(
        int outputIndex,
        string? requestId,
        StreamingResponseOutputItemAddedUpdate addedUpdate,
        FoundryOAuthConsentRequestContent content)
    {
        public int OutputIndex { get; } = outputIndex;
        public string? RequestId { get; } = requestId;
        public StreamingResponseOutputItemAddedUpdate AddedUpdate { get; } = addedUpdate;
        public FoundryOAuthConsentRequestContent Content { get; } = content;
    }
}
