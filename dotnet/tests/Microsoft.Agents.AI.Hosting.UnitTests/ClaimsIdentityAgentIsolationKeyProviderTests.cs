// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Security.Claims;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;

namespace Microsoft.Agents.AI.Hosting.UnitTests;

/// <summary>
/// Unit tests for <see cref="ClaimsIdentityAgentIsolationKeyProvider"/>.
/// </summary>
public class ClaimsIdentityAgentIsolationKeyProviderTests
{
    private const string TestUserId = "test-user-id";
    private const string CustomClaimType = "custom-claim-type";
    private const string CustomClaimValue = "custom-claim-value";
    private const string TestAuthenticationType = "TestAuth";

    #region Constructor Tests

    /// <summary>
    /// Verify that constructor uses default options when options is null.
    /// </summary>
    [Fact]
    public void UsesDefaultOptionsWhenNull()
    {
        // Act & Assert - should not throw
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(options: null);
        Assert.NotNull(provider);
    }

    /// <summary>
    /// Verify that constructor throws ArgumentNullException when claimType is null.
    /// </summary>
    [Fact]
    public void RequiresClaimType_NotNull()
    {
        // Act & Assert
        Assert.Throws<ArgumentNullException>("options.ClaimType", () =>
            new ClaimsIdentityAgentIsolationKeyProvider(
                new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = null! }));
    }

    /// <summary>
    /// Verify that constructor throws ArgumentException when claimType is empty.
    /// </summary>
    [Fact]
    public void RequiresClaimType_NotEmpty()
    {
        // Act & Assert
        Assert.Throws<ArgumentException>("options.ClaimType", () =>
            new ClaimsIdentityAgentIsolationKeyProvider(
                new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = string.Empty }));
    }

    /// <summary>
    /// Verify that constructor throws ArgumentException when claimType is whitespace.
    /// </summary>
    [Fact]
    public void RequiresClaimType_NotWhitespace()
    {
        // Act & Assert
        Assert.Throws<ArgumentException>("options.ClaimType", () =>
            new ClaimsIdentityAgentIsolationKeyProvider(
                new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = "   " }));
    }

    #endregion

    [Fact]
    public async Task UseClaimsBasedAgentIsolation_WithoutHttpContextAccessor_ResolvesAndExtractsClaimAsync()
    {
        // Arrange
        var services = new ServiceCollection();
        services.UseClaimsBasedAgentIsolation();
        using ServiceProvider serviceProvider = services.BuildServiceProvider();
        AgentIsolationContext context = CreateContextWithClaim(ClaimTypes.NameIdentifier, TestUserId);

        // Act
        AgentIsolationKeyProvider provider = serviceProvider.GetRequiredService<AgentIsolationKeyProvider>();
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.IsType<ClaimsIdentityAgentIsolationKeyProvider>(provider);
        Assert.Null(serviceProvider.GetService<IHttpContextAccessor>());
        Assert.Equal(TestUserId, result);
    }

    [Fact]
    public void ToAgentIsolationContext_PopulatesUserServicesAndHttpContext()
    {
        // Arrange
        var services = new ServiceCollection().BuildServiceProvider();
        var principal = CreatePrincipal(new Claim(ClaimTypes.NameIdentifier, TestUserId));
        var httpContext = new DefaultHttpContext
        {
            User = principal,
            RequestServices = services,
        };

        // Act
        AgentIsolationContext context = httpContext.ToAgentIsolationContext();

        // Assert
        Assert.Same(principal, context.User);
        Assert.Same(services, context.Services);
        Assert.Same(httpContext, context.GetHttpContext());
        Assert.Same(httpContext, context.GetService<HttpContext>());
    }

    #region GetIsolationKeyAsync Tests

    /// <summary>
    /// Verify that GetIsolationKeyAsync throws when context is null.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncThrowsWhenContextNullAsync()
    {
        // Arrange
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act & Assert
        await Assert.ThrowsAsync<ArgumentNullException>("context", () =>
            provider.GetIsolationKeyAsync(context: null!).AsTask());
    }

    /// <summary>
    /// Verify that GetIsolationKeyAsync extracts the claim value from the default claim type.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncExtractsDefaultClaimTypeAsync()
    {
        // Arrange
        AgentIsolationContext context = CreateContextWithClaim(ClaimTypes.NameIdentifier, TestUserId);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Equal(TestUserId, result);
    }

    /// <summary>
    /// Verify that the default claim type is the stable, unique NameIdentifier claim rather than the
    /// non-unique display name claim. This guards against the resource-isolation collision described in
    /// the security report where two principals sharing the same name claim received the same key.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncIgnoresNameClaimByDefaultAsync()
    {
        // Arrange - only a display-name claim is present; the default provider must not use it.
        AgentIsolationContext context = CreateContextWithClaim(ClaimsIdentity.DefaultNameClaimType, TestUserId);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Verify that GetIsolationKeyAsync uses custom claim type when specified.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncUsesCustomClaimTypeAsync()
    {
        // Arrange
        AgentIsolationContext context = CreateContextWithClaim(CustomClaimType, CustomClaimValue);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(
            new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = CustomClaimType });

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Equal(CustomClaimValue, result);
    }

    [Fact]
    public async Task GetIsolationKeyAsync_OptionsChangedAfterConstruction_UsesOriginalClaimTypeAsync()
    {
        // Arrange
        AgentIsolationContext context = CreateContextWithIdentities(new ClaimsIdentity(
            [new Claim(CustomClaimType, CustomClaimValue), new Claim(ClaimTypes.NameIdentifier, TestUserId)],
            TestAuthenticationType));
        var options = new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = CustomClaimType };
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(options);

        // Act
        options.ClaimType = ClaimTypes.NameIdentifier;
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Equal(CustomClaimValue, result);
    }

    /// <summary>
    /// Verify that GetIsolationKeyAsync returns null when the specified claim is missing.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNullWhenClaimMissingAsync()
    {
        // Arrange
        AgentIsolationContext context = CreateContextWithClaim("other-claim", "value");
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Verify behavior when no caller principal is present in the isolation context.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNullWhenUserNullAsync()
    {
        // Arrange
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? emptyResult = await provider.GetIsolationKeyAsync(AgentIsolationContext.Empty);
        string? defaultResult = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Null(emptyResult);
        Assert.Null(defaultResult);
    }

    /// <summary>
    /// Verify that GetIsolationKeyAsync returns the first matching claim when multiple exist.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsFirstMatchingClaimAsync()
    {
        // Arrange
        const string FirstValue = "first-value";
        const string SecondValue = "second-value";
        var claims = new[]
        {
            new Claim(ClaimTypes.NameIdentifier, FirstValue),
            new Claim(ClaimTypes.NameIdentifier, SecondValue),
        };
        var context = new AgentIsolationContext(new ClaimsPrincipal(new ClaimsIdentity(claims, TestAuthenticationType)));
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Equal(FirstValue, result);
    }

    /// <summary>
    /// Verify that GetIsolationKeyAsync rejects empty claim values.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNullForEmptyClaimValueAsync()
    {
        // Arrange
        AgentIsolationContext context = CreateContextWithClaim(ClaimTypes.NameIdentifier, string.Empty);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Regression test for the resource-isolation collision security report: two distinct authenticated
    /// principals that share the same display-name claim but have different stable identifiers and tenants
    /// must produce distinct isolation keys under the default options.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncDistinctForPrincipalsSharingNameClaimAsync()
    {
        // Arrange - both principals share the same name claim but differ by NameIdentifier and tenant.
        const string CommonName = "John Doe";

        var principalA = CreatePrincipal(
            new Claim(ClaimsIdentity.DefaultNameClaimType, CommonName),
            new Claim(ClaimTypes.NameIdentifier, "oid-user-a"),
            new Claim("http://schemas.microsoft.com/identity/claims/tenantid", "tenant-a"));

        var principalB = CreatePrincipal(
            new Claim(ClaimsIdentity.DefaultNameClaimType, CommonName),
            new Claim(ClaimTypes.NameIdentifier, "oid-user-b"),
            new Claim("http://schemas.microsoft.com/identity/claims/tenantid", "tenant-b"));

        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? principalAKey = await provider.GetIsolationKeyAsync(new DefaultHttpContext { User = principalA }.ToAgentIsolationContext());
        string? principalBKey = await provider.GetIsolationKeyAsync(new DefaultHttpContext { User = principalB }.ToAgentIsolationContext());

        // Assert
        Assert.Equal("oid-user-a", principalAKey);
        Assert.Equal("oid-user-b", principalBKey);
        Assert.NotEqual(principalAKey, principalBKey);
    }

    /// <summary>
    /// Verify that GetIsolationKeyAsync returns null when the request's user is not authenticated,
    /// even if a claim of the configured type is present. The provider must not derive an isolation key
    /// from claims on an unauthenticated identity.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNullWhenUserNotAuthenticatedAsync()
    {
        // Arrange - identity has the claim but no authentication type, so IsAuthenticated is false.
        var claims = new[] { new Claim(ClaimTypes.NameIdentifier, TestUserId) };
        var unauthenticatedIdentity = new ClaimsIdentity(claims);
        var context = new AgentIsolationContext(new ClaimsPrincipal(unauthenticatedIdentity));
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.False(unauthenticatedIdentity.IsAuthenticated);
        Assert.Null(result);
    }

    /// <summary>
    /// Verify that the configured claim is not read from an unauthenticated identity attached to an
    /// authenticated principal whose authenticated identity lacks that claim.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncIgnoresClaimOnUnauthenticatedSecondaryIdentityAsync()
    {
        // Arrange
        var authenticatedIdentity = new ClaimsIdentity([new Claim("other-claim", "value")], TestAuthenticationType);
        var unauthenticatedIdentity = new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, "other-user")]);
        AgentIsolationContext context = CreateContextWithIdentities(authenticatedIdentity, unauthenticatedIdentity);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Verify that the authenticated identity's claim is used even when an unauthenticated identity
    /// carrying a different value for the same claim type precedes it in the principal's claims.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncPrefersAuthenticatedIdentityClaimOverUnauthenticatedIdentityAsync()
    {
        // Arrange - the primary identity is authenticated; the unauthenticated identity is ordered next,
        // and a second authenticated identity carries the claim.
        var primaryIdentity = new ClaimsIdentity([new Claim("other-claim", "value")], TestAuthenticationType);
        var unauthenticatedIdentity = new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, "other-user")]);
        var secondaryAuthenticatedIdentity = new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, TestUserId)], "SecondAuth");
        AgentIsolationContext context = CreateContextWithIdentities(primaryIdentity, unauthenticatedIdentity, secondaryAuthenticatedIdentity);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider();

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Equal(TestUserId, result);
    }

    #endregion

    #region Helper Methods

    private static AgentIsolationContext CreateContextWithIdentities(params ClaimsIdentity[] identities)
        => new(new ClaimsPrincipal(identities));

    private static AgentIsolationContext CreateContextWithClaim(string claimType, string claimValue)
        => new(CreatePrincipal(new Claim(claimType, claimValue)));

    private static ClaimsPrincipal CreatePrincipal(params Claim[] claims)
        => new(new ClaimsIdentity(claims, TestAuthenticationType));

    #endregion
}
