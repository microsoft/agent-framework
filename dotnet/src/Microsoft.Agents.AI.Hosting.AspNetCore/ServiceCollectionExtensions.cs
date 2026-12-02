// Copyright (c) Microsoft. All rights reserved.

using System.Security.Claims;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Extension methods for configuring AI hosting services in an <see cref="IServiceCollection"/>.
/// </summary>
public static class ServiceCollectionExtensions
{
    /// <summary>
    /// Registers an <see cref="AgentIsolationKeyProvider"/> that uses claims from the caller's identity
    /// to generate isolation keys for agent-owned resources.
    /// </summary>
    /// <param name="services">The <see cref="IServiceCollection"/> to add services to.</param>
    /// <param name="options">Optional configuration for the claims-based isolation key provider.</param>
    /// <returns>The <see cref="IServiceCollection"/> so that additional calls can be chained.</returns>
    /// <remarks>
    /// <para>
    /// ASP.NET Core protocol integrations pass the request's authenticated <see cref="ClaimsPrincipal"/>
    /// explicitly through <see cref="AgentIsolationContext"/>, so <c>AddHttpContextAccessor()</c> is not required.
    /// </para>
    /// <para>
    /// This method does not configure authentication or require authorization on endpoints. Hosts must
    /// separately configure an ASP.NET Core authentication scheme and authorization, and protect the
    /// mapped endpoints, for example with <c>RequireAuthorization()</c>. The provider reads the configured
    /// claim only from the caller's authenticated identities and ignores claims on unauthenticated identities
    /// attached to the same principal. Code that adds claims to an authenticated identity, such as claims
    /// transformation, must not copy client-supplied values into the configured claim type.
    /// An unauthenticated caller or a caller without the configured claim
    /// produces no isolation key, which causes strict-mode stores to fail rather than use shared storage.
    /// AG-UI, A2A, and OpenAI hosting consume the registered provider to scope their stored resources.
    /// </para>
    /// <para>
    /// When <paramref name="options"/> is not supplied, the isolation key is derived from the
    /// <see cref="ClaimTypes.NameIdentifier"/> claim, a stable unique subject identifier. For OpenID
    /// Connect tokens (including Microsoft Entra ID), this is typically mapped from the <c>sub</c> claim
    /// by the default JWT inbound claim mapping. Authentication schemes that do not project a unique
    /// identifier onto <see cref="ClaimTypes.NameIdentifier"/> (or hosts that require a different claim
    /// such as Entra's <c>oid</c>) should override
    /// <see cref="ClaimsIdentityAgentIsolationKeyProviderOptions.ClaimType"/>; otherwise the key may be
    /// absent, which causes strict-mode stores to fail.
    /// </para>
    /// <para>
    /// <strong>Security warning:</strong> If you override
    /// <see cref="ClaimsIdentityAgentIsolationKeyProviderOptions.ClaimType"/>, the chosen claim must
    /// uniquely identify the principal within the served population. Display names, usernames, email
    /// aliases, and other mutable or non-unique claims are <strong>unsafe</strong> isolation keys unless
    /// the host can prove their uniqueness across all callers, because distinct principals that share the
    /// same claim value would receive the same isolation key and could access one another's persisted data.
    /// </para>
    /// </remarks>
    public static IServiceCollection UseClaimsBasedAgentIsolation(
        this IServiceCollection services,
        ClaimsIdentityAgentIsolationKeyProviderOptions? options = null)
    {
        _ = Throw.IfNull(services);

        // Snapshot options immediately so later mutations cannot alter the registered provider.
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(options);
        services.AddSingleton<AgentIsolationKeyProvider>(provider);

        return services;
    }
}
