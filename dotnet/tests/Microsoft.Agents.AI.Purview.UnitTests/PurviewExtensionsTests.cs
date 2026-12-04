// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Azure.Core;
using Microsoft.Agents.AI.Purview.Models.Common;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Caching.Distributed;
using Microsoft.Extensions.Caching.Memory;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.Options;
using Moq;

namespace Microsoft.Agents.AI.Purview.UnitTests;

/// <summary>Tests the behavior of the public Purview composition entry points.</summary>
public sealed class PurviewExtensionsTests
{
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task ChatComposition_ObservesTenantBillingStateBeforeCallingModelAsync(bool useBuilder)
    {
        // Arrange
        var (settings, cache, credential, message) = await CreateUnlicensedTenantAsync();
        var model = new Mock<IChatClient>(MockBehavior.Strict);
        model.Setup(x => x.Dispose());
        using var client = useBuilder
            ? model.Object.AsBuilder().WithPurview(credential, settings, cache: cache).Build()
            : PurviewExtensions.PurviewChatMiddleware(credential, settings, cache: cache)(model.Object);

        // Act
        var error = await Assert.ThrowsAsync<PurviewPaymentRequiredException>(() => client.GetResponseAsync([message]));

        // Assert
        Assert.Equal("Billing is not enabled for this tenant.", error.Message);
        model.VerifyNoOtherCalls();
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task AgentComposition_ObservesTenantBillingStateBeforeCallingModelAsync(bool useBuilder)
    {
        // Arrange
        var (settings, cache, credential, message) = await CreateUnlicensedTenantAsync();
        var model = new Mock<IChatClient>();
        AIAgent innerAgent = new ChatClientAgent(model.Object);
        AIAgent agent = useBuilder
            ? innerAgent.AsBuilder().WithPurview(credential, settings, NullLogger.Instance, cache).Build()
            : PurviewExtensions.PurviewAgentMiddleware(credential, settings, NullLogger.Instance, cache)(innerAgent);
        using var cleanup = (IDisposable)agent;
        var session = await agent.CreateSessionAsync();
        var serializedSession = await agent.SerializeSessionAsync(session);
        var restoredSession = await agent.DeserializeSessionAsync(serializedSession);

        // Act
        var error = useBuilder
            ? await Assert.ThrowsAsync<PurviewPaymentRequiredException>(() => agent.RunAsync(message, restoredSession))
            : await Assert.ThrowsAsync<PurviewPaymentRequiredException>(async () =>
            {
                await foreach (var _ in agent.RunStreamingAsync(message, restoredSession))
                {
                    Assert.Fail("A rejected prompt must not produce response updates.");
                }
            });

        // Assert
        Assert.Equal("Billing is not enabled for this tenant.", error.Message);
        model.Verify(x => x.GetResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions>(), It.IsAny<CancellationToken>()), Times.Never);
        model.Verify(x => x.GetStreamingResponseAsync(It.IsAny<IEnumerable<ChatMessage>>(), It.IsAny<ChatOptions>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    [Fact]
    public async Task ChatMiddleware_WithoutCustomCache_RespectsFailClosedConfigurationAsync()
    {
        // Arrange
        var credential = new Mock<TokenCredential>(MockBehavior.Strict);
        credential.Setup(x => x.GetTokenAsync(It.IsAny<TokenRequestContext>(), It.IsAny<CancellationToken>()))
            .ThrowsAsync(new PurviewAuthenticationException("Credential unavailable."));
        var model = new Mock<IChatClient>(MockBehavior.Strict);
        model.Setup(x => x.Dispose());
        using var client = PurviewExtensions.PurviewChatMiddleware(credential.Object, new PurviewSettings("TestApp"))(model.Object);

        // Act
        var error = await Assert.ThrowsAsync<PurviewAuthenticationException>(() => client.GetResponseAsync([new(ChatRole.User, "Synthetic prompt")]));

        // Assert
        Assert.Equal("Credential unavailable.", error.Message);
        model.VerifyNoOtherCalls();
    }

    private static async Task<(PurviewSettings Settings, IDistributedCache Cache, TokenCredential Credential, ChatMessage Message)> CreateUnlicensedTenantAsync()
    {
        const string Tenant = "test-tenant";
        var settings = new PurviewSettings("TestApp") { TenantId = Tenant, MaxConcurrentJobConsumers = 1 };
        var cache = new MemoryDistributedCache(Options.Create(new MemoryDistributedCacheOptions()));
        await new CacheProvider(cache, settings).SetAsync(
            new PaymentRequiredCacheKey(Tenant), new PaymentRequiredCacheEntry("Billing is not enabled for this tenant."), CancellationToken.None);
        var credential = new Mock<TokenCredential>(MockBehavior.Strict);
        string payload = Convert.ToBase64String(Encoding.UTF8.GetBytes("""{"idtyp":"app","tid":"test-tenant","appid":"test-app"}""")).TrimEnd('=');
        credential.SetupSequence(x => x.GetTokenAsync(It.Is<TokenRequestContext>(c => c.TenantId == Tenant), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new AccessToken($"header.{payload}.signature", DateTimeOffset.MaxValue))
            .ThrowsAsync(new InvalidOperationException("The billing cache must prevent requests to Graph."));
        var message = new ChatMessage(ChatRole.User, "Synthetic prompt");
        message.SetUserId(Guid.Parse("00000000-0000-0000-0000-000000000001"));
        return (settings, cache, credential.Object, message);
    }
}
