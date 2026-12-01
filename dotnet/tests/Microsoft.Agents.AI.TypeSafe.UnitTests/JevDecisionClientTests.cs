// Copyright (c) Microsoft. All rights reserved.

using System;
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.TypeSafe.UnitTests;

/// <summary>
/// Tests <see cref="JevDecisionClient"/>, which answers provider-neutral decision requests with Jev.
/// </summary>
public sealed class JevDecisionClientTests
{
    private static readonly JsonElement s_state = JsonDocument.Parse("""{ "ticket": "I was charged twice." }""").RootElement.Clone();

    [Fact]
    public async Task GetDecisionAsync_DecisionQuestions_AreAskedAsJevQuestionsAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.OK, JevResultJson.Result(
            JevResultJson.Noul("refund", 0.95),
            "\"department\":{\"type\":\"choice\",\"choice\":\"billing\",\"confidence\":0.8,\"probabilities\":{\"technical\":0.1,\"billing\":0.9}}",
            JevResultJson.Score("severity", 1.5, 3)));
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var severityQuestion = new ScoreDecisionQuestion("severity", [new("cosmetic", "Cosmetic"), new("workaround", "Workaround available"), new("blocked", "Fully blocked")]);
        var request = new DecisionRequest([
            new BinaryDecisionQuestion("refund", "Does the customer ask for a refund?", trueDescription: "A refund or reversal is requested."),
            new ChoiceDecisionQuestion("department", [new("billing", "Payments"), new("technical", "Bugs")], "Which team should handle it?"),
            severityQuestion,
        ])
        {
            State = s_state,
        };

        // Act
        DecisionResponse response = await client.GetDecisionAsync(request);

        // Assert: the request is the Jev wire shape, with the Score rubric in level order.
        JsonNode expected = JsonNode.Parse("""
            {
              "state": { "ticket": "I was charged twice." },
              "model": "jev-test",
              "questions": {
                "refund": { "type": "noul", "instructions": "Does the customer ask for a refund?", "criteria": { "true": "A refund or reversal is requested." } },
                "department": { "type": "choice", "instructions": "Which team should handle it?", "criteria": { "billing": "Payments", "technical": "Bugs" } },
                "severity": { "type": "score", "criteria": ["Cosmetic", "Workaround available", "Fully blocked"] }
              }
            }
            """)!;
        string body = Assert.Single(handler.Requests).Body;
        Assert.True(JsonNode.DeepEquals(expected, JsonNode.Parse(body)), body);

        // Assert: the answers are in request order, keyed by the caller's IDs, with Jev's values and confidence.
        Assert.Equal(0.95, Assert.IsType<BinaryDecisionAnswer>(response.Answers[0]).TrueProbability);
        ChoiceDecisionAnswer department = Assert.IsType<ChoiceDecisionAnswer>(response.Answers[1]);
        Assert.Equal("billing", department.SelectedCandidateId);
        Assert.Equal([("billing", 0.9), ("technical", 0.1)], department.Probabilities.Select(probability => (probability.Id, probability.Value)));
        Assert.Equal(0.8, department.AdditionalProperties![JevDecisionMapping.ConfidenceProperty]);
        Assert.IsType<JevChoiceResponse>(department.RawRepresentation);
        ScoreDecisionAnswer severity = Assert.IsType<ScoreDecisionAnswer>(response.Answers[2]);
        Assert.Equal(1.5, severity.Score);
        Assert.Equal(1.5, severity.GetExpectedScore(severityQuestion)!.Value, 6);
        Assert.Equal(["cosmetic", "workaround", "blocked"], severity.Probabilities.Select(probability => probability.Id));
        Assert.Equal([0.0, 0.5, 0.5], severity.Probabilities.Select(probability => probability.Value));

        // Assert: the model ID, usage, and raw result.
        Assert.Equal("jev-test", response.ModelId);
        Assert.Equal(12, response.Usage!.TotalTokenCount);
        Assert.IsType<JevResult>(response.RawRepresentation);
    }

    [Fact]
    public async Task GetDecisionAsync_PartialDistribution_PreservesReportedProbabilitiesAsync()
    {
        // Arrange: the provider reports only one candidate probability; the client preserves it without fabricating entries.
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.OK, JevResultJson.Result(
            "\"department\":{\"type\":\"choice\",\"choice\":\"billing\",\"confidence\":0.9,\"probabilities\":{\"billing\":1.0}}"));
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new ChoiceDecisionQuestion("department", [new("billing", "Payments"), new("technical", "Bugs")], "Which team?")])
        {
            State = s_state,
        };

        // Act
        DecisionResponse response = await client.GetDecisionAsync(request);

        // Assert
        ChoiceDecisionAnswer answer = Assert.IsType<ChoiceDecisionAnswer>(Assert.Single(response.Answers));
        Assert.Equal("billing", answer.SelectedCandidateId);
        DecisionProbability reported = Assert.Single(answer.Probabilities);
        Assert.Equal("billing", reported.Id);
        Assert.Equal(1.0, reported.Value);
    }

    [Fact]
    public async Task GetDecisionAsync_InvalidProviderResponse_ThrowsInvalidOperationExceptionAsync()
    {
        // Arrange: the provider chooses a candidate label that was not requested.
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.OK, JevResultJson.Result(
            "\"department\":{\"type\":\"choice\",\"choice\":\"unknown\",\"confidence\":0.9,\"probabilities\":{\"billing\":1.0}}"));
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new ChoiceDecisionQuestion("department", [new("billing", "Payments"), new("technical", "Bugs")], "Which team?")])
        {
            State = s_state,
        };

        // Act & Assert
        InvalidOperationException exception = await Assert.ThrowsAsync<InvalidOperationException>(() => client.GetDecisionAsync(request));
        Assert.Contains("'unknown'", exception.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task GetDecisionAsync_HttpError_PropagatesClientResultExceptionAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.UnprocessableEntity, "{\"detail\":\"invalid request\"}");
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")]) { State = s_state };

        // Act & Assert
        ClientResultException exception = await Assert.ThrowsAsync<ClientResultException>(() => client.GetDecisionAsync(request));
        Assert.Equal(422, exception.Status);
    }

    [Fact]
    public async Task GetDecisionAsync_DistributionRoundedToTwoDecimals_IsAcceptedAsync()
    {
        // Arrange: Jev rounds to two decimals, so three even probabilities sum to 0.99 rather than 1.
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.OK, JevResultJson.Result(
            "\"department\":{\"type\":\"choice\",\"choice\":\"billing\",\"confidence\":0.01,\"probabilities\":{\"billing\":0.33,\"technical\":0.33,\"sales\":0.33}}"));
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new ChoiceDecisionQuestion("department", [new("billing", "Payments"), new("technical", "Bugs"), new("sales", "Plans")], "Which team?")])
        {
            State = s_state,
        };

        // Act
        DecisionResponse response = await client.GetDecisionAsync(request);

        // Assert: the observed values are kept as reported.
        ChoiceDecisionAnswer answer = Assert.IsType<ChoiceDecisionAnswer>(Assert.Single(response.Answers));
        Assert.Equal([0.33, 0.33, 0.33], answer.Probabilities.Select(probability => probability.Value));
    }

    [Fact]
    public async Task GetDecisionAsync_ValueWithinRoundingErrorOfItsBound_IsMovedOntoTheBoundAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.OK, JevResultJson.Result(JevResultJson.Noul("refund", 1.0000001)));
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")]) { State = s_state };

        // Act
        DecisionResponse response = await client.GetDecisionAsync(request);

        // Assert
        Assert.Equal(1.0, Assert.IsType<BinaryDecisionAnswer>(Assert.Single(response.Answers)).TrueProbability);
    }

    [Fact]
    public async Task GetDecisionAsync_MissingStateAndContents_ThrowsArgumentExceptionBeforeSendingAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler();
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")]);

        // Act & Assert
        await Assert.ThrowsAsync<ArgumentException>(() => client.GetDecisionAsync(request));
        Assert.Empty(handler.Requests);
    }

    [Fact]
    public async Task GetDecisionAsync_StateThatIsNotTextObjectOrArray_ThrowsNotSupportedBeforeSendingAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler();
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        JsonElement number = JsonDocument.Parse("5").RootElement.Clone();
        var request = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")]) { State = number };

        // Act & Assert
        await Assert.ThrowsAsync<NotSupportedException>(() => client.GetDecisionAsync(request));
        Assert.Empty(handler.Requests);
    }

    [Fact]
    public async Task GetDecisionAsync_TextContentsWithoutState_MapsToJevStateAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler()
            .Reply(HttpStatusCode.OK, JevResultJson.Result(JevResultJson.Noul("refund", 0.9)))
            .Reply(HttpStatusCode.OK, JevResultJson.Result(JevResultJson.Noul("refund", 0.8)));
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);

        var singleContentRequest = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")])
        {
            Contents = [new TextContent("I was charged twice.")],
        };
        var multiContentRequest = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")])
        {
            Contents = [new TextContent("Policy: refund duplicate charges."), new TextContent("Ticket: I was charged twice.")],
        };

        // Act
        await client.GetDecisionAsync(singleContentRequest);
        await client.GetDecisionAsync(multiContentRequest);

        // Assert
        Assert.Equal("I was charged twice.", (string?)JsonNode.Parse(handler.Requests[0].Body)!["state"]);
        JsonArray stateArray = JsonNode.Parse(handler.Requests[1].Body)!["state"]!.AsArray();
        Assert.Equal(["Policy: refund duplicate charges.", "Ticket: I was charged twice."], stateArray.Select(item => (string?)item));
    }

    [Fact]
    public async Task GetDecisionAsync_StateCombinedWithContents_ThrowsNotSupportedBeforeSendingAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler();
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")])
        {
            State = s_state,
            Contents = [new TextContent("Policy guidance")],
        };

        // Act & Assert
        await Assert.ThrowsAsync<NotSupportedException>(() => client.GetDecisionAsync(request));
        Assert.Empty(handler.Requests);
    }

    [Fact]
    public async Task GetDecisionAsync_UnsupportedContentInRequestOrQuestion_ThrowsNotSupportedBeforeSendingAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler();
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var imageContent = new DataContent(new byte[] { 1, 2, 3 }, "image/png");

        var requestWithImageContent = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")])
        {
            Contents = [imageContent],
        };
        var requestWithImageInstruction = new DecisionRequest([new BinaryDecisionQuestion("refund", [imageContent])])
        {
            State = s_state,
        };
        var requestWithImageCandidate = new DecisionRequest([
            new ChoiceDecisionQuestion("department", [new("billing", [imageContent])], "Which team?"),
        ])
        {
            State = s_state,
        };

        // Act & Assert
        await Assert.ThrowsAsync<NotSupportedException>(() => client.GetDecisionAsync(requestWithImageContent));
        await Assert.ThrowsAsync<NotSupportedException>(() => client.GetDecisionAsync(requestWithImageInstruction));
        await Assert.ThrowsAsync<NotSupportedException>(() => client.GetDecisionAsync(requestWithImageCandidate));
        Assert.Empty(handler.Requests);
    }

    [Fact]
    public async Task GetDecisionAsync_ModelInOptions_WinsOverTheClientModelAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.OK, JevResultJson.Result(JevResultJson.Noul("refund", 0.5)));
        using var httpClient = new HttpClient(handler);
        using JevDecisionClient client = CreateClient(httpClient);
        var request = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")]) { State = s_state };

        // Act
        await client.GetDecisionAsync(request, new DecisionOptions { ModelId = "jev-1.14" });

        // Assert
        Assert.Equal("jev-1.14", (string?)JsonNode.Parse(Assert.Single(handler.Requests).Body)!["model"]);
    }

    [Fact]
    public void GetService_ReturnsTheMetadataAndTheClient()
    {
        // Arrange
        using var httpClient = new HttpClient(new JevTestHttpHandler());
        using JevDecisionClient client = CreateClient(httpClient);

        // Act
        DecisionClientMetadata? metadata = client.GetService<DecisionClientMetadata>();

        // Assert
        Assert.Equal(JevDecisionClient.ProviderName, metadata!.ProviderName);
        Assert.Equal("jev-test", metadata.DefaultModelId);
        Assert.Equal([DecisionKind.Binary, DecisionKind.Choice, DecisionKind.Score], metadata.SupportedKinds);
        Assert.Same(client, client.GetService<IDecisionClient>());
        Assert.Null(client.GetService<DecisionClientMetadata>("key"));
    }

    [Fact]
    public async Task Constructor_WithApiKeyAndOptions_SendsToTheConfiguredEndpointAsync()
    {
        // Arrange
        using var handler = new JevTestHttpHandler().Reply(HttpStatusCode.OK, JevResultJson.Result(JevResultJson.Noul("refund", 0.5)));
        using var httpClient = new HttpClient(handler);
        using var client = new JevDecisionClient(new ApiKeyCredential("test-key"), new JevDecisionClientOptions
        {
            Endpoint = new Uri("https://proxy.contoso.com/jev"),
            Transport = new HttpClientPipelineTransport(httpClient),
            RetryPolicy = new JevRetryPolicy { RecordedWaitsForTests = [] },
        });
        var request = new DecisionRequest([new BinaryDecisionQuestion("refund", "Refund?")]) { State = s_state };

        // Act
        await client.GetDecisionAsync(request);

        // Assert
        JevTestHttpHandler.CapturedRequest captured = Assert.Single(handler.Requests);
        Assert.Equal(new Uri("https://proxy.contoso.com/jev"), captured.Uri);
        Assert.Equal("test-key", captured.Authorization!.Parameter);
        Assert.Equal("jev-latest", (string?)JsonNode.Parse(captured.Body)!["model"]);
    }

    [Fact]
    public void Constructor_InvalidOptions_Throws()
    {
        // Act & Assert
        Assert.Throws<ArgumentNullException>(() => new JevDecisionClient(null!));
        Assert.Throws<ArgumentException>(() => new JevDecisionClient(new ApiKeyCredential("key"), new JevDecisionClientOptions { ModelId = " " }));
        Assert.Throws<ArgumentException>(() => new JevDecisionClient(new ApiKeyCredential("key"), new JevDecisionClientOptions { Endpoint = new Uri("/jev", UriKind.Relative) }));
    }

    internal static JevDecisionClient CreateClient(HttpClient httpClient)
    {
        var options = new JevDecisionClientOptions
        {
            Transport = new HttpClientPipelineTransport(httpClient),
            RetryPolicy = new JevRetryPolicy { RecordedWaitsForTests = [] },
        };

        return new JevDecisionClient(new JevHttpClient(new ApiKeyCredential("test-key"), options, endpoint: null, modelId: "jev-test"));
    }
}
