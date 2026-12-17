// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Threading.Tasks;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Foundry;

/// <summary>
/// Pipeline policy that stamps the current session's <c>x-ms-user-identity</c> from
/// <see cref="UserIdentityScope"/> onto outbound OpenAI Responses requests.
/// </summary>
internal sealed class UserIdentityPolicy : PipelinePolicy
{
    internal const string UserIdentityHeader = "x-ms-user-identity";

    public static UserIdentityPolicy Instance { get; } = new UserIdentityPolicy();

    private UserIdentityPolicy()
    {
    }

    public override void Process(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
    {
        Stamp(message);
        ProcessNext(message, pipeline, currentIndex);
    }

    public override ValueTask ProcessAsync(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
    {
        Stamp(message);
        return ProcessNextAsync(message, pipeline, currentIndex);
    }

    private static void Stamp(PipelineMessage message)
    {
        var identity = UserIdentityScope.Current;
        if (identity is null)
        {
            // Strip any pre-existing x-ms-user-identity header stamped by an earlier pipeline policy
            // so an un-delegated FoundryAgent run cannot accidentally send a stale or injected identity.
            message.Request.Headers.Remove(UserIdentityHeader);
            return;
        }

        ValidateUserIdentity(identity);

        message.Request.Headers.Set(UserIdentityHeader, identity);
    }

    private static void ValidateUserIdentity(string userIdentity)
    {
        // Session state can be restored without using the binding API, so validate again at the
        // final transport boundary before the value reaches the header collection.
        // Check prohibited control characters before whitespace so values like " \r " report
        // the prohibited-character error rather than a generic whitespace error.
        HttpHeaderValidation.ValidateNoProhibitedCharacters(
            userIdentity,
            nameof(userIdentity),
            "User identity must not contain NUL, carriage-return, or line-feed characters.");

        // Fail closed on empty or whitespace-only restored values instead of silently omitting the
        // header, matching the FoundryHostedAgentUserIdentity setter contract.
        if (string.IsNullOrWhiteSpace(userIdentity))
        {
            throw new ArgumentException("User identity must not be empty or whitespace.", nameof(userIdentity));
        }
    }
}
