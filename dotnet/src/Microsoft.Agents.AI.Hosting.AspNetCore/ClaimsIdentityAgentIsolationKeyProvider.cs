// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Security.Claims;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Http;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// An <see cref="AgentIsolationKeyProvider"/> that extracts an isolation key for agent-owned resources
/// from a claim in the current user's identity, as provided by ASP.NET Core's <see cref="IHttpContextAccessor"/>.
/// </summary>
/// <remarks>
/// <para>
/// This provider is suitable for ASP.NET Core web applications where agent-owned resources are partitioned
/// by authenticated user identity. It reads a specified claim type (e.g., name, email, or a custom identifier)
/// from the ambient <see cref="HttpContext"/>.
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
/// If the <see cref="HttpContext"/> is unavailable, the user is not authenticated, or the specified claim
/// is missing or blank on the user's authenticated identities, the provider returns <see langword="null"/>.
/// Claims on unauthenticated identities attached to the same principal are never used. Claims added to an
/// authenticated identity (for example, by claims transformation) are trusted, so such code must not copy
/// client-supplied values into the configured claim type. Consuming stores then enforce strict or
/// pass-through behavior based on their configuration.
/// </para>
/// <para>
/// This class relies on <see cref="IHttpContextAccessor"/>, which uses <see cref="AsyncLocal{T}"/>
/// to provide access to the current <see cref="HttpContext"/>.
/// </para>
/// </remarks>
public sealed class ClaimsIdentityAgentIsolationKeyProvider : AgentIsolationKeyProvider
{
    private readonly IHttpContextAccessor _httpContextAccessor;
    private readonly string _claimType;

    /// <summary>
    /// Initializes a new instance of the <see cref="ClaimsIdentityAgentIsolationKeyProvider"/> class.
    /// </summary>
    /// <param name="httpContextAccessor">
    /// The <see cref="IHttpContextAccessor"/> used to retrieve the current HTTP context and user claims.
    /// </param>
    /// <param name="options">The options for configuring the provider. If null, defaults are used.</param>
    /// <exception cref="ArgumentNullException"><paramref name="httpContextAccessor"/> is <see langword="null"/>.</exception>
    /// <exception cref="ArgumentException">
    /// <see cref="ClaimsIdentityAgentIsolationKeyProviderOptions.ClaimType"/> is null, empty, or whitespace.
    /// </exception>
    public ClaimsIdentityAgentIsolationKeyProvider(
        IHttpContextAccessor httpContextAccessor,
        ClaimsIdentityAgentIsolationKeyProviderOptions? options = null)
    {
        this._httpContextAccessor = Throw.IfNull(httpContextAccessor);
        options ??= new ClaimsIdentityAgentIsolationKeyProviderOptions();
        this._claimType = Throw.IfNullOrWhitespace(options.ClaimType);
    }

    /// <summary>
    /// Extracts the isolation key for agent-owned resources from the current user's claims.
    /// </summary>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
    /// <returns>
    /// A task that represents the asynchronous operation. The task result contains the value of the
    /// configured claim type from the current user's identity, or <see langword="null"/> if the HTTP
    /// context is unavailable, the user is not authenticated, or the claim is missing or blank.
    /// </returns>
    /// <remarks>
    /// This method only reads claims from authenticated identities: if the current request's primary
    /// identity is not authenticated, it returns <see langword="null"/>. Otherwise, the configured claim
    /// is read only from identities in <c>HttpContext.User.Identities</c> whose
    /// <see cref="ClaimsIdentity.IsAuthenticated"/> is <see langword="true"/>; claims on unauthenticated
    /// identities attached to the same principal are ignored. If multiple matching claims exist, the first
    /// match is returned.
    /// </remarks>
    public override ValueTask<string?> GetIsolationKeyAsync(CancellationToken cancellationToken = default)
    {
        ClaimsPrincipal? user = this._httpContextAccessor.HttpContext?.User;
        if (user?.Identity?.IsAuthenticated != true)
        {
            return new ValueTask<string?>((string?)null);
        }

        string? value = user.Identities
            .Where(identity => identity.IsAuthenticated)
            .SelectMany(identity => identity.Claims)
            .FirstOrDefault(c => c.Type == this._claimType)?.Value;
        return new ValueTask<string?>(string.IsNullOrWhiteSpace(value) ? null : value);
    }
}
