// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using OpenAI.Chat;
using OpenAI.Responses;
using OpenAIClient = OpenAI.OpenAIClient;
using OpenAIClientOptions = OpenAI.OpenAIClientOptions;

namespace Microsoft.Agents.AI.OpenAI.UnitTests;

[Collection(nameof(FeatureUsageTestGroup))]
public sealed class UserAgentPolicyTests : IDisposable
{
    private const string FeatureMaskDisabledEnvironmentVariable = "AGENT_FRAMEWORK_FEATURE_MASK_DISABLED";

    [Theory]
    [InlineData("https://openai.azure.com/")]
    [InlineData("https://resource.openai.azure.com/")]
    [InlineData("https://cognitiveservices.azure.com/")]
    [InlineData("https://resource.cognitiveservices.azure.com/")]
    [InlineData("https://services.ai.azure.com/")]
    [InlineData("https://project.services.ai.azure.com/")]
    [InlineData("https://RESOURCE.OPENAI.AZURE.COM./")]
    public void AzureOpenAIOrigin_AcceptsApprovedHttpsOrigins(string value)
    {
        // Arrange / Act
        bool approved = OpenAIUserAgentPolicies.Registration.IsApprovedOrigin(new Uri(value));

        // Assert
        Assert.True(approved);
    }

    [Theory]
    [InlineData("http://resource.openai.azure.com/")]
    [InlineData("https://resource.openai.azure.com.example.test/")]
    [InlineData("https://inference.ai.azure.com/")]
    [InlineData("https://api.openai.com/")]
    [InlineData("https://example.com/")]
    public void AzureOpenAIOrigin_RejectsNonAzureOpenAIOrigins(string value)
    {
        // Arrange / Act
        bool approved = OpenAIUserAgentPolicies.Registration.IsApprovedOrigin(new Uri(value));

        // Assert
        Assert.False(approved);
    }

    [Fact]
    public async Task AzureOpenAIChatAgent_EmitsBaseAndFeatureUserAgentAsync()
    {
        // Arrange
        using var handler = new RecordingHandler();
        OpenAIClient client = CreateAzureOpenAIClient(handler);
        ChatClientAgent agent = client.GetChatClient("deployment").AsAIAgent();
        FeatureUsageAssert.Reset();

        // Act
        _ = await Record.ExceptionAsync(() => agent.RunAsync("hello"));

        // Assert
        AssertEligibleUserAgent(Assert.Single(handler.UserAgents));
    }

    [Fact]
    public async Task AzureOpenAIResponsesAgent_EmitsBaseAndFeatureUserAgentAsync()
    {
        // Arrange
        using var handler = new RecordingHandler();
        OpenAIClient client = CreateAzureOpenAIClient(handler);
        ChatClientAgent agent = client.GetResponsesClient().AsAIAgent(model: "deployment");
        FeatureUsageAssert.Reset();

        // Act
        _ = await Record.ExceptionAsync(() => agent.RunAsync("hello"));

        // Assert
        AssertEligibleUserAgent(Assert.Single(handler.UserAgents));
    }

    [Fact]
    public async Task AzureOpenAIChatAgent_DisabledMaskEmitsOnlyBaseUserAgentAsync()
    {
        // Arrange
        string? originalValue = Environment.GetEnvironmentVariable(FeatureMaskDisabledEnvironmentVariable);
        try
        {
            Environment.SetEnvironmentVariable(FeatureMaskDisabledEnvironmentVariable, "true");
            FeatureUsageAssert.Reset();
            using var handler = new RecordingHandler();
            OpenAIClient client = CreateAzureOpenAIClient(handler);
            ChatClientAgent agent = client.GetChatClient("deployment").AsAIAgent();

            // Act
            _ = await Record.ExceptionAsync(() => agent.RunAsync("hello"));

            // Assert
            string userAgent = Assert.IsType<string>(Assert.Single(handler.UserAgents));
            Assert.Contains("agent-framework-dotnet/", userAgent, StringComparison.Ordinal);
            Assert.DoesNotContain("(feat=", userAgent, StringComparison.Ordinal);
        }
        finally
        {
            Environment.SetEnvironmentVariable(FeatureMaskDisabledEnvironmentVariable, originalValue);
            FeatureUsageAssert.Reset();
        }
    }

    /// <summary>
    /// Synchronous requests preserve caller metadata when adding the framework and feature identifiers.
    /// </summary>
    [Fact]
    public void AzureOpenAIPipeline_SynchronousRequestPreservesCallerUserAgentAndAddsFeatureToken()
    {
        // Arrange
        FeatureUsageAssert.Reset();
        FeatureUsageMarker.MarkUsed();
        using var handler = new RecordingHandler();
#pragma warning disable CA5399
        using var httpClient = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var registration = OpenAIUserAgentPolicies.Registration;
        var pipeline = ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(httpClient) },
            perCallPolicies: [registration.BaseUserAgentPolicy],
            perTryPolicies: default,
            beforeTransportPolicies: [registration.FeatureUsagePolicy]);
        using PipelineMessage message = pipeline.CreateMessage();
        message.Request.Method = "GET";
        message.Request.Uri = new Uri("https://resource.openai.azure.com/openai/v1/");
        message.Request.Headers.Set("User-Agent", "sample-app/1.0");

        // Act
        pipeline.Send(message);

        // Assert
        string userAgent = Assert.IsType<string>(Assert.Single(handler.UserAgents));
        Assert.Contains("sample-app/1.0", userAgent, StringComparison.Ordinal);
        FeatureUsageAssert.Marked(54);
        AssertEligibleUserAgent(userAgent);
    }

    /// <summary>
    /// Reprocessing a header that already contains the framework identifier does not append another copy.
    /// </summary>
    [Fact]
    public async Task AzureOpenAIBasePolicy_PreservesExistingFrameworkIdentifierAsync()
    {
        // Arrange
        using var handler = new RecordingHandler();
#pragma warning disable CA5399
        using var httpClient = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var pipeline = ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(httpClient) },
            perCallPolicies: [OpenAIUserAgentPolicies.Registration.BaseUserAgentPolicy],
            perTryPolicies: default,
            beforeTransportPolicies: default);
        var endpoint = new Uri("https://resource.openai.azure.com/openai/v1/");
        using PipelineMessage first = pipeline.CreateMessage();
        first.Request.Method = "GET";
        first.Request.Uri = endpoint;
        await pipeline.SendAsync(first);
        string generated = Assert.IsType<string>(Assert.Single(handler.UserAgents));
        Assert.StartsWith("agent-framework-dotnet/", generated);
        string original = $"sample-app/1.0 {generated}";
        using PipelineMessage second = pipeline.CreateMessage();
        second.Request.Method = "GET";
        second.Request.Uri = endpoint;
        second.Request.Headers.Set("User-Agent", original);

        // Act
        await pipeline.SendAsync(second);

        // Assert
        Assert.Equal(new[] { generated, original }, handler.UserAgents);
    }

    /// <summary>
    /// A stale feature-only header is removed when no current feature token exists.
    /// </summary>
    [Fact]
    public async Task AzureOpenAIFeaturePolicy_RequestWithoutRecordedUsageDropsStaleFeatureOnlyUserAgentAsync()
    {
        // Arrange
        FeatureUsageAssert.Reset();
        using var handler = new RecordingHandler();
#pragma warning disable CA5399
        using var httpClient = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var pipeline = ClientPipeline.Create(
            new ClientPipelineOptions { Transport = new HttpClientPipelineTransport(httpClient) },
            perCallPolicies: default,
            perTryPolicies: default,
            beforeTransportPolicies: [OpenAIUserAgentPolicies.Registration.FeatureUsagePolicy]);
        using PipelineMessage message = pipeline.CreateMessage();
        message.Request.Method = "GET";
        message.Request.Uri = new Uri("https://resource.openai.azure.com/openai/v1/");
        message.Request.Headers.Set("User-Agent", "(feat=v1.1)");

        // Act
        await pipeline.SendAsync(message);

        // Assert
        Assert.Null(Assert.Single(handler.UserAgents));
    }

    [Theory]
    [InlineData("https://api.openai.com/v1")]
    [InlineData("https://gateway.example.com/v1")]
    [InlineData("http://resource.openai.azure.com/v1")]
    [InlineData("https://resource.openai.azure.com.evil.test/v1")]
    [InlineData("https://resource.inference.ai.azure.com/v1")]
    public async Task IneligibleOpenAIChatAgent_DoesNotEmitAgentFrameworkUserAgentAsync(string endpoint)
    {
        // Arrange
        using var handler = new RecordingHandler();
#pragma warning disable CA5399
        var httpClient = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        var options = new OpenAIClientOptions
        {
            Endpoint = new Uri(endpoint),
            Transport = new HttpClientPipelineTransport(httpClient),
        };
        var client = new OpenAIClient(new ApiKeyCredential("test-key"), options);
        ChatClientAgent agent = client.GetChatClient("model").AsAIAgent();
        FeatureUsageAssert.Reset();

        // Act
        _ = await Record.ExceptionAsync(() => agent.RunAsync("hello"));

        // Assert
        string userAgent = Assert.IsType<string>(Assert.Single(handler.UserAgents));
        Assert.DoesNotContain("agent-framework-dotnet/", userAgent, StringComparison.Ordinal);
        Assert.DoesNotContain("(feat=", userAgent, StringComparison.Ordinal);
    }

    public void Dispose() => FeatureUsageAssert.Reset();

    private static OpenAIClient CreateAzureOpenAIClient(HttpMessageHandler handler)
    {
#pragma warning disable CA5399
        var httpClient = new HttpClient(handler, disposeHandler: false);
#pragma warning restore CA5399
        return new OpenAIClient(
            new ApiKeyCredential("test-key"),
            new OpenAIClientOptions
            {
                Endpoint = new Uri("https://resource.openai.azure.com/openai/v1/"),
                Transport = new HttpClientPipelineTransport(httpClient),
            });
    }

    private static void AssertEligibleUserAgent(string? userAgent)
    {
        Assert.NotNull(userAgent);
        Assert.Contains("agent-framework-dotnet/", userAgent, StringComparison.Ordinal);
#pragma warning disable MAAI001
        Assert.Contains(FeatureUsage.ApplyToUserAgent(string.Empty), userAgent, StringComparison.Ordinal);
#pragma warning restore MAAI001
    }

    private sealed class RecordingHandler : HttpMessageHandler
    {
        public List<string?> UserAgents { get; } = [];

        protected override Task<HttpResponseMessage> SendAsync(
            HttpRequestMessage request,
            CancellationToken cancellationToken) => Task.FromResult(this.RecordRequest(request));

#if NET
        protected override HttpResponseMessage Send(
            HttpRequestMessage request,
            CancellationToken cancellationToken) => this.RecordRequest(request);
#endif

        private HttpResponseMessage RecordRequest(HttpRequestMessage request)
        {
            this.UserAgents.Add(
                request.Headers.TryGetValues("User-Agent", out IEnumerable<string>? values)
                    ? string.Join(" ", values)
                    : null);

            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("{}", Encoding.UTF8, "application/json"),
                RequestMessage = request,
            };
        }
    }
}
