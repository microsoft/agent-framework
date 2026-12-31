// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Security.Claims;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;

namespace Microsoft.Agents.AI.Hosting.UnitTests;

/// <summary>
/// Unit tests for <see cref="IsolationKeyProvider"/> and <see cref="IsolationKeyContext"/>.
/// </summary>
public class IsolationKeyProviderTests
{
    /// <summary>
    /// Verify that a concrete provider can return a non-null isolation key.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNonNullKeyAsync()
    {
        // Arrange
        const string ExpectedKey = "test-key";
        var provider = new TestIsolationKeyProvider(ExpectedKey);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Equal(ExpectedKey, result);
        Assert.Same(IsolationKeyContext.Empty, provider.LastContext);
    }

    /// <summary>
    /// Verify that a concrete provider can return null when no key is available.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNullWhenNoKeyAvailableAsync()
    {
        // Arrange
        var provider = new TestIsolationKeyProvider(null);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Null(result);
        Assert.Same(IsolationKeyContext.Empty, provider.LastContext);
    }

    /// <summary>
    /// Verify that explicit isolation context is forwarded to the provider implementation.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncForwardsExplicitContextAsync()
    {
        // Arrange
        var principal = new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, "alice")], "TestAuth"));
        using ServiceProvider services = new ServiceCollection().BuildServiceProvider();
        var raw = new object();
        var properties = new AdditionalPropertiesDictionary { ["tenant"] = "contoso" };
        var context = new IsolationKeyContext(principal, services, raw, properties);
        var provider = new TestIsolationKeyProvider("tenant-key");

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Equal("tenant-key", result);
        Assert.Same(context, provider.LastContext);
        Assert.Same(principal, context.User);
        Assert.Same(services, context.Services);
        Assert.Same(raw, context.RawRepresentation);
        Assert.Same(properties, context.AdditionalProperties);
    }

    /// <summary>
    /// Verify that ASP.NET Core context extensions populate and retrieve HttpContext explicitly.
    /// </summary>
    [Fact]
    public void ToIsolationKeyContext_PopulatesPropertiesAndRoundTripsHttpContext()
    {
        // Arrange
        using ServiceProvider services = new ServiceCollection().BuildServiceProvider();
        var principal = new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, "alice")], "TestAuth"));
        var httpContext = new DefaultHttpContext
        {
            User = principal,
            RequestServices = services,
        };

        // Act
        IsolationKeyContext isolationContext = httpContext.ToIsolationKeyContext();

        // Assert
        Assert.Same(principal, isolationContext.User);
        Assert.Same(services, isolationContext.Services);
        Assert.Same(httpContext, isolationContext.RawRepresentation);
        Assert.Same(httpContext, isolationContext.GetHttpContext());
        Assert.Null(IsolationKeyContext.Empty.GetHttpContext());
        Assert.Throws<ArgumentNullException>(() => ((HttpContext)null!).ToIsolationKeyContext());
        Assert.Throws<ArgumentNullException>(() => ((IsolationKeyContext)null!).GetHttpContext());
    }

    /// <summary>
    /// Verify that cancellation token is passed through to the provider implementation.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncPassesCancellationTokenAsync()
    {
        // Arrange
        var provider = new TestCancellableIsolationKeyProvider();
        using var cts = new CancellationTokenSource();
        cts.Cancel();

        // Act & Assert
        await Assert.ThrowsAsync<TaskCanceledException>(
            async () => await provider.GetIsolationKeyAsync(cts.Token));
    }

    #region Test Implementations

    /// <summary>
    /// Test implementation of <see cref="IsolationKeyProvider"/> for testing purposes.
    /// </summary>
    private sealed class TestIsolationKeyProvider : IsolationKeyProvider
    {
        private readonly string? _key;

        public TestIsolationKeyProvider(string? key)
        {
            this._key = key;
        }

        public IsolationKeyContext? LastContext { get; private set; }

        public override ValueTask<string?> GetIsolationKeyAsync(
            IsolationKeyContext context,
            CancellationToken cancellationToken = default)
        {
            this.LastContext = context;
            return new ValueTask<string?>(this._key);
        }
    }

    /// <summary>
    /// Test implementation that respects cancellation tokens.
    /// </summary>
    private sealed class TestCancellableIsolationKeyProvider : IsolationKeyProvider
    {
        public override async ValueTask<string?> GetIsolationKeyAsync(
            IsolationKeyContext context,
            CancellationToken cancellationToken = default)
        {
            await Task.Delay(1000, cancellationToken);
            return "key";
        }
    }

    #endregion
}
