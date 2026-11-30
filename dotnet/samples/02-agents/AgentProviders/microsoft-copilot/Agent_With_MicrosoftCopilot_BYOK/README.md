# About BYOK (Bring Your Own Key)

BYOK lets you route model requests through your own API keys and infrastructure instead of the
GitHub Copilot backend, which is useful for enterprise deployments, custom hosting, or direct billing
arrangements. See [Microsoft Copilot SDK BYOK documentation](https://github.com/microsoft/copilot-sdk/blob/main/docs/auth/byok.md)
for the full list of supported providers and configuration options.

# Prerequisites

Before you begin, ensure you have the following prerequisites:

- .NET 10 SDK or later
- An OpenAI, Azure OpenAI, Anthropic, or OpenAI-compatible endpoint and API key (e.g. vLLM,
  LiteLLM, or Ollama)

## Setting up Microsoft Copilot SDK

The `Microsoft.Copilot.SDK` package automatically downloads and bundles the Copilot runtime during build.
See: https://github.com/microsoft/copilot-sdk

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `BYOK_PROVIDER_TYPE` | Provider type (`openai`, `azure`, `anthropic`) | `openai` |
| `BYOK_BASE_URL` | Base URL of your provider endpoint | *(required)* |
| `BYOK_API_KEY` | API key for that endpoint | *(required)* |
| `BYOK_MODEL_ID` | Model name to request (e.g. "gpt-4o") | `gpt-4o` |

## Running the Sample

```powershell
dotnet run
```

The sample will:

1. Create a Microsoft Copilot client in `CodingAgent` mode
2. Configure a session with a named provider connection and model definition under `Inference`
   (and disable CAPI) to route requests to your own endpoint instead of the default Microsoft Copilot backend
3. Send a message to the agent
4. Stream the response

## Advanced Usage

```csharp
using Microsoft.Agents.AI;
using Microsoft.Copilot;

await using CopilotClient copilotClient = new(new CopilotClientOptions
{
    Mode = CopilotClientMode.CodingAgent,
});
await copilotClient.StartAsync();

CreateSessionOptions sessionOptions = new()
{
    // Select the registered BYOK model with its canonical "provider/id" identifier.
    Model = "my-provider/gpt-4o",
    GitHub = new()
    {
        Capi = new CapiSessionOptions { Enabled = false },
    },
    Inference = new()
    {
        Providers =
        [
            new NamedProviderConfig
            {
                Name = "my-provider",
                Type = "azure", // or "openai", "anthropic"
                WireApi = "completions", // or "responses"
                BaseUrl = "https://api.example.com/v1",
                ApiKey = "your-api-key",
            },
        ],
        Models =
        [
            new ProviderModelConfig
            {
                Provider = "my-provider",
                Id = "gpt-4o",
                ModelId = "gpt-4o",
                WireModel = "deployment-name",
            },
        ],
    },
};

AIAgent agent = copilotClient.AsAIAgent(sessionOptions, ownsClient: true);
AgentResponse response = await agent.RunAsync("Hello!");
Console.WriteLine(response);
```

> **Note:** Static API keys do not refresh automatically (use `BearerTokenProvider` for dynamic tokens),
> and model availability depends entirely on your provider's offerings. Usage is tracked through
> your provider rather than GitHub.
