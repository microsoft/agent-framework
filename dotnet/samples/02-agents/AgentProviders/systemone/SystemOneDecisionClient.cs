// Copyright (c) Microsoft. All rights reserved.

// Sample-local adapter that wraps the community TypeSafe.AI.Sdk (ITypeSafeClient) as a provider-neutral
// Microsoft.Extensions.AI.IDecisionClient for System One endpoints, including Microsoft Foundry's
// Microsoft-Decision-1.1 deployment (/providers/microsoft/v1/systemone) and TypeSafe (https://api.typesafe.ai).

#pragma warning disable MEAI001 // The MEAI decision API is experimental.

using System.Globalization;
using System.Net.Http.Headers;
using System.Text.Json;
using Azure.Core;
using Microsoft.Extensions.AI;
using TypeSafe.AI.Sdk;

/// <summary>
/// Extension methods for adapting an <see cref="ITypeSafeClient"/> from <c>TypeSafe.AI.Sdk</c> to
/// <see cref="IDecisionClient"/>.
/// </summary>
internal static class SystemOneDecisionClientExtensions
{
    /// <summary>
    /// Wraps a caller-owned <see cref="ITypeSafeClient"/> as an <see cref="IDecisionClient"/>.
    /// </summary>
    /// <param name="client">The System One SDK client (caller retains ownership and disposal).</param>
    /// <param name="defaultModelId">The optional default model ID when <see cref="DecisionOptions.ModelId"/> is omitted.</param>
    /// <returns>An <see cref="IDecisionClient"/> backed by <paramref name="client"/>.</returns>
    public static IDecisionClient AsIDecisionClient(this ITypeSafeClient client, string? defaultModelId = null) =>
        new SystemOneDecisionClient(client, defaultModelId);
}

/// <summary>
/// Adapts <see cref="ITypeSafeClient"/> from the community <c>TypeSafe.AI.Sdk</c> NuGet package to
/// <see cref="IDecisionClient"/>, enforcing the MEAI decision provider contract.
/// </summary>
internal sealed class SystemOneDecisionClient : IDecisionClient
{
    private const string DefaultProviderName = "systemone";
    private const string FoundryProviderName = "foundry";
    private const string ConfidenceKey = "confidence";
    private const double RoundingTolerance = 1e-6;

    // TypeSafeClient requires a non-empty ApiKey; AzureTokenAuthHandler replaces the Authorization header on every request.
    private const string UnusedBearerPlaceholder = "unused-entra-token-placeholder";

    private static readonly string[] s_cognitiveServicesScopes = ["https://cognitiveservices.azure.com/.default"];

    private readonly ITypeSafeClient _client;
    private readonly string? _defaultModelId;
    private readonly DecisionClientMetadata _metadata;
    private readonly IDisposable? _ownedClient;
    private readonly HttpClient? _ownedHttpClient;

    public SystemOneDecisionClient(ITypeSafeClient client, string? defaultModelId = null)
        : this(client, defaultModelId, DefaultProviderName, ownedClient: null, ownedHttpClient: null)
    {
    }

    private SystemOneDecisionClient(
        ITypeSafeClient client,
        string? defaultModelId,
        string providerName,
        IDisposable? ownedClient,
        HttpClient? ownedHttpClient)
    {
        ArgumentNullException.ThrowIfNull(client);

        this._client = client;
        this._defaultModelId = defaultModelId;
        this._ownedClient = ownedClient;
        this._ownedHttpClient = ownedHttpClient;
        Uri? providerUri = Uri.TryCreate(client.BaseUrl, UriKind.Absolute, out Uri? parsed) ? parsed : null;
        this._metadata = new DecisionClientMetadata(
            providerName,
            providerUri,
            defaultModelId ?? client.DefaultModel,
            [DecisionKind.Binary, DecisionKind.Choice, DecisionKind.Score]);
    }

    /// <summary>
    /// Creates a System One <see cref="IDecisionClient"/> targeting a Microsoft Foundry resource's
    /// <c>/providers/microsoft/v1/systemone</c> endpoint using Entra ID tokens from <paramref name="credential"/>.
    /// </summary>
    /// <param name="foundryEndpoint">
    /// The Foundry project or resource endpoint URI (for example,
    /// <c>https://&lt;resource&gt;.services.ai.azure.com/api/projects/&lt;project&gt;</c> or
    /// <c>https://&lt;resource&gt;.cognitiveservices.azure.com</c>).
    /// </param>
    /// <param name="credential">The Entra ID credential used to acquire bearer tokens for Cognitive Services.</param>
    /// <param name="deploymentName">The Foundry System One deployment name (for example, <c>decision-1.1</c>).</param>
    /// <returns>An owning <see cref="IDecisionClient"/> that disposes its underlying HTTP and SDK clients on <see cref="Dispose"/>.</returns>
    public static IDecisionClient CreateForFoundry(Uri foundryEndpoint, TokenCredential credential, string deploymentName)
    {
        ArgumentNullException.ThrowIfNull(foundryEndpoint);
        if (!foundryEndpoint.IsAbsoluteUri)
        {
            throw new ArgumentException("The Foundry endpoint must be an absolute URI.", nameof(foundryEndpoint));
        }

        ArgumentNullException.ThrowIfNull(credential);
        ArgumentException.ThrowIfNullOrWhiteSpace(deploymentName);

        string baseUrl = $"{foundryEndpoint.GetLeftPart(UriPartial.Authority)}/providers/microsoft";
        HttpClient? httpClient = null;
        TypeSafeClient? sdkClient = null;
        try
        {
#pragma warning disable CA2000 // Ownership transfers to HttpClient (disposeHandler: true) and then to SystemOneDecisionClient.
            var authHandler = new AzureTokenAuthHandler(credential, new HttpClientHandler());
            httpClient = new HttpClient(authHandler, disposeHandler: true);
#pragma warning restore CA2000

            // Compression is disabled because TypeSafe.AI.Sdk defaults to zstd for bodies >= 1 KiB,
            // whereas Foundry expects uncompressed JSON request bodies.
            sdkClient = new TypeSafeClient(
                UnusedBearerPlaceholder,
                httpClient,
                new TypeSafeClientOptions
                {
                    BaseUrl = baseUrl,
                    DefaultModel = deploymentName,
                    Compression = false,
                });

            return new SystemOneDecisionClient(sdkClient, deploymentName, FoundryProviderName, sdkClient, httpClient);
        }
        catch
        {
            sdkClient?.Dispose();
            httpClient?.Dispose();
            throw;
        }
    }

    public async Task<DecisionResponse> GetDecisionAsync(
        DecisionRequest request,
        DecisionOptions? options = null,
        CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(request);

        object state = ToStateInput(request);

        var questions = new Dictionary<string, Question>(request.Questions.Count, StringComparer.Ordinal);
        foreach (DecisionQuestion question in request.Questions)
        {
            questions[question.Id] = ToSystemOneQuestion(question);
        }

        string? modelId = !string.IsNullOrWhiteSpace(options?.ModelId)
            ? options!.ModelId
            : !string.IsNullOrWhiteSpace(this._defaultModelId)
                ? this._defaultModelId
                : this._client.DefaultModel;

        object? rawOptions = options?.RawRepresentationFactory?.Invoke(this);
        SystemOneRequest sdkRequest = rawOptions as SystemOneRequest ?? new SystemOneRequest();
        sdkRequest.State = state;
        sdkRequest.Questions = questions;
        sdkRequest.Model = modelId;

        RequestOptions? requestOptions = rawOptions as RequestOptions;
        SystemOneResult result = await this._client.SystemOneAsync(sdkRequest, requestOptions, cancellationToken).ConfigureAwait(false);

        return FromSystemOneResult(request, result);
    }

    public object? GetService(Type serviceType, object? serviceKey = null)
    {
        ArgumentNullException.ThrowIfNull(serviceType);

        return serviceKey is not null ? null
            : serviceType == typeof(DecisionClientMetadata) ? this._metadata
            : serviceType.IsInstanceOfType(this._client) ? this._client
            : serviceType.IsInstanceOfType(this) ? this
            : null;
    }

    public void Dispose()
    {
        // Only dispose clients created by CreateForFoundry; caller-owned clients passed to AsIDecisionClient stay open.
        this._ownedClient?.Dispose();
        this._ownedHttpClient?.Dispose();
    }

    private static object ToStateInput(DecisionRequest request)
    {
        bool hasState = request.State is not null;
        bool hasContents = request.Contents.Count > 0;

        if (!hasState && !hasContents)
        {
            throw new ArgumentException("A decision request must provide State, nonempty Contents, or both.", nameof(request));
        }

        if (hasState && hasContents)
        {
            // System One accepts a single 'state' field; combining State and Contents would either drop Contents
            // or reshape the JSON object referenced by question instructions.
            throw new NotSupportedException("System One does not support combining DecisionRequest.State with DecisionRequest.Contents.");
        }

        if (request.State is { } state)
        {
            if (state.ValueKind is not (JsonValueKind.String or JsonValueKind.Object or JsonValueKind.Array))
            {
                throw new NotSupportedException($"System One answers questions about text or a JSON object or array, but the state is a JSON {state.ValueKind}.");
            }

            return state;
        }

        return ToRequiredEntry(request.Contents, "request contents");
    }

    private static Question ToSystemOneQuestion(DecisionQuestion question) =>
        question switch
        {
            BinaryDecisionQuestion binary => ToNoulQuestion(binary),
            ChoiceDecisionQuestion choice => ToChoiceQuestion(choice),
            ScoreDecisionQuestion score => ToScoreQuestion(score),
            _ => throw new NotSupportedException($"System One does not answer {question.Kind} questions."),
        };

    private static NoulQuestion ToNoulQuestion(BinaryDecisionQuestion binary)
    {
        object? instructions = ToOptionalEntry(binary.Instructions, $"instructions of question '{binary.Id}'");
        object? trueEntry = ToOptionalEntry(binary.TrueDescription, $"true description of question '{binary.Id}'");
        object? falseEntry = ToOptionalEntry(binary.FalseDescription, $"false description of question '{binary.Id}'");
        NoulCriteria? criteria = trueEntry is null && falseEntry is null
            ? null
            : new NoulCriteria(trueEntry, falseEntry, includeTrue: trueEntry is not null, includeFalse: falseEntry is not null);

        return new NoulQuestion(
            instructions,
            criteria,
            includeInstructions: instructions is not null,
            includeCriteria: criteria is not null);
    }

    private static ChoiceQuestion ToChoiceQuestion(ChoiceDecisionQuestion choice)
    {
        object? instructions = ToOptionalEntry(choice.Instructions, $"instructions of question '{choice.Id}'");
        var criteria = new Dictionary<string, object?>(choice.Candidates.Count, StringComparer.Ordinal);
        foreach (DecisionCandidate candidate in choice.Candidates)
        {
            criteria[candidate.Id] = ToRequiredEntry(candidate.Description, $"description of candidate '{candidate.Id}' in question '{choice.Id}'");
        }

        return new ChoiceQuestion(instructions, criteria, includeInstructions: instructions is not null);
    }

    private static ScoreQuestion ToScoreQuestion(ScoreDecisionQuestion score)
    {
        object? instructions = ToOptionalEntry(score.Instructions, $"instructions of question '{score.Id}'");
        var criteria = new List<object?>(score.Levels.Count);
        foreach (DecisionScoreLevel level in score.Levels)
        {
            criteria.Add(ToRequiredEntry(level.Description, $"description of level '{level.Id}' in question '{score.Id}'"));
        }

        return new ScoreQuestion(instructions, criteria, includeInstructions: instructions is not null);
    }

    private static object? ToOptionalEntry(IList<AIContent>? contents, string context) =>
        contents is null || contents.Count == 0 ? null : ToRequiredEntry(contents, context);

    private static object ToRequiredEntry(IList<AIContent> contents, string context)
    {
        if (contents.Count == 1)
        {
            return ToSingleEntry(contents[0], context);
        }

        var items = new object[contents.Count];
        for (int i = 0; i < contents.Count; i++)
        {
            items[i] = ToSingleEntry(contents[i], context);
        }

        return items;
    }

    private static object ToSingleEntry(AIContent content, string context)
    {
        if (content.RawRepresentation is JsonElement rawJson &&
            rawJson.ValueKind is JsonValueKind.String or JsonValueKind.Object or JsonValueKind.Array)
        {
            return rawJson;
        }

        if (content is TextContent textContent)
        {
            return textContent.Text;
        }

        throw new NotSupportedException($"System One does not support {content.GetType().Name} in {context}.");
    }

    private static DecisionResponse FromSystemOneResult(DecisionRequest request, SystemOneResult result)
    {
        if (result.Answers is null)
        {
            throw new InvalidOperationException("The System One result has no answers.");
        }

        var answers = new List<DecisionAnswer>(request.Questions.Count);
        foreach (DecisionQuestion question in request.Questions)
        {
            if (!result.Answers.TryGetValue(question.Id, out Answer? nativeAnswer) || nativeAnswer is null)
            {
                answers.Add(new UnansweredDecisionAnswer(question.Id, question.Kind));
                continue;
            }

            DecisionAnswer mapped;
            try
            {
                mapped = (question, nativeAnswer) switch
                {
                    (BinaryDecisionQuestion, NoulAnswer noul) => new BinaryDecisionAnswer(
                        question.Id,
                        ClampToBounds(noul.Noul, 1d))
                    {
                        RawRepresentation = noul,
                    },
                    (ChoiceDecisionQuestion choice, ChoiceAnswer answer) => new ChoiceDecisionAnswer(
                        question.Id,
                        answer.Choice,
                        MapChoiceProbabilities(choice, answer))
                    {
                        RawRepresentation = answer,
                        AdditionalProperties = Confidence(answer.ReportedConfidence ?? answer.Confidence),
                    },
                    (ScoreDecisionQuestion score, ScoreAnswer answer) => new ScoreDecisionAnswer(
                        question.Id,
                        ClampToBounds(answer.Score, score.Levels.Count - 1),
                        MapScoreProbabilities(score, answer))
                    {
                        RawRepresentation = answer,
                        AdditionalProperties = Confidence(answer.ReportedConfidence ?? answer.Confidence),
                    },
                    _ => throw new InvalidOperationException($"The System One answer for question '{question.Id}' does not match its {question.Kind} question."),
                };
            }
            catch (ArgumentException ex)
            {
                throw new InvalidOperationException($"The System One answer for question '{question.Id}' is invalid: {ex.Message}", ex);
            }

            answers.Add(mapped);
        }

        return new DecisionResponse(answers)
        {
            ModelId = result.Model,
            Usage = ToUsageDetails(result.Usage),
            RawRepresentation = result,
        };
    }

    private static List<DecisionProbability> MapChoiceProbabilities(ChoiceDecisionQuestion choice, ChoiceAnswer answer)
    {
        if (answer.Probabilities is null)
        {
            return [];
        }

        var probabilities = new List<DecisionProbability>(answer.Probabilities.Count);
        foreach (DecisionCandidate candidate in choice.Candidates)
        {
            if (answer.Probabilities.TryGetValue(candidate.Id, out double probability))
            {
                probabilities.Add(new DecisionProbability(candidate.Id, ClampToBounds(probability, 1d)));
            }
        }

        return probabilities;
    }

    private static List<DecisionProbability> MapScoreProbabilities(ScoreDecisionQuestion score, ScoreAnswer answer)
    {
        if (answer.Probabilities is null)
        {
            return [];
        }

        var probabilities = new List<DecisionProbability>(answer.Probabilities.Count);
        for (int i = 0; i < score.Levels.Count; i++)
        {
            if (answer.Probabilities.TryGetValue(i.ToString(CultureInfo.InvariantCulture), out double probability))
            {
                probabilities.Add(new DecisionProbability(score.Levels[i].Id, ClampToBounds(probability, 1d)));
            }
        }

        return probabilities;
    }

    private static double ClampToBounds(double value, double maximum) =>
        value < 0d && value >= -RoundingTolerance ? 0d
        : value > maximum && value <= maximum + RoundingTolerance ? maximum
        : value;

    private static AdditionalPropertiesDictionary Confidence(double confidence) =>
        new() { [ConfidenceKey] = confidence };

    private static UsageDetails? ToUsageDetails(Usage? usage) =>
        usage is { InputTokens: not null } or { OutputTokens: not null }
            ? new UsageDetails
            {
                InputTokenCount = usage.InputTokens,
                OutputTokenCount = usage.OutputTokens,
                TotalTokenCount = (usage.InputTokens ?? 0) + (usage.OutputTokens ?? 0),
            }
            : null;

    /// <summary>
    /// Acquires an Entra ID bearer token from <see cref="TokenCredential"/> on every request and replaces the
    /// <c>Authorization</c> header so Foundry System One calls work with <see cref="TypeSafeClient"/> and automatic token refresh.
    /// </summary>
    private sealed class AzureTokenAuthHandler(TokenCredential credential, HttpMessageHandler innerHandler) : DelegatingHandler(innerHandler)
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            AccessToken token = await credential.GetTokenAsync(new TokenRequestContext(s_cognitiveServicesScopes), cancellationToken).ConfigureAwait(false);
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token.Token);
            return await base.SendAsync(request, cancellationToken).ConfigureAwait(false);
        }
    }
}
