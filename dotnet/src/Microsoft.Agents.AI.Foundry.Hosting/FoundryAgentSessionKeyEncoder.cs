// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Encodes agent session identities for Foundry-backed and filesystem storage implementations.
/// </summary>
internal static class FoundryAgentSessionKeyEncoder
{
    private static readonly UTF8Encoding s_strictUtf8 =
        new(encoderShouldEmitUTF8Identifier: false, throwOnInvalidBytes: true);

    /// <summary>
    /// Gets the agent identity carried by the <see cref="AgentSessionStoreKey.AgentIdPartitionName"/> partition.
    /// </summary>
    /// <exception cref="InvalidOperationException">The key has no agent identity partition.</exception>
    internal static string GetAgentIdentity(AgentSessionStoreKey key)
    {
        _ = Throw.IfNull(key);

        if (key.Partitions is not null
            && key.Partitions.TryGetValue(AgentSessionStoreKey.AgentIdPartitionName, out string? agentIdentity))
        {
            return agentIdentity;
        }

        throw new InvalidOperationException(
            $"Persistent session storage requires the '{AgentSessionStoreKey.AgentIdPartitionName}' partition on the session key.");
    }

    /// <summary>
    /// Builds the readable logical key of a session. The agent identity from the
    /// <see cref="AgentSessionStoreKey.AgentIdPartitionName"/> partition is written first as its own component and
    /// is not repeated among the partitions, so the encoding matches the one used before the identity moved onto
    /// the key.
    /// </summary>
    /// <exception cref="InvalidOperationException">The key has no agent identity partition.</exception>
    internal static string BuildLogicalKey(AgentSessionStoreKey key)
    {
        StringBuilder builder = new();
        AppendComponent(builder, 'a', GetAgentIdentity(key));
        AppendComponent(builder, 's', key.SessionId);
        if (key.Partitions is not null)
        {
            foreach (KeyValuePair<string, string> partition in key.Partitions)
            {
                if (string.Equals(partition.Key, AgentSessionStoreKey.AgentIdPartitionName, StringComparison.Ordinal))
                {
                    continue;
                }

                AppendComponent(builder, 'n', partition.Key);
                AppendComponent(builder, 'v', partition.Value);
            }
        }
        builder.Length--;
        return builder.ToString();
    }

    internal static string BuildStorageKey(string logicalKey)
    {
        byte[] hash;
        try
        {
            hash = SHA256.HashData(s_strictUtf8.GetBytes(logicalKey));
        }
        catch (EncoderFallbackException exception)
        {
            throw new ArgumentException(
                "Session keys and agent identities must contain valid UTF-16 text.",
                nameof(logicalKey),
                exception);
        }

        return $"s-{Convert.ToBase64String(hash).TrimEnd('=').Replace('+', '-').Replace('/', '_')}";
    }

    private static void AppendComponent(StringBuilder builder, char prefix, string value)
        => builder.Append(prefix).Append(value.Length).Append(':').Append(value).Append('|');
}
