// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Threading;
using System.Threading.Tasks;
using Azure.AI.Extensions.OpenAI;
using Microsoft.Agents.AI.Foundry.UnitTests.StandInOpenAI;
using Microsoft.Extensions.AI;
using OpenAI.Decisions;

#pragma warning disable OPENAI001 // The OpenAI Decisions API is experimental.
#pragma warning disable MEAI001 // The MEAI decision API is experimental.

namespace Microsoft.Agents.AI.Foundry.UnitTests
{
    /// <summary>
    /// Verifies that <see cref="ProjectDecisionsClientExtensions.AsIDecisionClient{TDecisionsClient}"/> yields
    /// to a non-generic <c>AsIDecisionClient(this DecisionsClient, ...)</c> overload imported at the same scope
    /// without CS0121 overload ambiguity.
    /// </summary>
    public sealed class ProjectDecisionsClientDisambiguationTests
    {
        private static readonly Uri s_projectEndpoint = new("https://test.services.ai.azure.com/api/projects/test");

        [Fact]
        public void DecisionsClient_AsIDecisionClient_PrefersNonGenericOverloadWithoutAmbiguity()
        {
            // Arrange
            DecisionsClient decisionsClient = new ProjectOpenAIClient(s_projectEndpoint, new FakeAuthenticationTokenProvider())
                .GetDecisionsClient();

            // Act: both Azure.AI.Extensions.OpenAI (generic Foundry overload) and StandInOpenAI (non-generic overload)
            // are imported at file scope; compilation without CS0121 proves no ambiguity and selects the non-generic overload.
            using IDecisionClient client = decisionsClient.AsIDecisionClient("gpt-6-luna");

            // Assert
            Assert.IsType<NonGenericSentinelDecisionClient>(client);
        }
    }
}

namespace Microsoft.Agents.AI.Foundry.UnitTests.StandInOpenAI
{
    internal static class NonGenericOpenAIExtensionsStandIn
    {
        public static IDecisionClient AsIDecisionClient(this DecisionsClient decisionsClient, string? defaultModelId = null) =>
            new NonGenericSentinelDecisionClient(decisionsClient, defaultModelId);
    }

    internal sealed class NonGenericSentinelDecisionClient(DecisionsClient inner, string? defaultModelId) : IDecisionClient
    {
        public DecisionsClient Inner { get; } = inner;

        public string? DefaultModelId { get; } = defaultModelId;

        public Task<DecisionResponse> GetDecisionAsync(DecisionRequest request, DecisionOptions? options = null, CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();

        public object? GetService(Type serviceType, object? serviceKey = null) => null;

        public void Dispose()
        {
        }
    }
}
