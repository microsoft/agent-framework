// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Threading.Tasks;
using Foundry.Hosting.IntegrationTests.Fixtures;
using Microsoft.Agents.AI.Foundry;

namespace Foundry.Hosting.IntegrationTests;

/// <summary>
/// End-to-end test for the per-user OAuth toolbox consent flow. The hosted container pre-registers a
/// Foundry toolbox whose tool source needs per-user OAuth consent; invoking the agent must surface an
/// <c>oauth_consent_request</c> (carrying a consent link) to the consumer instead of silently running
/// without the tool, and the container must stay routable (no 424) despite the consent-gated toolbox.
/// </summary>
[Trait("Category", "FoundryHostedAgents")]
public sealed class ToolboxOAuthConsentHostedAgentTests(ToolboxOAuthConsentHostedAgentFixture fixture)
    : IClassFixture<ToolboxOAuthConsentHostedAgentFixture>
{
    private readonly ToolboxOAuthConsentHostedAgentFixture _fixture = fixture;

    [Fact(Skip = "Pending TestContainer build, a consent-gated toolbox in the IT project, and end to end smoke (step 5).")]
    public async Task ToolRequiringConsent_SurfacesOAuthConsentRequestToConsumerAsync()
    {
        // Arrange: the agent is backed by a pre-registered toolbox whose tool source requires
        // per-user OAuth consent (the fixture provisioned it, the container stayed routable).
        var agent = this._fixture.Agent;

        // Act: ask for something that needs the OAuth-protected tool. The toolbox proxy returns
        // CONSENT_REQUIRED for the (unconsented) caller, which the hosted agent surfaces as an
        // oauth_consent_request output item and marks the response incomplete.
        var response = await agent.RunAsync(
            "Use the OAuth-protected tool to act on my behalf. List my pull requests.");

        // Assert: the consumer captured a typed FoundryOAuthConsentRequestContent carrying a
        // validated HTTPS consent link, mirroring how the Hosted-Toolbox-AuthPaths REPL client detects it.
        var consentRequest = response.Messages
            .SelectMany(m => m.Contents)
            .OfType<FoundryOAuthConsentRequestContent>()
            .FirstOrDefault();

        Assert.NotNull(consentRequest);
        Assert.Equal(Uri.UriSchemeHttps, consentRequest!.ConsentLink.Scheme);
    }
}
