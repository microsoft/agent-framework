// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Microsoft.Extensions.AI;
using OpenAI.Responses;
using AgentReference = Azure.AI.Extensions.OpenAI.AgentReference;

#pragma warning disable OPENAI001, AAIP002, SCME0001

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Unit tests for typed surfacing of Foundry <c>oauth_consent_request</c> response items as
/// <see cref="FoundryOAuthConsentRequestContent"/> across non-streaming and streaming paths.
/// </summary>
public sealed class FoundryOAuthConsentTests
{
    private const string ValidConsentUrl = "https://consent.example.com/authorize?state=token123";

    #region Non-streaming

    [Fact]
    public async Task GetResponseAsync_SurfacesOAuthConsentRequestContent_AndNormalizesRawRepresentationAsync()
    {
        // Arrange
        const string ResponseId = "resp_nonstream_001";
        string responseJson = CreateNonStreamingResponseJson(
            responseId: ResponseId,
            outputItemsJson: $$"""
                [
                  {
                    "id": "oauthcr_001",
                    "type": "oauth_consent_request",
                    "consent_link": "{{ValidConsentUrl}}",
                    "server_label": "github-mcp"
                  }
                ]
                """);

        using var httpHandler = CreateResponsesHandler(responseJson, mediaType: "application/json");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        AgentResponse response = await agent.RunAsync("List my pull requests.");

        // Assert
        Assert.Equal(ResponseId, response.ResponseId);
        List<AIContent> allContents = response.Messages.SelectMany(m => m.Contents).ToList();
        FoundryOAuthConsentRequestContent consent = Assert.Single(allContents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.DoesNotContain(allContents, c => c.GetType() == typeof(AIContent));

        Assert.Equal("oauthcr_001", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("github-mcp", consent.ServerLabel);
        Assert.Equal(ResponseId, consent.ResponseId);

        // RawRepresentation is normalized to the public Azure SDK type and stays ModelReaderWriter-serializable.
        OAuthConsentRequestResponseItem rawItem = Assert.IsType<OAuthConsentRequestResponseItem>(consent.RawRepresentation);
        Assert.Equal("oauthcr_001", rawItem.Id);
        Assert.Equal(new Uri(ValidConsentUrl), rawItem.ConsentLink);
        Assert.Equal("github-mcp", rawItem.ServerLabel);

        BinaryData serialized = ModelReaderWriter.Write(rawItem, ModelReaderWriterOptions.Json);
        using JsonDocument doc = JsonDocument.Parse(serialized);
        Assert.Equal("oauth_consent_request", doc.RootElement.GetProperty("type").GetString());
        Assert.Equal(ValidConsentUrl, doc.RootElement.GetProperty("consent_link").GetString());
    }

    [Fact]
    public async Task GetResponseAsync_PrefersItemResponseId_AndPreservesMixedAndMultipleItemsAsync()
    {
        // Arrange
        const string EnvelopeResponseId = "resp_envelope_002";
        const string ItemResponseId = "resp_item_override_002";
        const string SecondConsentUrl = "https://login.example.org/oauth?scope=mail.read";

        string responseJson = CreateNonStreamingResponseJson(
            responseId: EnvelopeResponseId,
            outputItemsJson: $$"""
                [
                  {
                    "id": "msg_001",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [
                      {
                        "type": "output_text",
                        "annotations": [],
                        "logprobs": [],
                        "text": "Please sign in first."
                      }
                    ]
                  },
                  {
                    "id": "oauthcr_first",
                    "type": "oauth_consent_request",
                    "consent_link": "{{ValidConsentUrl}}",
                    "server_label": "github",
                    "response_id": "{{ItemResponseId}}"
                  },
                  {
                    "type": "oauth_consent_request",
                    "consent_link": "{{SecondConsentUrl}}"
                  }
                ]
                """);

        using var httpHandler = CreateResponsesHandler(responseJson, mediaType: "application/json");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        AgentResponse response = await agent.RunAsync("Run both tools.");

        // Assert
        Assert.Equal("Please sign in first.", response.Text);

        List<FoundryOAuthConsentRequestContent> consents = response.Messages
            .SelectMany(m => m.Contents)
            .OfType<FoundryOAuthConsentRequestContent>()
            .ToList();

        Assert.Equal(2, consents.Count);

        Assert.Equal("oauthcr_first", consents[0].RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consents[0].ConsentLink);
        Assert.Equal("github", consents[0].ServerLabel);
        Assert.Equal(ItemResponseId, consents[0].ResponseId);
        OAuthConsentRequestResponseItem rawFirst = Assert.IsType<OAuthConsentRequestResponseItem>(consents[0].RawRepresentation);
        Assert.Equal(ItemResponseId, rawFirst.ResponseId);

        Assert.Null(consents[1].RequestId);
        Assert.Equal(new Uri(SecondConsentUrl), consents[1].ConsentLink);
        Assert.Null(consents[1].ServerLabel);
        Assert.Equal(EnvelopeResponseId, consents[1].ResponseId);
    }

    [Theory]
    [InlineData("\"http://insecure.example.com/auth\"")]
    [InlineData("\"javascript:alert(1)\"")]
    [InlineData("\"https:///missing-host\"")]
    [InlineData("\"https://user:pass@consent.example.com/auth\"")]
    [InlineData("\"https://consent.example.com\\\\auth\"")]
    [InlineData("\"https://consent.example.com/auth with space\"")]
    [InlineData("\"\"")]
    [InlineData("null")]
    public async Task GetResponseAsync_DropsInvalidConsentLinksAsync(string consentLinkJsonLiteral)
    {
        // Arrange
        string responseJson = CreateNonStreamingResponseJson(
            responseId: "resp_invalid_link",
            outputItemsJson: $$"""
                [
                  {
                    "id": "oauthcr_bad",
                    "type": "oauth_consent_request",
                    "consent_link": {{consentLinkJsonLiteral}},
                    "server_label": "untrusted-mcp"
                  }
                ]
                """);

        using var httpHandler = CreateResponsesHandler(responseJson, mediaType: "application/json");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        AgentResponse response = await agent.RunAsync("Trigger consent.");

        // Assert
        List<AIContent> allContents = response.Messages.SelectMany(m => m.Contents).ToList();
        Assert.Empty(allContents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.DoesNotContain(allContents, c => c.GetType() == typeof(AIContent));
    }

    #endregion

    #region Streaming

    [Fact]
    public async Task RunStreamingAsync_OutputItemAddedAndDone_SurfacesSingleTypedConsentContentAsync()
    {
        // Arrange
        const string ResponseId = "resp_stream_paired";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 1, 0, "oauthcr_stream_1", ValidConsentUrl, "foundry-toolbox")),
            ("response.output_item.done", CreateOutputItemEventJson("response.output_item.done", 2, 0, "oauthcr_stream_1", ValidConsentUrl, "foundry-toolbox")),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 3, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("List my calendar events."))
        {
            updates.Add(update);
        }

        // Assert: exactly one consent content across all updates, surfaced on output_item.done.
        List<AgentResponseUpdate> consentUpdates = updates
            .Where(u => u.Contents.OfType<FoundryOAuthConsentRequestContent>().Any())
            .ToList();

        AgentResponseUpdate consentUpdate = Assert.Single(consentUpdates);
        Assert.Equal(ChatRole.Assistant, consentUpdate.Role);
        Assert.Equal(ResponseId, consentUpdate.ResponseId);

        FoundryOAuthConsentRequestContent consent = Assert.Single(consentUpdate.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_stream_1", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("foundry-toolbox", consent.ServerLabel);
        Assert.Equal(ResponseId, consent.ResponseId);

        OAuthConsentRequestResponseItem rawItem = Assert.IsType<OAuthConsentRequestResponseItem>(consent.RawRepresentation);
        Assert.Equal("oauthcr_stream_1", rawItem.Id);
        Assert.Equal(new Uri(ValidConsentUrl), rawItem.ConsentLink);

        ChatResponseUpdate chatUpdate = Assert.IsType<ChatResponseUpdate>(consentUpdate.RawRepresentation);
        Assert.IsType<StreamingResponseOutputItemDoneUpdate>(chatUpdate.RawRepresentation);

        // Coalescing updates via ToAgentResponse preserves the typed content with no stray base AIContent.
        AgentResponse coalesced = updates.ToAgentResponse();
        List<AIContent> coalescedContents = coalesced.Messages.SelectMany(m => m.Contents).ToList();
        Assert.Single(coalescedContents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.DoesNotContain(coalescedContents, c => c.GetType() == typeof(AIContent));
    }

    [Fact]
    public async Task RunStreamingAsync_OutputItemDoneOnly_SurfacesTypedConsentContentAsync()
    {
        // Arrange
        const string ResponseId = "resp_stream_done_only";
        const string ItemResponseId = "resp_item_stream_done";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.done", CreateOutputItemEventJson("response.output_item.done", 1, 0, "oauthcr_done_1", ValidConsentUrl, "sharepoint-mcp", ItemResponseId)),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 2, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Search SharePoint."))
        {
            updates.Add(update);
        }

        // Assert
        List<FoundryOAuthConsentRequestContent> consents = updates
            .SelectMany(u => u.Contents)
            .OfType<FoundryOAuthConsentRequestContent>()
            .ToList();

        FoundryOAuthConsentRequestContent consent = Assert.Single(consents);
        Assert.Equal("oauthcr_done_1", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("sharepoint-mcp", consent.ServerLabel);
        Assert.Equal(ItemResponseId, consent.ResponseId);
        Assert.IsType<OAuthConsentRequestResponseItem>(consent.RawRepresentation);
    }

    [Fact]
    public async Task RunStreamingAsync_OutputItemAddedOnly_FlushesConsentBeforeTerminalEventAsync()
    {
        // Arrange: service emits response.output_item.added without response.output_item.done.
        const string ResponseId = "resp_stream_added_only";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 1, 0, "oauthcr_added_1", ValidConsentUrl, "calendar-mcp")),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 2, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Read calendar."))
        {
            updates.Add(update);
        }

        // Assert
        int consentIndex = updates.FindIndex(u => u.Contents.OfType<FoundryOAuthConsentRequestContent>().Any());
        int incompleteIndex = updates.FindIndex(u => u.RawRepresentation is ChatResponseUpdate { RawRepresentation: StreamingResponseIncompleteUpdate });

        Assert.True(consentIndex >= 0, "Expected flushed consent update.");
        Assert.True(incompleteIndex > consentIndex, "Expected consent update to be flushed before response.incomplete.");

        AgentResponseUpdate consentUpdate = updates[consentIndex];
        Assert.Equal(ChatRole.Assistant, consentUpdate.Role);
        Assert.Equal(ResponseId, consentUpdate.ResponseId);

        FoundryOAuthConsentRequestContent consent = Assert.Single(consentUpdate.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_added_1", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("calendar-mcp", consent.ServerLabel);
        Assert.Equal(ResponseId, consent.ResponseId);
        Assert.IsType<OAuthConsentRequestResponseItem>(consent.RawRepresentation);
    }

    [Fact]
    public async Task RunStreamingAsync_TopLevelOAuthConsentRequestedEvent_SurfacesTypedConsentContentAsync()
    {
        // Arrange: unknown top-level SSE event (response.oauth_consent_requested).
        const string ResponseId = "resp_stream_top_level";
        string topLevelEventJson = $$"""
            {
              "type": "response.oauth_consent_requested",
              "sequence_number": 1,
              "id": "oauthcr_event_1",
              "consent_link": "{{ValidConsentUrl}}",
              "server_label": "graph-mcp"
            }
            """;

        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.oauth_consent_requested", topLevelEventJson),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 2, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Send email."))
        {
            updates.Add(update);
        }

        // Assert
        AgentResponseUpdate consentUpdate = Assert.Single(updates, u => u.Contents.OfType<FoundryOAuthConsentRequestContent>().Any());
        Assert.Equal(ChatRole.Assistant, consentUpdate.Role);
        Assert.Equal(ResponseId, consentUpdate.ResponseId);

        FoundryOAuthConsentRequestContent consent = Assert.Single(consentUpdate.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_event_1", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("graph-mcp", consent.ServerLabel);
        Assert.Equal(ResponseId, consent.ResponseId);
        Assert.IsAssignableFrom<StreamingResponseUpdate>(consent.RawRepresentation);
    }

    [Fact]
    public async Task RunStreamingAsync_InvalidConsentLink_IsDroppedAsync()
    {
        // Arrange
        const string ResponseId = "resp_stream_invalid";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 1, 0, "oauthcr_http", "http://insecure.example.com/auth", "bad-mcp")),
            ("response.output_item.done", CreateOutputItemEventJson("response.output_item.done", 2, 0, "oauthcr_http", "http://insecure.example.com/auth", "bad-mcp")),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 3, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Trigger invalid consent."))
        {
            updates.Add(update);
        }

        // Assert
        List<AIContent> allContents = updates.SelectMany(u => u.Contents).ToList();
        Assert.Empty(allContents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.DoesNotContain(allContents, c => c.GetType() == typeof(AIContent));
    }

    [Fact]
    public async Task RunStreamingAsync_AddedValidFollowedByDoneInvalid_DoesNotFlushStaleAddedConsentAsync()
    {
        // Arrange: done supersedes added for output_index 0; invalid done link must not fall back to added.
        const string ResponseId = "resp_stream_superseded";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 1, 0, "oauthcr_sup", ValidConsentUrl, "mcp-a")),
            ("response.output_item.done", CreateOutputItemEventJson("response.output_item.done", 2, 0, "oauthcr_sup", "http://insecure.example.com/auth", "mcp-a")),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 3, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Test superseding done."))
        {
            updates.Add(update);
        }

        // Assert
        List<AIContent> allContents = updates.SelectMany(u => u.Contents).ToList();
        Assert.Empty(allContents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.DoesNotContain(allContents, c => c.GetType() == typeof(AIContent));
    }

    [Fact]
    public async Task RunStreamingAsync_MultipleOAuthConsentItems_SurfacesAllInOrderWithoutDuplicatesAsync()
    {
        // Arrange
        const string ResponseId = "resp_stream_multi";
        const string SecondConsentUrl = "https://login.example.org/oauth?scope=files.read";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 1, 0, "oauthcr_m1", ValidConsentUrl, "github")),
            ("response.output_item.done", CreateOutputItemEventJson("response.output_item.done", 2, 0, "oauthcr_m1", ValidConsentUrl, "github")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 3, 1, "oauthcr_m2", SecondConsentUrl, "onedrive")),
            ("response.output_item.done", CreateOutputItemEventJson("response.output_item.done", 4, 1, "oauthcr_m2", SecondConsentUrl, "onedrive")),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 5, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Run both tools."))
        {
            updates.Add(update);
        }

        // Assert
        List<FoundryOAuthConsentRequestContent> consents = updates
            .SelectMany(u => u.Contents)
            .OfType<FoundryOAuthConsentRequestContent>()
            .ToList();

        Assert.Equal(2, consents.Count);
        Assert.Equal("oauthcr_m1", consents[0].RequestId);
        Assert.Equal("github", consents[0].ServerLabel);
        Assert.Equal(new Uri(ValidConsentUrl), consents[0].ConsentLink);
        Assert.Equal(ResponseId, consents[0].ResponseId);

        Assert.Equal("oauthcr_m2", consents[1].RequestId);
        Assert.Equal("onedrive", consents[1].ServerLabel);
        Assert.Equal(new Uri(SecondConsentUrl), consents[1].ConsentLink);
        Assert.Equal(ResponseId, consents[1].ResponseId);
    }

    [Fact]
    public async Task RunStreamingAsync_OutputItemAddedWithoutTerminalEvent_FlushesAtStreamEndAsync()
    {
        // Arrange: stream terminates immediately after output_item.added with neither output_item.done nor response.incomplete.
        const string ResponseId = "resp_stream_eof";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 1, 0, "oauthcr_eof_1", ValidConsentUrl, "calendar-mcp")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Read calendar."))
        {
            updates.Add(update);
        }

        // Assert
        FoundryOAuthConsentRequestContent consent = Assert.Single(
            updates.SelectMany(u => u.Contents).OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_eof_1", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("calendar-mcp", consent.ServerLabel);
        Assert.Equal(ResponseId, consent.ResponseId);
    }

    [Fact]
    public async Task RunStreamingAsync_AgentEndpointMode_SurfacesTypedConsentContentAsync()
    {
        // Arrange: Mode 3 (hosted/per-agent endpoint) path.
        const string ResponseId = "resp_hosted_ep_1";
        string ssePayload = BuildSsePayload(
            ("response.created", CreateResponseLifecycleEventJson("response.created", 0, ResponseId, "in_progress")),
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 1, 0, "oauthcr_hosted_1", ValidConsentUrl, "hosted-toolbox")),
            ("response.output_item.done", CreateOutputItemEventJson("response.output_item.done", 2, 0, "oauthcr_hosted_1", ValidConsentUrl, "hosted-toolbox")),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 3, ResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
#pragma warning disable CA2000, CA5399
        var httpClient = new HttpClient(httpHandler, disposeHandler: false);
#pragma warning restore CA2000, CA5399

        var agent = new FoundryAgent(
            agentEndpoint: new Uri("https://test.services.ai.azure.com/api/projects/myproj/agents/my-hosted-agent/endpoint/protocols/openai"),
            credential: new FakeAuthenticationTokenProvider(),
            clientOptions: new ProjectOpenAIClientOptions { Transport = new HttpClientPipelineTransport(httpClient) });

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("List my pull requests."))
        {
            updates.Add(update);
        }

        // Assert
        FoundryOAuthConsentRequestContent consent = Assert.Single(
            updates.SelectMany(u => u.Contents).OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_hosted_1", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("hosted-toolbox", consent.ServerLabel);
        Assert.Equal(ResponseId, consent.ResponseId);
        Assert.IsType<OAuthConsentRequestResponseItem>(consent.RawRepresentation);
    }

    [Fact]
    public async Task RunStreamingAsync_TopLevelOAuthConsentRequestedEventWithNestedItem_SurfacesNormalizedConsentAndResponseIdAsync()
    {
        // Arrange: no response.created event precedes the top-level event, so response_id on the event
        // must populate both the consent content and chunk metadata.
        const string EventResponseId = "resp_top_level_nested";
        string topLevelNestedEventJson = $$"""
            {
              "type": "response.oauth_consent_requested",
              "sequence_number": 0,
              "response_id": "{{EventResponseId}}",
              "item": {
                "id": "oauthcr_nested_1",
                "type": "oauth_consent_request",
                "consent_link": "{{ValidConsentUrl}}",
                "server_label": "nested-mcp"
              }
            }
            """;

        string ssePayload = BuildSsePayload(
            ("response.oauth_consent_requested", topLevelNestedEventJson),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 1, EventResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Run nested event."))
        {
            updates.Add(update);
        }

        // Assert
        AgentResponseUpdate consentUpdate = Assert.Single(updates, u => u.Contents.OfType<FoundryOAuthConsentRequestContent>().Any());
        Assert.Equal(ChatRole.Assistant, consentUpdate.Role);
        Assert.Equal(EventResponseId, consentUpdate.ResponseId);

        FoundryOAuthConsentRequestContent consent = Assert.Single(consentUpdate.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_nested_1", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("nested-mcp", consent.ServerLabel);
        Assert.Equal(EventResponseId, consent.ResponseId);
        Assert.IsType<OAuthConsentRequestResponseItem>(consent.RawRepresentation);
    }

    [Fact]
    public async Task RunStreamingAsync_OutputItemAddedBeforeResponseId_BackfillsResponseIdFromTerminalEventAsync()
    {
        // Arrange: output_item.added arrives without a prior response.created, so ResponseId is only
        // known once response.incomplete arrives and flushes the pending added consent.
        const string TerminalResponseId = "resp_terminal_backfill";
        string ssePayload = BuildSsePayload(
            ("response.output_item.added", CreateOutputItemEventJson("response.output_item.added", 0, 0, "oauthcr_backfill", ValidConsentUrl, "calendar-mcp")),
            ("response.incomplete", CreateResponseLifecycleEventJson("response.incomplete", 1, TerminalResponseId, "incomplete")));

        using var httpHandler = CreateResponsesHandler(ssePayload, mediaType: "text/event-stream");
        var agent = CreatePromptAgent(httpHandler);

        // Act
        List<AgentResponseUpdate> updates = [];
        await foreach (AgentResponseUpdate update in agent.RunStreamingAsync("Backfill response id."))
        {
            updates.Add(update);
        }

        // Assert
        AgentResponseUpdate consentUpdate = Assert.Single(updates, u => u.Contents.OfType<FoundryOAuthConsentRequestContent>().Any());
        Assert.Equal(TerminalResponseId, consentUpdate.ResponseId);

        FoundryOAuthConsentRequestContent consent = Assert.Single(consentUpdate.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_backfill", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("calendar-mcp", consent.ServerLabel);
        Assert.Equal(TerminalResponseId, consent.ResponseId);
    }

    [Fact]
    public void StreamAdapter_OutputItemDoneWithoutPlaceholderContent_FallsBackToDoneItem()
    {
        // Arrange: custom/mocked inner client surfaces StreamingResponseOutputItemDoneUpdate with empty Contents.
        const string ResponseId = "resp_done_fallback";
        string doneEventJson = CreateOutputItemEventJson(
            "response.output_item.done",
            sequenceNumber: 1,
            outputIndex: 0,
            itemId: "oauthcr_done_fallback",
            consentLink: ValidConsentUrl,
            serverLabel: "custom-mcp");

        StreamingResponseUpdate? parsed = ModelReaderWriter.Read<StreamingResponseUpdate>(
            BinaryData.FromString(doneEventJson),
            ModelReaderWriterOptions.Json);
        StreamingResponseOutputItemDoneUpdate doneUpdate = Assert.IsType<StreamingResponseOutputItemDoneUpdate>(parsed);

        var adapter = new FoundryOAuthConsentStreamAdapter();
        var chunk = new ChatResponseUpdate
        {
            ResponseId = ResponseId,
            RawRepresentation = doneUpdate,
        };

        // Act
        adapter.AdaptChunk(chunk);

        // Assert
        Assert.Equal(ChatRole.Assistant, chunk.Role);
        FoundryOAuthConsentRequestContent consent = Assert.Single(chunk.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_done_fallback", consent.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), consent.ConsentLink);
        Assert.Equal("custom-mcp", consent.ServerLabel);
        Assert.Equal(ResponseId, consent.ResponseId);
        Assert.IsType<OAuthConsentRequestResponseItem>(consent.RawRepresentation);
    }

    [Fact]
    public void StreamAdapter_PlaceholderContentWithoutDoneUpdate_AdaptsAndDeduplicatesPendingAdded()
    {
        // Arrange: an output_item.added queues a pending item, then a synthetic chunk delivers a plain
        // AIContent placeholder backed by the consent ResponseItem without StreamingResponseOutputItemDoneUpdate.
        string addedEventJson = CreateOutputItemEventJson(
            "response.output_item.added",
            sequenceNumber: 1,
            outputIndex: 0,
            itemId: "oauthcr_synthetic",
            consentLink: ValidConsentUrl,
            serverLabel: "wrapped-mcp");

        StreamingResponseUpdate? addedUpdate = ModelReaderWriter.Read<StreamingResponseUpdate>(
            BinaryData.FromString(addedEventJson),
            ModelReaderWriterOptions.Json);
        Assert.IsType<StreamingResponseOutputItemAddedUpdate>(addedUpdate);

        OAuthConsentRequestResponseItem typedItem = ModelReaderWriter.Read<OAuthConsentRequestResponseItem>(
            BinaryData.FromString($$"""
                {
                  "id": "oauthcr_synthetic",
                  "type": "oauth_consent_request",
                  "consent_link": "{{ValidConsentUrl}}",
                  "server_label": "wrapped-mcp",
                  "response_id": "resp_synthetic"
                }
                """),
            ModelReaderWriterOptions.Json,
            AzureAIExtensionsOpenAIContext.Default)!;

        var adapter = new FoundryOAuthConsentStreamAdapter();
        adapter.AdaptChunk(new ChatResponseUpdate { RawRepresentation = addedUpdate });

        var placeholderChunk = new ChatResponseUpdate(null, [new AIContent { RawRepresentation = typedItem }]);

        // Act
        adapter.AdaptChunk(placeholderChunk);
        bool hasRemainingPending = adapter.TryTakeRemainingPending(out _);

        // Assert
        Assert.False(hasRemainingPending);
        Assert.Equal(ChatRole.Assistant, placeholderChunk.Role);
        Assert.Equal("resp_synthetic", placeholderChunk.ResponseId);
        FoundryOAuthConsentRequestContent consent = Assert.Single(placeholderChunk.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal("oauthcr_synthetic", consent.RequestId);
        Assert.Same(typedItem, consent.RawRepresentation);
    }

    [Fact]
    public void Adapter_StreamEventAndTypedItemEdgeCases_HandledSafely()
    {
        // Arrange: typed and unknown output_item.done updates (consent and non-consent),
        // write-failing update, and null ResponseItem.
        string consentDoneJson = CreateOutputItemEventJson(
            "response.output_item.done",
            sequenceNumber: 1,
            outputIndex: 0,
            itemId: "oauthcr_evt_done",
            consentLink: ValidConsentUrl,
            serverLabel: "done-evt-mcp");

        StreamingResponseUpdate typedConsentDoneUpdate = ModelReaderWriter.Read<StreamingResponseUpdate>(
            BinaryData.FromString(consentDoneJson),
            ModelReaderWriterOptions.Json)!;

        const string MessageDoneJson = """
            {
              "type": "response.output_item.done",
              "sequence_number": 2,
              "output_index": 0,
              "item": {
                "id": "msg_1",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": []
              }
            }
            """;

        StreamingResponseUpdate typedMessageDoneUpdate = ModelReaderWriter.Read<StreamingResponseUpdate>(
            BinaryData.FromString(MessageDoneJson),
            ModelReaderWriterOptions.Json)!;

        StreamingResponseUpdate unknownConsentDoneUpdate = new RawStreamingResponseUpdate(
            typedConsentDoneUpdate.Kind,
            BinaryData.FromString(consentDoneJson));

        StreamingResponseUpdate unknownMessageDoneUpdate = new RawStreamingResponseUpdate(
            typedConsentDoneUpdate.Kind,
            BinaryData.FromString(MessageDoneJson));

        StreamingResponseUpdate throwingDoneUpdate = new RawStreamingResponseUpdate(
            typedConsentDoneUpdate.Kind,
            payload: null,
            throwOnWrite: true);

        OAuthConsentRequestResponseItem invalidTypedItem = ModelReaderWriter.Read<OAuthConsentRequestResponseItem>(
            BinaryData.FromString("""
                {
                  "id": "oauthcr_http_typed",
                  "type": "oauth_consent_request",
                  "consent_link": "http://insecure.example.com/auth",
                  "server_label": "bad-mcp"
                }
                """),
            ModelReaderWriterOptions.Json,
            AzureAIExtensionsOpenAIContext.Default)!;

        var invalidTypedResponse = new ChatResponse(new ChatMessage(ChatRole.Assistant, [new AIContent { RawRepresentation = invalidTypedItem }]));
        var streamAdapter = new FoundryOAuthConsentStreamAdapter();
        var nonConsentChunk = new ChatResponseUpdate { RawRepresentation = typedMessageDoneUpdate };

        // Act
        bool nullIsConsent = FoundryOAuthConsentAdapter.IsOAuthConsentRequestItem(null);
        bool createdFromTypedConsentDone = FoundryOAuthConsentAdapter.TryCreateContentFromStreamEvent(
            typedConsentDoneUpdate,
            "resp_evt_done",
            out FoundryOAuthConsentRequestContent? consentFromTypedDone);
        bool createdFromTypedMessageDone = FoundryOAuthConsentAdapter.TryCreateContentFromStreamEvent(
            typedMessageDoneUpdate,
            "resp_evt_done",
            out _);
        bool createdFromUnknownConsentDone = FoundryOAuthConsentAdapter.TryCreateContentFromStreamEvent(
            unknownConsentDoneUpdate,
            "resp_evt_unknown",
            out FoundryOAuthConsentRequestContent? consentFromUnknownDone);
        bool createdFromUnknownMessageDone = FoundryOAuthConsentAdapter.TryCreateContentFromStreamEvent(
            unknownMessageDoneUpdate,
            "resp_evt_unknown",
            out _);
        bool createdFromThrowingDone = FoundryOAuthConsentAdapter.TryCreateContentFromStreamEvent(
            throwingDoneUpdate,
            "resp_evt_throw",
            out _);
        streamAdapter.AdaptChunk(nonConsentChunk);
        FoundryOAuthConsentAdapter.AdaptResponse(invalidTypedResponse);

        // Assert
        Assert.False(nullIsConsent);
        Assert.True(createdFromTypedConsentDone);
        Assert.NotNull(consentFromTypedDone);
        Assert.Equal("oauthcr_evt_done", consentFromTypedDone!.RequestId);
        Assert.Equal("done-evt-mcp", consentFromTypedDone.ServerLabel);
        Assert.Equal("resp_evt_done", consentFromTypedDone.ResponseId);
        Assert.IsType<OAuthConsentRequestResponseItem>(consentFromTypedDone.RawRepresentation);
        Assert.False(createdFromTypedMessageDone);
        Assert.True(createdFromUnknownConsentDone);
        Assert.NotNull(consentFromUnknownDone);
        Assert.Equal("oauthcr_evt_done", consentFromUnknownDone!.RequestId);
        Assert.Equal("resp_evt_unknown", consentFromUnknownDone.ResponseId);
        Assert.IsType<OAuthConsentRequestResponseItem>(consentFromUnknownDone.RawRepresentation);
        Assert.False(createdFromUnknownMessageDone);
        Assert.False(createdFromThrowingDone);
        Assert.Empty(nonConsentChunk.Contents);
        Assert.Empty(invalidTypedResponse.Messages.SelectMany(m => m.Contents));
    }

    [Fact]
    public void Adapter_MalformedPayloadsAndNormalizationFallback_HandledSafely()
    {
        // Arrange: a non-consent ResponseItem, an oauth_consent_request item whose non-string server_label
        // causes OAuthConsentRequestResponseItem normalization to fall back to the raw item, and malformed JSON.
        ResponseItem messageItem = ResponseItem.CreateAssistantMessageItem("hello");

        ResponseItem nonStringServerLabelItem = ModelReaderWriter.Read<ResponseItem>(
            BinaryData.FromString($$"""
                {
                  "id": "oauthcr_fallback_raw",
                  "type": "oauth_consent_request",
                  "consent_link": "{{ValidConsentUrl}}",
                  "server_label": 123
                }
                """),
            ModelReaderWriterOptions.Json)!;

        // Act
        bool createdFromMessage = FoundryOAuthConsentAdapter.TryCreateContentFromResponseItem(
            messageItem,
            "resp_msg",
            out _);
        bool createdFromFallbackItem = FoundryOAuthConsentAdapter.TryCreateContentFromResponseItem(
            nonStringServerLabelItem,
            "resp_fallback",
            out FoundryOAuthConsentRequestContent? fallbackConsent);
        bool parsedArray = FoundryOAuthConsentAdapter.TryParseJsonObject(BinaryData.FromString("[]"), out JsonDocument? arrayDoc);
        bool parsedInvalid = FoundryOAuthConsentAdapter.TryParseJsonObject(BinaryData.FromString("{"), out JsonDocument? invalidDoc);

        // Assert
        Assert.False(createdFromMessage);
        Assert.True(createdFromFallbackItem);
        Assert.NotNull(fallbackConsent);
        Assert.Equal("oauthcr_fallback_raw", fallbackConsent!.RequestId);
        Assert.Equal(new Uri(ValidConsentUrl), fallbackConsent.ConsentLink);
        Assert.Null(fallbackConsent.ServerLabel);
        Assert.Equal("resp_fallback", fallbackConsent.ResponseId);
        Assert.Same(nonStringServerLabelItem, fallbackConsent.RawRepresentation);
        Assert.False(parsedArray);
        Assert.Null(arrayDoc);
        Assert.False(parsedInvalid);
        Assert.Null(invalidDoc);
    }

    #endregion

    #region Content type contract & serialization

    [Fact]
    public void Constructor_ThrowsOnNullConsentLink()
    {
        // Arrange + Act + Assert
        Assert.Throws<ArgumentNullException>(() => new FoundryOAuthConsentRequestContent(consentLink: null!));
    }

    [Theory]
    [InlineData("http://consent.example.com/auth", UriKind.Absolute)]
    [InlineData("/relative/consent", UriKind.Relative)]
    [InlineData("https://user:pass@consent.example.com/auth", UriKind.Absolute)]
    [InlineData("https://consent.example.com/auth\\next", UriKind.Absolute)]
    public void Constructor_ThrowsOnInvalidConsentLink(string rawUri, UriKind kind)
    {
        // Arrange
        Uri uri = new(rawUri, kind);

        // Act + Assert
        Assert.Throws<ArgumentException>(() => new FoundryOAuthConsentRequestContent(uri));
    }

    [Fact]
    public void JsonSerialization_RoundTripsWithAddAIContentType()
    {
        // Arrange
        var options = new JsonSerializerOptions(AIJsonUtilities.DefaultOptions);
        options.AddAIContentType<FoundryOAuthConsentRequestContent>("foundryOAuthConsentRequest");

        var original = new FoundryOAuthConsentRequestContent(
            new Uri(ValidConsentUrl),
            requestId: "oauthcr_json_1",
            serverLabel: "github-mcp",
            responseId: "resp_json_1");

        var message = new ChatMessage(ChatRole.Assistant, [original]);

        // Act
        string json = JsonSerializer.Serialize(message, options);
        ChatMessage? deserialized = JsonSerializer.Deserialize<ChatMessage>(json, options);

        // Assert
        Assert.NotNull(deserialized);
        FoundryOAuthConsentRequestContent roundTripped = Assert.Single(
            deserialized!.Contents.OfType<FoundryOAuthConsentRequestContent>());
        Assert.Equal(original.ConsentLink, roundTripped.ConsentLink);
        Assert.Equal(original.RequestId, roundTripped.RequestId);
        Assert.Equal(original.ServerLabel, roundTripped.ServerLabel);
        Assert.Equal(original.ResponseId, roundTripped.ResponseId);
    }

    [Fact]
    public void DebuggerDisplay_DoesNotIncludeConsentLink()
    {
        // Arrange
        var content = new FoundryOAuthConsentRequestContent(
            new Uri("https://consent.example.com/authorize?secret=do-not-leak"),
            requestId: "oauthcr_dbg",
            serverLabel: "github",
            responseId: "resp_dbg");

        PropertyInfo? debuggerDisplayProperty = typeof(FoundryOAuthConsentRequestContent)
            .GetProperty("DebuggerDisplay", BindingFlags.Instance | BindingFlags.NonPublic);

        // Act
        string? display = debuggerDisplayProperty?.GetValue(content) as string;

        // Assert
        Assert.NotNull(display);
        Assert.DoesNotContain("do-not-leak", display, StringComparison.Ordinal);
        Assert.DoesNotContain("consent.example.com", display, StringComparison.Ordinal);
        Assert.Contains("oauthcr_dbg", display, StringComparison.Ordinal);
    }

    #endregion

    #region Helpers

    private static HttpHandlerAssert CreateResponsesHandler(string body, string mediaType) =>
        new((request) =>
        {
            if (request.Method == HttpMethod.Post && request.RequestUri!.PathAndQuery.Contains("/responses"))
            {
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(body, Encoding.UTF8, mediaType),
                };
            }

            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(TestDataUtil.GetAgentResponseJson(), Encoding.UTF8, "application/json"),
            };
        });

    private static FoundryAgent CreatePromptAgent(HttpHandlerAssert httpHandler)
    {
#pragma warning disable CA2000, CA5399 // HttpClient lifetime is owned by the test handler and scoped to the test method.
        var httpClient = new HttpClient(httpHandler, disposeHandler: false);
#pragma warning restore CA2000, CA5399

        AIProjectClient projectClient = new(
            new Uri("https://test.openai.azure.com/"),
            new FakeAuthenticationTokenProvider(),
            new AIProjectClientOptions() { Transport = new HttpClientPipelineTransport(httpClient) });

        return projectClient.AsAIAgent(new AgentReference("oauth-agent", "1"));
    }

    private static string CreateNonStreamingResponseJson(string responseId, string outputItemsJson) =>
        $$"""
        {
          "id": "{{responseId}}",
          "object": "response",
          "created_at": 1762941294,
          "status": "incomplete",
          "background": false,
          "error": null,
          "incomplete_details": {
            "reason": "content_filter"
          },
          "instructions": null,
          "model": "gpt-4o-mini-2024-07-18",
          "output": {{outputItemsJson}},
          "parallel_tool_calls": true,
          "previous_response_id": null,
          "store": true,
          "temperature": 1.0,
          "text": {
            "format": {
              "type": "text"
            }
          },
          "tool_choice": "auto",
          "tools": [],
          "top_p": 1.0,
          "truncation": "disabled",
          "usage": {
            "input_tokens": 9,
            "input_tokens_details": {
              "cached_tokens": 0
            },
            "output_tokens": 0,
            "output_tokens_details": {
              "reasoning_tokens": 0
            },
            "total_tokens": 9
          },
          "metadata": {}
        }
        """;

    private static string CreateResponseLifecycleEventJson(string eventType, int sequenceNumber, string responseId, string status) =>
        $$"""
        {
          "type": "{{eventType}}",
          "sequence_number": {{sequenceNumber}},
          "response": {
            "id": "{{responseId}}",
            "object": "response",
            "created_at": 1762941294,
            "status": "{{status}}",
            "model": "gpt-4o-mini-2024-07-18",
            "output": [],
            "parallel_tool_calls": true,
            "tool_choice": "auto",
            "tools": [],
            "metadata": {}
          }
        }
        """;

    private static string CreateOutputItemEventJson(
        string eventType,
        int sequenceNumber,
        int outputIndex,
        string itemId,
        string consentLink,
        string serverLabel,
        string? itemResponseId = null)
    {
        string responseIdField = itemResponseId is null
            ? string.Empty
            : $", \"response_id\": \"{itemResponseId}\"";

        return $$"""
            {
              "type": "{{eventType}}",
              "sequence_number": {{sequenceNumber}},
              "output_index": {{outputIndex}},
              "item": {
                "id": "{{itemId}}",
                "type": "oauth_consent_request",
                "consent_link": "{{consentLink}}",
                "server_label": "{{serverLabel}}"{{responseIdField}}
              }
            }
            """;
    }

    private static string BuildSsePayload(params (string EventName, string JsonData)[] events)
    {
        var sb = new StringBuilder();
        foreach ((string eventName, string jsonData) in events)
        {
            using JsonDocument doc = JsonDocument.Parse(jsonData);
            string singleLineJson = JsonSerializer.Serialize(doc.RootElement);
            sb.Append("event: ").Append(eventName).Append('\n');
            sb.Append("data: ").Append(singleLineJson).Append("\n\n");
        }

        return sb.ToString();
    }

    private sealed class RawStreamingResponseUpdate(
        StreamingResponseUpdateKind kind,
        BinaryData? payload,
        bool throwOnWrite = false)
        : StreamingResponseUpdate(kind, sequenceNumber: 0)
    {
        protected override BinaryData PersistableModelWriteCore(ModelReaderWriterOptions options) =>
            throwOnWrite ? throw new NotSupportedException("Simulated write failure.") : payload!;
    }

    #endregion
}
