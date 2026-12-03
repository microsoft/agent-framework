// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Security.Claims;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Moq;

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

    private readonly Mock<IHttpContextAccessor> _httpContextAccessorMock;

    /// <summary>
    /// Initializes a new instance of the <see cref="ClaimsIdentityAgentIsolationKeyProviderTests"/> class.
    /// </summary>
    public ClaimsIdentityAgentIsolationKeyProviderTests()
    {
        this._httpContextAccessorMock = new Mock<IHttpContextAccessor>();
    }

    #region Constructor Tests

    /// <summary>
    /// Verify that constructor uses default options when options is null.
    /// </summary>
    [Fact]
    public void UsesDefaultOptionsWhenNull()
    {
        // Act & Assert - should not throw
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object, options: null);
        Assert.NotNull(provider);
    }

    /// <summary>
    /// Verify that the constructor requires an HTTP context accessor.
    /// </summary>
    [Fact]
    public void Constructor_WithNullHttpContextAccessor_Throws()
    {
        // Act & Assert
        Assert.Throws<ArgumentNullException>("httpContextAccessor", () =>
            new ClaimsIdentityAgentIsolationKeyProvider(httpContextAccessor: null!));
    }

    /// <summary>
    /// Verify that constructor throws ArgumentException when claimType is null.
    /// </summary>
    [Fact]
    public void RequiresClaimType_NotNull()
    {
        // Act & Assert
        Assert.Throws<ArgumentNullException>("options.ClaimType", () =>
            new ClaimsIdentityAgentIsolationKeyProvider(
                this._httpContextAccessorMock.Object,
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
                this._httpContextAccessorMock.Object,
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
                this._httpContextAccessorMock.Object,
                new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = "   " }));
    }

    #endregion

    [Fact]
    public void UseClaimsBasedAgentIsolation_WithoutHttpContextAccessor_ThrowsOnResolution()
    {
        // Arrange
        var services = new ServiceCollection();
        services.UseClaimsBasedAgentIsolation();
        using ServiceProvider serviceProvider = services.BuildServiceProvider();

        // Act
        var exception = Assert.Throws<InvalidOperationException>(() => serviceProvider.GetRequiredService<AgentIsolationKeyProvider>());

        // Assert
        Assert.Contains(typeof(IHttpContextAccessor).FullName!, exception.Message, StringComparison.Ordinal);
    }

    #region GetIsolationKeyAsync Tests

    /// <summary>
    /// Verify that GetIsolationKeyAsync extracts the claim value from the default claim type.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncExtractsDefaultClaimTypeAsync()
    {
        // Arrange
        this.SetupHttpContextWithClaim(ClaimTypes.NameIdentifier, TestUserId);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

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
        this.SetupHttpContextWithClaim(ClaimsIdentity.DefaultNameClaimType, TestUserId);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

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
        this.SetupHttpContextWithClaim(CustomClaimType, CustomClaimValue);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(
            this._httpContextAccessorMock.Object,
            new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = CustomClaimType });

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Equal(CustomClaimValue, result);
    }

    [Fact]
    public async Task GetIsolationKeyAsync_OptionsChangedAfterConstruction_UsesOriginalClaimTypeAsync()
    {
        // Arrange
        this.SetupHttpContextWithIdentities(new ClaimsIdentity(
            [new Claim(CustomClaimType, CustomClaimValue), new Claim(ClaimTypes.NameIdentifier, TestUserId)],
            TestAuthenticationType));
        var options = new ClaimsIdentityAgentIsolationKeyProviderOptions { ClaimType = CustomClaimType };
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object, options);

        // Act
        options.ClaimType = ClaimTypes.NameIdentifier;
        string? result = await provider.GetIsolationKeyAsync();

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
        this.SetupHttpContextWithClaim("other-claim", "value");
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Verify that GetIsolationKeyAsync returns null without an HTTP context or a primary identity.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task GetIsolationKeyAsyncReturnsNullWhenHttpContextOrIdentityMissingAsync(bool hasHttpContext)
    {
        // Arrange
        HttpContext? httpContext = hasHttpContext ? new DefaultHttpContext { User = new ClaimsPrincipal() } : null;
        this._httpContextAccessorMock.Setup(x => x.HttpContext).Returns(httpContext);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Null(result);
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
        var identity = new ClaimsIdentity(claims, TestAuthenticationType);
        var principal = new ClaimsPrincipal(identity);

        var httpContext = new DefaultHttpContext
        {
            User = principal
        };

        this._httpContextAccessorMock.Setup(x => x.HttpContext).Returns(httpContext);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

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
        this.SetupHttpContextWithClaim(ClaimTypes.NameIdentifier, string.Empty);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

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

        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        this._httpContextAccessorMock.Setup(x => x.HttpContext).Returns(new DefaultHttpContext { User = principalA });
        string? principalAKey = await provider.GetIsolationKeyAsync();

        this._httpContextAccessorMock.Setup(x => x.HttpContext).Returns(new DefaultHttpContext { User = principalB });
        string? principalBKey = await provider.GetIsolationKeyAsync();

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
        var principal = new ClaimsPrincipal(unauthenticatedIdentity);
        var httpContext = new DefaultHttpContext { User = principal };
        this._httpContextAccessorMock.Setup(x => x.HttpContext).Returns(httpContext);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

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
        this.SetupHttpContextWithIdentities(authenticatedIdentity, unauthenticatedIdentity);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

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
        this.SetupHttpContextWithIdentities(primaryIdentity, unauthenticatedIdentity, secondaryAuthenticatedIdentity);
        var provider = new ClaimsIdentityAgentIsolationKeyProvider(this._httpContextAccessorMock.Object);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Equal(TestUserId, result);
    }

    #endregion

    #region Helper Methods

    private void SetupHttpContextWithIdentities(params ClaimsIdentity[] identities)
    {
        var httpContext = new DefaultHttpContext
        {
            User = new ClaimsPrincipal(identities)
        };

        this._httpContextAccessorMock.Setup(x => x.HttpContext).Returns(httpContext);
    }

    private void SetupHttpContextWithClaim(string claimType, string claimValue)
    {
        var claims = new[] { new Claim(claimType, claimValue) };
        var identity = new ClaimsIdentity(claims, TestAuthenticationType);
        var principal = new ClaimsPrincipal(identity);

        var httpContext = new DefaultHttpContext
        {
            User = principal
        };

        this._httpContextAccessorMock.Setup(x => x.HttpContext).Returns(httpContext);
    }

    private static ClaimsPrincipal CreatePrincipal(params Claim[] claims)
        => new(new ClaimsIdentity(claims, TestAuthenticationType));

    #endregion
}
