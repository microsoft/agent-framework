// Copyright (c) Microsoft. All rights reserved.

using System.Threading;
using System.Threading.Tasks;

namespace Microsoft.Agents.AI.Hosting.UnitTests;

/// <summary>
/// Unit tests for <see cref="AgentIsolationKeyProvider"/> and its contract.
/// </summary>
public class AgentIsolationKeyProviderTests
{
    /// <summary>
    /// Verify that a concrete provider can return a non-null isolation key.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNonNullKeyAsync()
    {
        // Arrange
        const string ExpectedKey = "test-key";
        var provider = new TestAgentIsolationKeyProvider(ExpectedKey);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Equal(ExpectedKey, result);
        Assert.Same(AgentIsolationContext.Empty, provider.LastContext);
    }

    /// <summary>
    /// Verify that a concrete provider receives the explicit context when provided.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncForwardsExplicitContextAsync()
    {
        // Arrange
        var principal = new System.Security.Claims.ClaimsPrincipal(
            new System.Security.Claims.ClaimsIdentity([new System.Security.Claims.Claim("sub", "user-1")], "TestAuth"));
        var raw = new CustomTransportContext();
        var properties = new System.Collections.Generic.Dictionary<string, object?> { ["tenant"] = "contoso" };
        var context = new AgentIsolationContext(user: principal, rawRepresentation: raw, additionalProperties: properties);
        var provider = new TestAgentIsolationKeyProvider("test-key");

        // Act
        string? result = await provider.GetIsolationKeyAsync(context);

        // Assert
        Assert.Equal("test-key", result);
        Assert.Same(context, provider.LastContext);
        Assert.Same(principal, context.GetService<System.Security.Claims.ClaimsPrincipal>());
        Assert.Same(raw, context.GetService<CustomTransportContext>());
        Assert.Same(context, context.GetService<AgentIsolationContext>());
        Assert.Equal("contoso", context.AdditionalProperties!["tenant"]);
    }

    /// <summary>
    /// Verify that a concrete provider can return null when no key is available.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncReturnsNullWhenNoKeyAvailableAsync()
    {
        // Arrange
        var provider = new TestAgentIsolationKeyProvider(null);

        // Act
        string? result = await provider.GetIsolationKeyAsync();

        // Assert
        Assert.Null(result);
    }

    /// <summary>
    /// Verify that cancellation token is passed through to the provider implementation.
    /// </summary>
    [Fact]
    public async Task GetIsolationKeyAsyncPassesCancellationTokenAsync()
    {
        // Arrange
        var provider = new TestCancellableAgentIsolationKeyProvider();
        using var cts = new CancellationTokenSource();
        cts.Cancel();

        // Act & Assert
        await Assert.ThrowsAsync<TaskCanceledException>(
            async () => await provider.GetIsolationKeyAsync(cts.Token));
    }

    #region Test Implementations

    /// <summary>
    /// Test implementation of <see cref="AgentIsolationKeyProvider"/> for testing purposes.
    /// </summary>
    private sealed class TestAgentIsolationKeyProvider : AgentIsolationKeyProvider
    {
        private readonly string? _key;

        public TestAgentIsolationKeyProvider(string? key)
        {
            this._key = key;
        }

        public AgentIsolationContext? LastContext { get; private set; }

        public override ValueTask<string?> GetIsolationKeyAsync(
            AgentIsolationContext context,
            CancellationToken cancellationToken = default)
        {
            this.LastContext = context;
            return new ValueTask<string?>(this._key);
        }
    }

    /// <summary>
    /// Test implementation that respects cancellation tokens.
    /// </summary>
    private sealed class TestCancellableAgentIsolationKeyProvider : AgentIsolationKeyProvider
    {
        public override async ValueTask<string?> GetIsolationKeyAsync(
            AgentIsolationContext context,
            CancellationToken cancellationToken = default)
        {
            await Task.Delay(1000, cancellationToken);
            return "key";
        }
    }

    private sealed class CustomTransportContext;

    #endregion
}
