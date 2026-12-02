// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Microsoft.Agents.AI.Copilot;

/// <summary>
/// Represents a session for a Microsoft Copilot agent conversation.
/// </summary>
[DebuggerDisplay("{DebuggerDisplay,nq}")]
public sealed class MicrosoftCopilotAgentSession : AgentSession
{
    /// <summary>
    /// Gets or sets the session ID for the Microsoft Copilot conversation.
    /// </summary>
    [JsonPropertyName("sessionId")]
    public string? SessionId { get; internal set; }

    /// <summary>
    /// Initializes a new instance of the <see cref="MicrosoftCopilotAgentSession"/> class.
    /// </summary>
    internal MicrosoftCopilotAgentSession()
    {
    }

    [JsonConstructor]
    internal MicrosoftCopilotAgentSession(string? sessionId, AgentSessionStateBag? stateBag) : base(stateBag ?? new())
    {
        this.SessionId = sessionId;
    }

    /// <inheritdoc/>
    internal JsonElement Serialize(JsonSerializerOptions? jsonSerializerOptions = null)
    {
        var jso = jsonSerializerOptions ?? MicrosoftCopilotJsonUtilities.DefaultOptions;
        return JsonSerializer.SerializeToElement(this, jso.GetTypeInfo(typeof(MicrosoftCopilotAgentSession)));
    }

    internal static MicrosoftCopilotAgentSession Deserialize(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null)
    {
        if (serializedState.ValueKind != JsonValueKind.Object)
        {
            throw new ArgumentException("The serialized session state must be a JSON object.", nameof(serializedState));
        }

        var jso = jsonSerializerOptions ?? MicrosoftCopilotJsonUtilities.DefaultOptions;
        return serializedState.Deserialize(jso.GetTypeInfo(typeof(MicrosoftCopilotAgentSession))) as MicrosoftCopilotAgentSession
            ?? new MicrosoftCopilotAgentSession();
    }

    [DebuggerBrowsable(DebuggerBrowsableState.Never)]
    private string DebuggerDisplay =>
        $"SessionId = {this.SessionId}, StateBag Count = {this.StateBag.Count}";
}
