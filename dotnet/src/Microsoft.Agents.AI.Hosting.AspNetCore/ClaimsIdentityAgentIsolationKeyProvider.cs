// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Security.Claims;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// An <see cref="IsolationKeyProvider"/> that extracts an isolation key for agent-owned resources
/// from a claim in the caller's <see cref="ClaimsPrincipal"/> supplied via <see cref="IsolationKeyContext"/>.
/// </summary>
/// <remarks>
/// <para>
/// This provider is suitable for ASP.NET Core web applications and other hosts where agent-owned resources
/// are partitioned by authenticated user identity. Protocol hosting integrations pass the authenticated
/// <see cref="ClaimsPrincipal"/> explicitly through <see cref="IsolationKeyContext.User"/>, so this
/// provider does not require <c>IHttpContextAccessor</c> or ambient request state.
/// </para>
/// <para>
/// <strong>Security warning:</strong> The configured <see cref="ClaimsIdentityAgentIsolationKeyProviderOptions.ClaimType"/>
/// must uniquely identify the principal within the served population. Display names, usernames, email
/// aliases, and other mutable or non-unique claims are <strong>unsafe</strong> isolation keys unless the
/// host can prove their uniqueness across all callers: two distinct principals that share the same value
/// would receive the same isolation key and could read or overwrite one another's persisted data.
/// The default claim type is <see cref="ClaimTypes.NameIdentifier"/>, a stable unique subject identifier
/// that is typically populated from the OpenID Connect <c>sub</c> claim via the default JWT inbound claim
/// mapping (note that this differs from Entra's object identifier <c>oid</c> claim; override
/// <see cref="ClaimsIdentityAgentIsolationKeyProviderOptions.ClaimType"/> if you need <c>oid</c> or your
/// provider maps a different claim).
/// </para>
/// <para>
/// If <see cref="IsolationKeyContext.User"/> is unavailable, the user is not authenticated, or the specified
/// claim is missing or blank on the user's authenticated identities, the provider returns <see langword="null"/>.
/// Claims on unauthenticated identities attached to the same principal are never used. Claims added to an
/// authenticated identity (for example, by claims transformation) are trusted, so such code must not copy
/// client-supplied values into the configured claim type. Consuming stores then enforce strict or
/// pass-through behavior based on their configuration.
/// </para>
/// </remarks>
public sealed class ClaimsIdentityAgentIsolationKeyProvider : IsolationKeyProvider
{
    private readonly string _claimType;

    /// <summary>
    /// Initializes a new instance of the <see cref="ClaimsIdentityAgentIsolationKeyProvider"/> class.
    /// </summary>
    /// <param name="options">The options for configuring the provider. If null, defaults are used.</param>
    /// <exception cref="ArgumentException">
    /// <see cref="ClaimsIdentityAgentIsolationKeyProviderOptions.ClaimType"/> is null, empty, or whitespace.
    /// </exception>
    public ClaimsIdentityAgentIsolationKeyProvider(
        ClaimsIdentityAgentIsolationKeyProviderOptions? options = null)
    {
        options ??= new ClaimsIdentityAgentIsolationKeyProviderOptions();
        this._claimType = Throw.IfNullOrWhitespace(options.ClaimType);
    }

    /// <summary>
    /// Extracts the isolation key for agent-owned resources from the caller's claims in <paramref name="context"/>.
    /// </summary>
    /// <param name="context">The explicit isolation context containing the caller principal.</param>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
    /// <returns>
    /// A task that represents the asynchronous operation. The task result contains the value of the
    /// configured claim type from the caller's authenticated identities, or <see langword="null"/> if no
    /// principal is present, the user is not authenticated, or the claim is missing or blank.
    /// </returns>
    /// <exception cref="ArgumentNullException"><paramref name="context"/> is <see langword="null"/>.</exception>
    /// <remarks>
    /// This method only reads claims from authenticated identities: if <see cref="IsolationKeyContext.User"/>
    /// is <see langword="null"/> or contains no identity whose <see cref="ClaimsIdentity.IsAuthenticated"/> is
    /// <see langword="true"/>, it returns <see langword="null"/>. Claims on unauthenticated identities attached
    /// to the same principal are always ignored (including when an unauthenticated identity is first in
    /// <c>User.Identities</c>), matching ASP.NET Core's authorization check. If multiple matching claims exist
    /// across authenticated identities, the first match is returned.
    /// </remarks>
    public override ValueTask<string?> GetIsolationKeyAsync(
        IsolationKeyContext context,
        CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(context);

        ClaimsPrincipal? user = context.User;
        if (user is null)
        {
            return new ValueTask<string?>((string?)null);
        }

        // Scan authenticated identities directly instead of gating on User.Identity so principals with an
        // unauthenticated primary identity and an authenticated secondary identity (for example after
        // HttpContext.User.AddIdentity) behave consistently with ASP.NET Core RequireAuthorization().
        string? value = user.Identities
            .Where(static identity => identity is { IsAuthenticated: true })
            .SelectMany(static identity => identity.Claims)
            .FirstOrDefault(c => string.Equals(c.Type, this._claimType, StringComparison.Ordinal))?.Value;
        return new ValueTask<string?>(string.IsNullOrWhiteSpace(value) ? null : value);
    }
}
