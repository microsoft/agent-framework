// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics;
using System.Text.Json.Serialization;
using Microsoft.Extensions.AI;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Foundry;

/// <summary>
/// Represents a Microsoft Foundry <c>oauth_consent_request</c> response item asking the user to complete
/// OAuth consent before a protected tool or MCP server can be invoked on their behalf.
/// </summary>
/// <remarks>
/// <para>
/// Unlike <see cref="ToolApprovalRequestContent"/>, an OAuth consent request does not expect a correlated
/// <see cref="InputResponseContent"/> reply item. Instead, the hosting application directs the user to
/// <see cref="ConsentLink"/> to complete sign-in and consent out of band, then re-sends the request on
/// the same conversation/session once consent is granted.
/// </para>
/// <para>
/// When surfaced by <see cref="FoundryChatClient"/>, <see cref="AIContent.RawRepresentation"/> holds the
/// underlying provider object (typically <c>Azure.AI.Extensions.OpenAI.OAuthConsentRequestResponseItem</c>,
/// or the raw streaming update for top-level <c>response.oauth_consent_requested</c> events).
/// </para>
/// <para>
/// For polymorphic <see cref="AIContent"/> JSON serialization, register this type on a mutable
/// <see cref="System.Text.Json.JsonSerializerOptions"/> instance using
/// <see cref="AIJsonUtilities.AddAIContentType{TContent}(System.Text.Json.JsonSerializerOptions, string)"/>.
/// </para>
/// </remarks>
[DebuggerDisplay("{DebuggerDisplay,nq}")]
public sealed class FoundryOAuthConsentRequestContent : AIContent
{
    /// <summary>
    /// Initializes a new instance of the <see cref="FoundryOAuthConsentRequestContent"/> class.
    /// </summary>
    /// <param name="consentLink">The absolute HTTPS URI the user must visit to complete OAuth consent.</param>
    /// <param name="requestId">The optional Foundry consent-request item identifier.</param>
    /// <param name="serverLabel">The optional server label identifying the tool source that requires consent.</param>
    /// <param name="responseId">The optional identifier of the response that emitted this consent request.</param>
    /// <exception cref="ArgumentNullException"><paramref name="consentLink"/> is <see langword="null"/>.</exception>
    /// <exception cref="ArgumentException">
    /// <paramref name="consentLink"/> is not a valid absolute HTTPS URI without user info, whitespace, control characters, or backslashes.
    /// </exception>
    [JsonConstructor]
    public FoundryOAuthConsentRequestContent(
        Uri consentLink,
        string? requestId = null,
        string? serverLabel = null,
        string? responseId = null)
    {
        Throw.IfNull(consentLink);

        if (!FoundryOAuthConsentAdapter.IsValidConsentLink(consentLink))
        {
            throw new ArgumentException(
                "The OAuth consent link must be a valid absolute HTTPS URI without user info, whitespace, control characters, or backslashes.",
                nameof(consentLink));
        }

        this.ConsentLink = consentLink;
        this.RequestId = string.IsNullOrWhiteSpace(requestId) ? null : requestId;
        this.ServerLabel = string.IsNullOrWhiteSpace(serverLabel) ? null : serverLabel;
        this.ResponseId = string.IsNullOrWhiteSpace(responseId) ? null : responseId;
    }

    /// <summary>
    /// Gets the absolute HTTPS URI the user must visit to complete OAuth consent.
    /// </summary>
    public Uri ConsentLink { get; }

    /// <summary>
    /// Gets the Foundry consent-request item identifier, if provided by the service.
    /// </summary>
    public string? RequestId { get; }

    /// <summary>
    /// Gets the server label identifying the MCP server or tool source that requires consent, if provided by the service.
    /// </summary>
    public string? ServerLabel { get; }

    /// <summary>
    /// Gets the identifier of the Foundry response that emitted this consent request, if available.
    /// </summary>
    public string? ResponseId { get; }

    // Never include ConsentLink in DebuggerDisplay: consent links carry per-user tokens/state
    // and must not leak into diagnostic strings or logs.
    [DebuggerBrowsable(DebuggerBrowsableState.Never)]
    private string DebuggerDisplay =>
        $"RequestId = {this.RequestId}, ServerLabel = {this.ServerLabel}, ResponseId = {this.ResponseId}";
}
