// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using Azure.AI.AgentServer.Responses;
using Azure.AI.Extensions.OpenAI;
using Moq;
using OpenAI.Responses;

namespace Microsoft.Agents.AI.Foundry.Hosting.Responses.UnitTests;

public class OAuthConsentEmissionTests
{
    private static ResponseEventStream CreateTestStream()
    {
        var mockContext = new Mock<ResponseContext>("resp_" + new string('0', 46)) { CallBase = true };
        var request = new CreateResponseOptions { Model = "test-model" };
        return new ResponseEventStream(mockContext.Object, request);
    }

    [Fact]
    public void EmitOAuthConsentRequest_EmitsOAuthConsentRequestItem_NotMcpApproval()
    {
        // Arrange
        const string ConsentUrl = "https://login.microsoftonline.com/consent?data=abc";
        const string ServerLabel = "outlook_mail";
        var stream = CreateTestStream();

        // Act: emit the consent request (added → done).
        List<StreamingResponseUpdate> events =
            AgentFrameworkResponseHandler.EmitOAuthConsentRequest(stream, ServerLabel, ConsentUrl).ToList();

        // Assert: exactly an output_item.added followed by output_item.done, carrying an
        // oauth_consent_request item with the consent link and server label. A valid wire id is
        // required by AddOutputItem; if the generated id were malformed this call would have thrown.
        Assert.Equal(2, events.Count);
        var added = Assert.IsType<StreamingResponseOutputItemAddedUpdate>(events[0]);
        var done = Assert.IsType<StreamingResponseOutputItemDoneUpdate>(events[1]);

        var addedItem = Assert.IsType<OAuthConsentRequestResponseItem>(added.Item);
        Assert.Equal(new Uri(ConsentUrl), addedItem.ConsentLink);
        Assert.Equal(ServerLabel, addedItem.ServerLabel);
        Assert.StartsWith("oacr_", addedItem.Id);

        var doneItem = Assert.IsType<OAuthConsentRequestResponseItem>(done.Item);
        Assert.Equal(addedItem.Id, doneItem.Id);
    }

    [Fact]
    public void EmitOAuthConsentRequest_ConfiguredOriginAllowlist_AllowsMatchingOrigin()
    {
        // Arrange
        const string ConsentUrl = "https://auth.example.com/authorize?state=1";
        var stream = CreateTestStream();
        var policy = new OAuthConsentLinkPolicy([new Uri("https://auth.example.com")]);

        // Act
        List<StreamingResponseUpdate> events =
            AgentFrameworkResponseHandler.EmitOAuthConsentRequest(
                stream,
                "outlook_mail",
                ConsentUrl,
                policy).ToList();

        // Assert
        Assert.Equal(2, events.Count);
    }

    [Fact]
    public void EmitOAuthConsentRequest_ConfiguredOriginAllowlist_RejectsOtherOrigin()
    {
        // Arrange
        var stream = CreateTestStream();
        var policy = new OAuthConsentLinkPolicy([new Uri("https://auth.example.com")]);

        // Act
        void Emit()
        {
            var events = AgentFrameworkResponseHandler.EmitOAuthConsentRequest(
                stream,
                "outlook_mail",
                "https://other.example.com/authorize",
                policy).ToList();
            Assert.Empty(events);
        }

        // Assert
        Assert.Throws<InvalidOperationException>(Emit);
    }

    [Theory]
    [InlineData("http://external.example/authorize")]
    [InlineData("javascript:alert(1)")]
    public void EmitOAuthConsentRequest_NullPolicy_StillRejectsInvalidLink(string consentUrl)
    {
        // Arrange: a null policy still applies absolute HTTPS URL validation.
        var stream = CreateTestStream();

        // Act
        void Emit()
        {
            var events = AgentFrameworkResponseHandler.EmitOAuthConsentRequest(
                stream,
                "outlook_mail",
                consentUrl).ToList();
            Assert.Empty(events);
        }

        // Assert
        Assert.Throws<InvalidOperationException>(Emit);
    }
}
