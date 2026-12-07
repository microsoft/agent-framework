// Copyright (c) Microsoft. All rights reserved.

// This sample shows how to create and use AI agents backed by Microsoft Foundry Local on-device inference
// using the existing Microsoft.Agents.AI.OpenAI package with both the OpenAI Responses API and Chat Completions API.

using System.ClientModel;
using System.ComponentModel;
using Microsoft.Agents.AI;
using Microsoft.AI.Foundry.Local;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging.Abstractions;
using OpenAI;
using OpenAI.Chat;
using OpenAI.Responses;

var modelAlias = Environment.GetEnvironmentVariable("FOUNDRY_LOCAL_MODEL") ?? "qwen2.5-1.5b";

// Initialize the in-process Foundry Local runtime with an ephemeral localhost port for the OpenAI-compatible HTTP service.
var config = new Configuration
{
    AppName = "AgentFrameworkSample",
    LogLevel = LogLevel.Warning,
    Web = new Configuration.WebService { Urls = "http://127.0.0.1:0" }
};

await FoundryLocalManager.CreateAsync(config, NullLogger.Instance);
var manager = FoundryLocalManager.Instance;

IModel? model = null;
var webServiceStarted = false;

try
{
    // Resolve, download (if not cached), and load the selected model variant.
    var catalog = await manager.GetCatalogAsync();
    model = await catalog.GetModelAsync(modelAlias)
        ?? throw new InvalidOperationException($"Model '{modelAlias}' was not found in the Foundry Local catalog.");

    if (!await model.IsCachedAsync())
    {
        Console.WriteLine($"Downloading model '{model.Id}'...");
        await model.DownloadAsync(progress => Console.Write($"\rDownload progress: {progress:F1}%"));
        Console.WriteLine();
    }

    Console.WriteLine($"Loading model '{model.Id}'...");
    await model.LoadAsync();

    // Start Foundry Local's OpenAI-compatible HTTP server and point the official OpenAI SDK at its /v1 endpoint.
    await manager.StartWebServiceAsync();
    webServiceStarted = true;

    var baseUrl = manager.Urls?[0]?.TrimEnd('/')
        ?? throw new InvalidOperationException("Foundry Local web service did not report a listening URL.");
    var openAIClient = new OpenAIClient(
        new ApiKeyCredential("foundry-local"),
        new OpenAIClientOptions { Endpoint = new Uri($"{baseUrl}/v1") });

    // Provide an explicit tool name so local function compiler-generated names are not sent to the model.
    AITool weatherTool = AIFunctionFactory.Create(GetWeather, name: "get_weather");

    // 1. Create and invoke an AIAgent using the OpenAI Responses API (/v1/responses).
    Console.WriteLine("=== OpenAI Responses API ===");
    AIAgent responsesAgent = openAIClient
        .GetResponsesClient()
        .AsAIAgent(
            model: model.Id,
            instructions: "You are a helpful weather assistant. Use the get_weather tool to answer weather questions concisely.",
            name: "FoundryLocalResponsesAgent",
            tools: [weatherTool]);

    Console.WriteLine(await responsesAgent.RunAsync("What is the weather like in Seattle?"));

    await foreach (var update in responsesAgent.RunStreamingAsync("What is the weather like in Tokyo?"))
    {
        Console.Write(update.Text);
    }

    Console.WriteLine();

    // 2. Create and invoke an AIAgent using the OpenAI Chat Completions API (/v1/chat/completions).
    Console.WriteLine("\n=== OpenAI Chat Completions API ===");
    AIAgent chatAgent = openAIClient
        .GetChatClient(model.Id)
        .AsAIAgent(
            instructions: "You are a helpful weather assistant. Use the get_weather tool to answer weather questions concisely.",
            name: "FoundryLocalChatAgent",
            tools: [weatherTool]);

    Console.WriteLine(await chatAgent.RunAsync("What is the weather like in Amsterdam?"));

    await foreach (var update in chatAgent.RunStreamingAsync("What is the weather like in Lisbon?"))
    {
        Console.Write(update.Text);
    }

    Console.WriteLine();
}
finally
{
    if (webServiceStarted)
    {
        await manager.StopWebServiceAsync();
    }

    if (model is not null && await model.IsLoadedAsync())
    {
        await model.UnloadAsync();
    }

    manager.Dispose();
}

[Description("Gets the current weather for a given city.")]
static string GetWeather([Description("The city name to check the weather for.")] string city)
    => $"The weather in {city} is 18°C and sunny.";
