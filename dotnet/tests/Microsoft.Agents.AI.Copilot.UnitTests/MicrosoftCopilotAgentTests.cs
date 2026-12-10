// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Linq.Expressions;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Runtime.Versioning;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Copilot;
using Microsoft.Copilot.Rpc;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Moq;

namespace Microsoft.Agents.AI.Copilot.UnitTests;

/// <summary>
/// Unit tests for the <see cref="MicrosoftCopilotAgent"/> class.
/// </summary>
public sealed class MicrosoftCopilotAgentTests
{
    private static CopilotClient CreateCopilotClient() =>
        new(new CopilotClientOptions { Mode = CopilotClientMode.CodingAgent });

    [Fact]
    public void Constructor_WithCopilotClient_InitializesPropertiesCorrectly()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();
        const string TestId = "test-id";
        const string TestName = "test-name";
        const string TestDescription = "test-description";

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, id: TestId, name: TestName, description: TestDescription, tools: null);

        // Assert
        Assert.Equal(TestId, agent.Id);
        Assert.Equal(TestName, agent.Name);
        Assert.Equal(TestDescription, agent.Description);
    }

    [Fact]
    public void Constructor_WithNullCopilotClient_ThrowsArgumentNullException()
    {
        // Act & Assert
        Assert.Throws<ArgumentNullException>(() => new MicrosoftCopilotAgent(copilotClient: null!, sessionOptions: null));
    }

    [Fact]
    public void Constructor_WithDefaultParameters_UsesBaseProperties()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, tools: null);

        // Assert
        Assert.NotNull(agent.Id);
        Assert.NotEmpty(agent.Id);
        Assert.Equal("Microsoft Copilot Agent", agent.Name);
        Assert.Equal("An AI agent powered by Microsoft Copilot", agent.Description);
    }

    [Fact]
    public async Task CreateSessionAsync_ReturnsMicrosoftCopilotAgentSessionAsync()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, tools: null);

        // Act
        var session = await agent.CreateSessionAsync();

        // Assert
        Assert.NotNull(session);
        Assert.IsType<MicrosoftCopilotAgentSession>(session);
    }

    [Fact]
    public async Task CreateSessionAsync_WithSessionId_ReturnsSessionWithSessionIdAsync()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, tools: null);
        const string TestSessionId = "test-session-id";

        // Act
        var session = await agent.CreateSessionAsync(TestSessionId);

        // Assert
        Assert.NotNull(session);
        var typedSession = Assert.IsType<MicrosoftCopilotAgentSession>(session);
        Assert.Equal(TestSessionId, typedSession.SessionId);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("existing-session")]
    public async Task SerializeAndDeserializeSessionAsync_RestoresSessionIdAndStateAsync(string? sessionId)
    {
        // Arrange
        await using CopilotClient client = CreateCopilotClient();
        await using var agent = new MicrosoftCopilotAgent(client, tools: null);
        AgentSession session = sessionId is null ? await agent.CreateSessionAsync() : await agent.CreateSessionAsync(sessionId);
        session.StateBag.SetValue("topic", "weather");

        // Act
        JsonElement saved = await agent.SerializeSessionAsync(session);
        var restored = await agent.DeserializeSessionAsync(saved);

        // Assert
        var typedSession = Assert.IsType<MicrosoftCopilotAgentSession>(restored);
        Assert.Equal(sessionId, typedSession.SessionId);
        Assert.Equal("weather", typedSession.StateBag.GetValue<string>("topic"));
        typedSession.StateBag.SetValue("topic", "calendar");
        Assert.Equal("weather", session.StateBag.GetValue<string>("topic"));
    }

    /// <summary>Custom persistence options are honored for both saving and restoring a local Copilot session.</summary>
    [Fact]
    public async Task SerializeAndDeserializeSessionAsync_RespectsCustomJsonOptionsAsync()
    {
        // Arrange
        await using CopilotClient client = CreateCopilotClient();
        await using var agent = new MicrosoftCopilotAgent(client, tools: null);
        var options = new JsonSerializerOptions(MicrosoftCopilotJsonUtilities.DefaultOptions)
        {
            DefaultIgnoreCondition = JsonIgnoreCondition.Never,
            PropertyNameCaseInsensitive = true,
        };
        var session = await agent.CreateSessionAsync();
        using var stored = JsonDocument.Parse("""{"SESSIONID":"saved-conversation"}""");

        // Act
        var serialized = await agent.SerializeSessionAsync(session, options);
        var restored = await agent.DeserializeSessionAsync(stored.RootElement, options);

        // Assert
        Assert.Equal(JsonValueKind.Null, serialized.GetProperty("sessionId").ValueKind);
        Assert.Equal("saved-conversation", Assert.IsType<MicrosoftCopilotAgentSession>(restored).SessionId);
    }

    [Fact]
    public async Task DeserializeSessionAsync_WithOnlySessionId_CreatesUsableStateBagAsync()
    {
        // Arrange
        await using CopilotClient client = CreateCopilotClient();
        await using var agent = new MicrosoftCopilotAgent(client, tools: null);
        using JsonDocument saved = JsonDocument.Parse("""{"sessionId":"existing-session"}""");

        // Act
        var restored = await agent.DeserializeSessionAsync(saved.RootElement);

        // Assert
        var typedSession = Assert.IsType<MicrosoftCopilotAgentSession>(restored);
        Assert.Equal("existing-session", typedSession.SessionId);
        Assert.Equal(0, typedSession.StateBag.Count);
        typedSession.StateBag.SetValue("topic", "weather");
        Assert.Equal("weather", typedSession.StateBag.GetValue<string>("topic"));
    }

    [Fact]
    public void Constructor_WithTools_InitializesCorrectly()
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();
        List<AIFunctionDeclaration> tools = [AIFunctionFactory.Create(() => "test", "TestFunc", "Test function")];

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, tools: tools);

        // Assert
        Assert.NotNull(agent);
        Assert.NotNull(agent.Id);
    }

    [Fact]
    public void CopySessionOptions_CopiesAllProperties()
    {
        // Arrange
        List<AIFunctionDeclaration> tools = [AIFunctionFactory.Create(() => "test", "TestFunc", "Test function")];
        var hooks = new SessionHooks();
        var infiniteSessions = new InfiniteSessionConfig();
        var systemMessage = new SystemMessageConfig { Mode = SystemMessageMode.Append, Content = "Be helpful" };
        Func<PermissionRequest, PermissionInvocation, Task<PermissionDecision>> permissionHandler = (_, _) => Task.FromResult(PermissionDecision.ApproveOnce());
        Func<UserInputRequest, UserInputInvocation, Task<UserInputResponse>> userInputHandler = (_, _) => Task.FromResult(new UserInputResponse { Answer = "input" });
        var mcpServers = new Dictionary<string, McpServerConfig> { ["server1"] = new McpStdioServerConfig() };

        var source = new CreateSessionOptions
        {
            Model = "gpt-4o",
            SystemMessage = systemMessage,
            WorkingDirectory = "/workspace",
            ConfigDirectory = "/config",
            Inference = new() { ReasoningEffort = "high" },
            Tools = new()
            {
                Definitions = tools,
                AvailableTools = ["tool1", "tool2"],
                ExcludedTools = ["tool3"],
            },
            Hooks = new() { Handlers = hooks },
            State = new() { InfiniteSessions = infiniteSessions },
            Permissions = new() { OnRequest = permissionHandler },
            Interaction = new() { OnUserInputRequest = userInputHandler },
            Mcp = new() { Servers = mcpServers },
            Skills = new() { DisabledSkills = ["skill1"] },
        };

        // Act
        CreateSessionOptions result = MicrosoftCopilotAgent.CopySessionOptions(source);

        // Assert
        Assert.Equal("gpt-4o", result.Model);
        Assert.Equal("high", result.Inference.ReasoningEffort);
        Assert.Equal(systemMessage, result.SystemMessage);
        Assert.Equal(["tool1", "tool2"], result.Tools.AvailableTools);
        Assert.Equal(["tool3"], result.Tools.ExcludedTools);
        Assert.Equal("/workspace", result.WorkingDirectory);
        Assert.Equal("/config", result.ConfigDirectory);
        Assert.Same(hooks, result.Hooks.Handlers);
        Assert.Same(infiniteSessions, result.State.InfiniteSessions);
        Assert.Same(permissionHandler, result.Permissions.OnRequest);
        Assert.Same(userInputHandler, result.Interaction.OnUserInputRequest);
        Assert.Equal(["skill1"], result.Skills.DisabledSkills);
        Assert.True(result.Events.Streaming);
    }

    [Fact]
    public void ToResumeSessionOptions_CopiesAllProperties()
    {
        // Arrange
        List<AIFunctionDeclaration> tools = [AIFunctionFactory.Create(() => "test", "TestFunc", "Test function")];
        var hooks = new SessionHooks();
        var infiniteSessions = new InfiniteSessionConfig();
        var systemMessage = new SystemMessageConfig { Mode = SystemMessageMode.Append, Content = "Be helpful" };
        Func<PermissionRequest, PermissionInvocation, Task<PermissionDecision>> permissionHandler = (_, _) => Task.FromResult(PermissionDecision.ApproveOnce());
        Func<UserInputRequest, UserInputInvocation, Task<UserInputResponse>> userInputHandler = (_, _) => Task.FromResult(new UserInputResponse { Answer = "input" });
        var mcpServers = new Dictionary<string, McpServerConfig> { ["server1"] = new McpStdioServerConfig() };

        var source = new CreateSessionOptions
        {
            Model = "gpt-4o",
            SystemMessage = systemMessage,
            WorkingDirectory = "/workspace",
            ConfigDirectory = "/config",
            Inference = new()
            {
                ReasoningEffort = "high",
                ReasoningSummary = ReasoningSummary.Detailed,
                ContextTier = ContextTier.LongContext,
            },
            Tools = new()
            {
                Definitions = tools,
                AvailableTools = ["tool1", "tool2"],
                ExcludedTools = ["tool3"],
            },
            Hooks = new() { Handlers = hooks },
            State = new() { InfiniteSessions = infiniteSessions },
            Permissions = new() { OnRequest = permissionHandler },
            Interaction = new() { OnUserInputRequest = userInputHandler },
            Mcp = new() { Servers = mcpServers },
            Skills = new() { DisabledSkills = ["skill1"] },
        };

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        Assert.Equal("gpt-4o", result.Model);
        Assert.Equal("high", result.Inference.ReasoningEffort);
        Assert.Equal(ReasoningSummary.Detailed, result.Inference.ReasoningSummary);
        Assert.Equal(ContextTier.LongContext, result.Inference.ContextTier);
        Assert.Equal(tools, result.Tools.Definitions);
        Assert.Same(systemMessage, result.SystemMessage);
        Assert.Equal(["tool1", "tool2"], result.Tools.AvailableTools);
        Assert.Equal(["tool3"], result.Tools.ExcludedTools);
        Assert.Equal("/workspace", result.WorkingDirectory);
        Assert.Equal("/config", result.ConfigDirectory);
        Assert.Same(hooks, result.Hooks.Handlers);
        Assert.Same(infiniteSessions, result.State.InfiniteSessions);
        Assert.Same(permissionHandler, result.Permissions.OnRequest);
        Assert.Same(userInputHandler, result.Interaction.OnUserInputRequest);
        Assert.Equal(mcpServers, result.Mcp.Servers);
        Assert.Equal(["skill1"], result.Skills.DisabledSkills);
        Assert.True(result.Events.Streaming);
    }

    [Fact]
    public void CopySessionOptions_WithNullSource_DefaultsRepositoryHooksToDisabled()
    {
        // Act
        CreateSessionOptions result = MicrosoftCopilotAgent.CopySessionOptions(null);

        // Assert
        Assert.False(result.Hooks.EnableRepositoryHooks);
        Assert.True(result.Events.Streaming);
    }

    [Fact]
    public void CopySessionOptions_WithRepositoryHooksUnset_DefaultsToDisabled()
    {
        // Arrange
        var source = new CreateSessionOptions();

        // Act
        CreateSessionOptions result = MicrosoftCopilotAgent.CopySessionOptions(source);

        // Assert
        Assert.False(result.Hooks.EnableRepositoryHooks);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void CopySessionOptions_WithRepositoryHooksConfigured_PreservesValue(bool enabled)
    {
        // Arrange
        var source = new CreateSessionOptions
        {
            Hooks = new() { EnableRepositoryHooks = enabled },
        };

        // Act
        CreateSessionOptions result = MicrosoftCopilotAgent.CopySessionOptions(source);

        // Assert
        Assert.Equal(enabled, result.Hooks.EnableRepositoryHooks);
    }

    [Fact]
    public void ToResumeSessionOptions_WithRepositoryHooksUnset_DefaultsToDisabled()
    {
        // Arrange
        var source = new CreateSessionOptions();

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        Assert.False(result.Hooks.EnableRepositoryHooks);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ToResumeSessionOptions_WithRepositoryHooksConfigured_PreservesValue(bool enabled)
    {
        // Arrange
        var source = new CreateSessionOptions
        {
            Hooks = new() { EnableRepositoryHooks = enabled },
        };

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        Assert.Equal(enabled, result.Hooks.EnableRepositoryHooks);
    }

    [Fact]
    public void ToResumeSessionOptions_WithGitHubToken_PreservesToken()
    {
        // Arrange
        var source = new CreateSessionOptions
        {
            GitHub = new() { Token = "per-session-token" },
        };

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        Assert.Equal("per-session-token", result.GitHub.Token);
    }

    [Fact]
    public void ToResumeSessionOptions_PreservesEverySharedProperty()
    {
        // Arrange
        PropertyInfo[] sharedProperties = typeof(SessionOptionsBase)
            .GetProperties(BindingFlags.Instance | BindingFlags.Public)
            .Where(property => property.CanRead && property.CanWrite)
            .ToArray();
        var source = new CreateSessionOptions();
        int valueIndex = 0;

        foreach (PropertyInfo property in sharedProperties)
        {
            object? existingNested = property.GetValue(source);
            if (existingNested is not null && property.PropertyType.Namespace == typeof(SessionOptionsBase).Namespace)
            {
                PopulateNestedOptions(existingNested, property.PropertyType, ref valueIndex);
            }
            else
            {
                property.SetValue(source, CreateNonDefaultValue(property.PropertyType, valueIndex++));
            }
        }

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        List<string> propertiesNotPreserved = [];
        foreach (PropertyInfo property in sharedProperties)
        {
            object? expectedValue = property.GetValue(source);
            object? actualValue = property.GetValue(result);

            if (expectedValue is not null && property.PropertyType.Namespace == typeof(SessionOptionsBase).Namespace)
            {
                if (actualValue is null)
                {
                    propertiesNotPreserved.Add(property.Name);
                    continue;
                }

                PropertyInfo[] nestedProperties = property.PropertyType
                    .GetProperties(BindingFlags.Instance | BindingFlags.Public)
                    .Where(nested => nested.CanRead && nested.CanWrite)
                    .ToArray();
                foreach (PropertyInfo nested in nestedProperties)
                {
                    if (!AreValuesEquivalent(nested.GetValue(expectedValue), nested.GetValue(actualValue)))
                    {
                        propertiesNotPreserved.Add($"{property.Name}.{nested.Name}");
                    }
                }
            }
            else if (!AreValuesEquivalent(expectedValue, actualValue))
            {
                propertiesNotPreserved.Add(property.Name);
            }
        }

        Assert.True(propertiesNotPreserved.Count == 0, $"Properties not preserved: {string.Join(", ", propertiesNotPreserved)}");
        Assert.Equal(typeof(SessionFilesystemOptions), result.Filesystem.GetType());
        Assert.Equal(typeof(SessionInstructionOptions), result.Instructions.GetType());
        Assert.IsType<ResumeSessionCanvasOptions>(result.Canvases);
    }

    [Fact]
    public void ToResumeSessionOptions_PreservesDefaultProviderExplicitNullAndOmission()
    {
        // Arrange
        var omittedSource = new CreateSessionOptions();
        var clearedSource = new CreateSessionOptions
        {
            Inference = new() { DefaultProvider = null },
        };

        // Act
        ResumeSessionOptions omittedResult = MicrosoftCopilotAgent.ToResumeSessionOptions(omittedSource);
        ResumeSessionOptions clearedResult = MicrosoftCopilotAgent.ToResumeSessionOptions(clearedSource);
        string omittedJson = JsonSerializer.Serialize(omittedResult.Inference);
        string clearedJson = JsonSerializer.Serialize(clearedResult.Inference);

        // Assert
        Assert.DoesNotContain("\"defaultProvider\"", omittedJson, StringComparison.Ordinal);
        Assert.Contains("\"defaultProvider\":null", clearedJson, StringComparison.Ordinal);
    }

    [Fact]
    public void ToResumeSessionOptions_WithNullSource_ReturnsDefaults()
    {
        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(null);

        // Assert
        Assert.Null(result.Model);
        Assert.Null(result.Inference.ReasoningEffort);
        Assert.Null(result.Inference.ReasoningSummary);
        Assert.Null(result.Inference.ContextTier);
        Assert.Null(result.Tools.Definitions);
        Assert.Null(result.SystemMessage);
        Assert.Null(result.Permissions.OnRequest);
        Assert.Null(result.Interaction.OnUserInputRequest);
        Assert.Null(result.Hooks.Handlers);
        Assert.Null(result.WorkingDirectory);
        Assert.Null(result.ConfigDirectory);
        Assert.False(result.Hooks.EnableRepositoryHooks);
        Assert.True(result.Events.Streaming);
        Assert.False(result.SuppressResumeEvent);
        Assert.Null(result.ContinuePendingWork);
        Assert.Null(result.Canvases.Open);
    }

    [Fact]
    public void ToResumeSessionOptions_RoundTripsReasoningSummary()
    {
        // Regression: ReasoningSummary controls whether the model returns readable
        // extended-thinking summaries. It must round-trip onto resumed turns, just like
        // ReasoningEffort, otherwise callers lose readable reasoning after the first turn.
        var source = new CreateSessionOptions
        {
            Inference = new()
            {
                ReasoningEffort = "high",
                ReasoningSummary = ReasoningSummary.Detailed,
            },
        };

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        Assert.Equal(ReasoningSummary.Detailed, result.Inference.ReasoningSummary);
        Assert.Equal("high", result.Inference.ReasoningEffort);
    }

    [Fact]
    public void CopySessionOptions_WithStreamingDisabled_PreservesStreamingValue()
    {
        // Arrange
        var source = new CreateSessionOptions
        {
            Model = "gpt-4o",
            Events = new() { Streaming = false },
        };

        // Act
        CreateSessionOptions result = MicrosoftCopilotAgent.CopySessionOptions(source);

        // Assert
        Assert.False(result.Events.Streaming);
    }

    [Fact]
    public void CopySessionOptions_WithStreamingNull_DefaultsToTrue()
    {
        // Arrange
        var source = new CreateSessionOptions
        {
            Model = "gpt-4o",
        };

        // Act
        CreateSessionOptions result = MicrosoftCopilotAgent.CopySessionOptions(source);

        // Assert
        Assert.True(result.Events.Streaming);
    }

    [Fact]
    public void ToResumeSessionOptions_WithStreamingDisabled_PreservesStreamingValue()
    {
        // Arrange
        var source = new CreateSessionOptions
        {
            Model = "gpt-4o",
            Events = new() { Streaming = false },
        };

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        Assert.False(result.Events.Streaming);
    }

    [Fact]
    public void ToResumeSessionOptions_WithStreamingNull_DefaultsToTrue()
    {
        // Arrange
        var source = new CreateSessionOptions
        {
            Model = "gpt-4o",
        };

        // Act
        ResumeSessionOptions result = MicrosoftCopilotAgent.ToResumeSessionOptions(source);

        // Assert
        Assert.True(result.Events.Streaming);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_AssistantMessageEventWhenStreaming_DoesNotEmitTextContent()
    {
        var assistantMessage = new AssistantMessageEvent
        {
            Data = new AssistantMessageData
            {
                MessageId = "msg-456",
                Content = "Some streamed content that was already delivered via delta events"
            }
        };
        CopilotClient copilotClient = CreateCopilotClient();
        const string TestId = "agent-id";
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, id: TestId, tools: null);
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(assistantMessage, isStreaming: true);

        // result.Text should be empty because content was already delivered via delta events.
        Assert.Empty(result.Text);
        Assert.DoesNotContain(result.Contents, c => c is TextContent);
    }

    /// <summary>A sparse SDK delta contributes no text but retains the event metadata that is available.</summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ConvertToAgentResponseUpdate_SparseAssistantDeltaKeepsAvailableMetadataAsync(bool includeMessageId)
    {
        // Arrange
        await using CopilotClient client = CreateCopilotClient();
        await using var agent = new MicrosoftCopilotAgent(client, id: "agent", tools: null);
        const string MessageId = "pending-message";
        var delta = new AssistantMessageDeltaEvent
        {
            Data = includeMessageId ? new AssistantMessageDeltaData { MessageId = MessageId, DeltaContent = null! } : null!,
            Timestamp = new DateTimeOffset(2026, 1, 1, 0, 0, 0, TimeSpan.Zero),
        };

        // Act
        var update = agent.ConvertToAgentResponseUpdate(delta);

        // Assert
        Assert.Empty(update.Text);
        Assert.Equal(includeMessageId ? MessageId : null, update.MessageId);
        Assert.Equal(delta.Timestamp, update.CreatedAt);
        Assert.Same(delta, Assert.IsType<TextContent>(Assert.Single(update.Contents)).RawRepresentation);
    }

    [Fact]
    public async Task StreamedAssistantEvents_AggregateTextAndUsageWithoutDuplicatingFinalMessageAsync()
    {
        // Arrange
        await using CopilotClient client = CreateCopilotClient();
        await using var agent = new MicrosoftCopilotAgent(client, id: "agent", tools: null);
        const string MessageId = "message";
        const string ResponseText = "Good morning";
        var secondDelta = new AssistantMessageDeltaEvent
        {
            Data = new AssistantMessageDeltaData { MessageId = MessageId, DeltaContent = " morning" },
            Timestamp = new DateTimeOffset(2026, 1, 1, 0, 0, 0, TimeSpan.Zero),
        };
        var finalMessage = new AssistantMessageEvent
        {
            Data = new AssistantMessageData { MessageId = MessageId, Content = ResponseText },
        };
        var usageEvent = new AssistantUsageEvent
        {
            Data = new AssistantUsageData
            {
                Model = "test-model",
                InputTokens = 12,
                OutputTokens = 2,
                CacheWriteTokens = 4,
                Cost = 3,
                Duration = TimeSpan.FromMilliseconds(125),
            },
        };
        // Act
        AgentResponseUpdate first = agent.ConvertToAgentResponseUpdate(new AssistantMessageDeltaEvent
        {
            Data = new AssistantMessageDeltaData { MessageId = MessageId, DeltaContent = "Good" },
        });
        AgentResponseUpdate second = agent.ConvertToAgentResponseUpdate(secondDelta);
        AgentResponseUpdate final = agent.ConvertToAgentResponseUpdate(finalMessage, isStreaming: true);
        AgentResponseUpdate usage = agent.ConvertToAgentResponseUpdate(usageEvent);
        AgentResponse response = await new[] { first, second, final, usage }.ToAsyncEnumerable().ToAgentResponseAsync();

        // Assert
        Assert.Equal(" morning", second.Text);
        Assert.Equal(MessageId, second.MessageId);
        Assert.Equal(secondDelta.Timestamp, second.CreatedAt);
        Assert.Same(secondDelta, Assert.Single(second.Contents).RawRepresentation);
        Assert.Equal("agent", response.AgentId);
        Assert.Equal(MessageId, response.ResponseId);
        Assert.Equal(ResponseText, response.Text);
        Assert.Equal(ChatRole.Assistant, Assert.Single(response.Messages, message => message.Text.Length > 0).Role);
        Assert.NotNull(response.Usage);
        Assert.Equal(14, response.Usage.TotalTokenCount);
        Assert.NotNull(response.Usage.AdditionalCounts);
        Assert.Equal(4, response.Usage.AdditionalCounts[nameof(AssistantUsageData.CacheWriteTokens)]);
        Assert.Equal(3, response.Usage.AdditionalCounts[nameof(AssistantUsageData.Cost)]);
        Assert.Equal(125, response.Usage.AdditionalCounts[nameof(AssistantUsageData.Duration)]);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_AssistantMessageEventWhenNotStreaming_EmitsTextContent()
    {
        // Arrange
        const string ExpectedContent = "Full response text from non-streaming session";
        var assistantMessage = new AssistantMessageEvent
        {
            Data = new AssistantMessageData
            {
                MessageId = "msg-789",
                Content = ExpectedContent
            }
        };
        CopilotClient copilotClient = CreateCopilotClient();
        const string TestId = "agent-id";
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, id: TestId, tools: null);

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(assistantMessage, isStreaming: false);

        // Assert - text must be emitted since no delta events precede it in non-streaming mode.
        Assert.Equal(ExpectedContent, result.Text);
        Assert.Contains(result.Contents, c => c is TextContent);
        TextContent textContent = (TextContent)result.Contents.Single(c => c is TextContent);
        Assert.Equal(ExpectedContent, textContent.Text);
        Assert.Same(assistantMessage, textContent.RawRepresentation);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_AssistantMessageEventWhenNotStreaming_HandlesEmptyContent()
    {
        // Arrange
        var assistantMessage = new AssistantMessageEvent
        {
            Data = new AssistantMessageData
            {
                MessageId = "msg-000",
                Content = string.Empty
            }
        };
        CopilotClient copilotClient = CreateCopilotClient();
        const string TestId = "agent-id";
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, id: TestId, tools: null);

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(assistantMessage, isStreaming: false);

        // Assert - should emit empty TextContent rather than throwing.
        Assert.Empty(result.Text);
        Assert.Contains(result.Contents, c => c is TextContent);
    }

    [Fact]
    public void ConvertToAgentResponseUpdate_AssistantMessageEventWhenNotStreaming_HandlesNullData()
    {
        // Arrange
        var assistantMessage = new AssistantMessageEvent
        {
            Data = null!
        };
        CopilotClient copilotClient = CreateCopilotClient();
        const string TestId = "agent-id";
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, id: TestId, tools: null);

        // Act
        AgentResponseUpdate result = agent.ConvertToAgentResponseUpdate(assistantMessage, isStreaming: false);

        // Assert - null Data should produce empty TextContent via null-propagation fallback.
        Assert.Empty(result.Text);
        Assert.Contains(result.Contents, c => c is TextContent);
        Assert.Null(result.MessageId);
        Assert.Null(result.ResponseId);
    }

    [Theory]
    [InlineData(42L, true)]
    [InlineData(0L, true)]
    [InlineData(null, true)]
    [InlineData(null, false)]
    public void ConvertToAgentResponseUpdate_AssistantUsageEvent_PreservesReasoningTokens(long? reasoningTokens, bool hasUsageData)
    {
        // Arrange
        CopilotClient copilotClient = CreateCopilotClient();
        var agent = new MicrosoftCopilotAgent(copilotClient, ownsClient: false, tools: null);
        var usageEvent = new AssistantUsageEvent
        {
            Data = hasUsageData ? new AssistantUsageData
            {
                Model = "test-model",
                InputTokens = 100,
                OutputTokens = 50,
                CacheReadTokens = 25,
                ReasoningTokens = reasoningTokens
            } : null!
        };
        // Act
        var result = agent.ConvertToAgentResponseUpdate(usageEvent);

        // Assert
        UsageContent usage = Assert.IsType<UsageContent>(Assert.Single(result.Contents));
        Assert.Equal(reasoningTokens, usage.Details.ReasoningTokenCount);
        Assert.Equal(hasUsageData ? 100L : null, usage.Details.InputTokenCount);
        Assert.Equal(hasUsageData ? 50L : null, usage.Details.OutputTokenCount);
        Assert.Equal(hasUsageData ? 25L : null, usage.Details.CachedInputTokenCount);
        Assert.Equal(hasUsageData ? 150L : 0L, usage.Details.TotalTokenCount);
    }

    /// <summary>
    /// Verifies that optional cost and timing data are carried alongside cache usage.
    /// </summary>
    [Fact]
    public void ConvertToAgentResponseUpdate_AssistantUsageEvent_PreservesAdditionalUsageCounts()
    {
        // Arrange
        var agent = new MicrosoftCopilotAgent(CreateCopilotClient(), ownsClient: false, tools: null);
        var usageEvent = new AssistantUsageEvent
        {
            Data = new AssistantUsageData
            {
                Model = "test-model",
                CacheWriteTokens = 8,
                Cost = 3,
                Duration = TimeSpan.FromMilliseconds(1250),
            },
        };

        // Act
        var result = agent.ConvertToAgentResponseUpdate(usageEvent);

        // Assert
        var usage = Assert.IsType<UsageContent>(Assert.Single(result.Contents));
        var counts = usage.Details.AdditionalCounts;
        Assert.NotNull(counts);
        Assert.Equal(8L, counts[nameof(AssistantUsageData.CacheWriteTokens)]);
        Assert.Equal(3L, counts[nameof(AssistantUsageData.Cost)]);
        Assert.Equal(1250L, counts[nameof(AssistantUsageData.Duration)]);
        Assert.Same(usageEvent, usage.RawRepresentation);
    }

    [Fact]
    public async Task Constructor_WithApprovalRequiredTool_InstallsAskPreToolUseHookAsync()
    {
        // Arrange
        AIFunction dangerousTool = AIFunctionFactory.Create(() => "sensitive", "ApprovalRequiredOperation", "A sensitive operation.");
        AIFunction plainTool = AIFunctionFactory.Create(() => "ok", "PlainOperation", "A normal operation.");
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, tools: [new ApprovalRequiredAIFunction(dangerousTool), plainTool]);

        // Assert - the provider installs a default OnPreToolUse that asks for the approval-required tool
        // (routing the decision to Permissions.OnRequest) and defers everything else.
        CreateSessionOptions sessionOptions = GetSessionOptionsFromAgent(agent);
        Assert.NotNull(sessionOptions.Hooks.Handlers?.OnPreToolUse);

        PreToolUseHookOutput? approvalDecision = await InvokePreToolUseAsync(sessionOptions, "ApprovalRequiredOperation");
        Assert.Equal("ask", approvalDecision?.PermissionDecision);
        Assert.False(string.IsNullOrEmpty(approvalDecision?.PermissionDecisionReason));

        PreToolUseHookOutput? plainDecision = await InvokePreToolUseAsync(sessionOptions, "PlainOperation");
        Assert.Null(plainDecision);
    }

    [Fact]
    public async Task Constructor_WithApprovalRequiredToolInSessionOptions_InstallsAskPreToolUseHookAsync()
    {
        // Arrange
        AIFunction dangerousTool = AIFunctionFactory.Create(() => "sensitive", "ApprovalRequiredOperation", "A sensitive operation.");
        CreateSessionOptions sessionOptions = new()
        {
            Tools = new() { Definitions = [new ApprovalRequiredAIFunction(dangerousTool)] },
        };
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, sessionOptions);

        // Assert
        CreateSessionOptions configured = GetSessionOptionsFromAgent(agent);
        Assert.NotNull(configured.Hooks.Handlers?.OnPreToolUse);
        PreToolUseHookOutput? decision = await InvokePreToolUseAsync(configured, "ApprovalRequiredOperation");
        Assert.Equal("ask", decision?.PermissionDecision);
    }

    [Fact]
    public void Constructor_WithNoApprovalRequiredTools_DoesNotInstallPreToolUseHook()
    {
        // Arrange
        AIFunction plainTool = AIFunctionFactory.Create(() => "ok", "PlainOperation", "A normal operation.");
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, tools: [plainTool]);

        // Assert - no approval-required tools means no hook is installed; tools flow through normally.
        CreateSessionOptions sessionOptions = GetSessionOptionsFromAgent(agent);
        Assert.Null(sessionOptions.Hooks.Handlers?.OnPreToolUse);
    }

    [Fact]
    public async Task Constructor_WithUserPreToolUseHook_PreservesItAndWarnsAsync()
    {
        // Arrange - the caller supplies their own OnPreToolUse hook and also registers an approval-required tool.
        AIFunction dangerousTool = AIFunctionFactory.Create(() => "sensitive", "ApprovalRequiredOperation", "A sensitive operation.");
        var userHookOutput = new PreToolUseHookOutput { PermissionDecision = "allow" };
        CreateSessionOptions sessionOptions = new()
        {
            Tools = new() { Definitions = [new ApprovalRequiredAIFunction(dangerousTool)] },
            Hooks = new()
            {
                Handlers = new SessionHooks
                {
                    OnPreToolUse = (input, invocation) => Task.FromResult<PreToolUseHookOutput?>(userHookOutput),
                },
            },
        };

        CapturingLoggerFactory loggerFactory = new();
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, sessionOptions, loggerFactory: loggerFactory);

        // Assert - the user's hook is preserved (not overridden), and a warning is logged for the unenforced tool.
        CreateSessionOptions configured = GetSessionOptionsFromAgent(agent);
        PreToolUseHookOutput? decision = await InvokePreToolUseAsync(configured, "ApprovalRequiredOperation");
        Assert.Same(userHookOutput, decision);

        (LogLevel Level, string Message) warning = Assert.Single(loggerFactory.Entries, e => e.Level == LogLevel.Warning);
        Assert.Contains("ApprovalRequiredOperation", warning.Message);
    }

    [Fact]
    public void Constructor_WithUserPreToolUseHookButNoApprovalRequiredTools_DoesNotWarn()
    {
        // Arrange
        AIFunction plainTool = AIFunctionFactory.Create(() => "ok", "PlainOperation", "A normal operation.");
        CreateSessionOptions sessionOptions = new()
        {
            Tools = new() { Definitions = [plainTool] },
            Hooks = new()
            {
                Handlers = new SessionHooks
                {
                    OnPreToolUse = (input, invocation) => Task.FromResult<PreToolUseHookOutput?>(null),
                },
            },
        };

        CapturingLoggerFactory loggerFactory = new();
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, sessionOptions, loggerFactory: loggerFactory);

        // Assert - nothing is being bypassed, so no warning is emitted.
        Assert.DoesNotContain(loggerFactory.Entries, e => e.Level == LogLevel.Warning);
    }

    [Fact]
    public void Constructor_WithApprovalRequiredTool_DoesNotMutateCallerHooksAndPreservesOtherHandlers()
    {
        // Arrange
        AIFunction dangerousTool = AIFunctionFactory.Create(() => "sensitive", "ApprovalRequiredOperation", "A sensitive operation.");
        Func<AgentStopHookInput, HookInvocation, Task<AgentStopHookOutput?>> agentStopHandler = (_, _) => Task.FromResult<AgentStopHookOutput?>(null);
        SessionHooks callerHandlers = new() { OnAgentStop = agentStopHandler };
        SessionHookOptions callerHookOptions = new() { Handlers = callerHandlers };
        CreateSessionOptions sessionOptions = new()
        {
            Tools = new() { Definitions = [new ApprovalRequiredAIFunction(dangerousTool)] },
            Hooks = callerHookOptions,
        };
        CopilotClient copilotClient = CreateCopilotClient();

        // Act
        var agent = new MicrosoftCopilotAgent(copilotClient, sessionOptions);

        // Assert - neither the caller's SessionHookOptions nor its SessionHooks instance is mutated,
        // and existing handlers are preserved on the cloned SessionHooks.
        Assert.Null(callerHandlers.OnPreToolUse);
        Assert.Same(callerHandlers, callerHookOptions.Handlers);
        Assert.Same(callerHookOptions, sessionOptions.Hooks);

        CreateSessionOptions configured = GetSessionOptionsFromAgent(agent);
        Assert.NotSame(callerHookOptions, configured.Hooks);
        Assert.NotSame(callerHandlers, configured.Hooks.Handlers);
        Assert.Same(agentStopHandler, configured.Hooks.Handlers!.OnAgentStop);
        Assert.NotNull(configured.Hooks.Handlers.OnPreToolUse);
    }

    [Fact]
    [UnsupportedOSPlatform("windows")]
    public async Task ProcessDataContentAttachmentsAsync_OnUnix_UsesOwnerOnlyPermissionsAsync()
    {
        Assert.SkipWhen(OperatingSystem.IsWindows(), "Unix file modes are not available on Windows.");

        // Arrange
        ChatMessage[] messages = CreateAttachmentMessages();

        // Act
        (List<AttachmentFile>? attachments, string? tempDir) = await InvokeProcessDataContentAttachmentsAsync(messages);
        string tempFilePath = Assert.Single(attachments!).Path;
        UnixFileMode directoryMode = File.GetUnixFileMode(tempDir!);
        UnixFileMode fileMode = File.GetUnixFileMode(tempFilePath);
        InvokeCleanupTempDir(tempDir);

        // Assert
        Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute, directoryMode);
        Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite, fileMode);
        Assert.False(Directory.Exists(tempDir));
    }

    [Fact]
    [SupportedOSPlatform("windows")]
    public async Task ProcessDataContentAttachmentsAsync_OnWindows_UsesProtectedOwnerOnlyAclAsync()
    {
        Assert.SkipUnless(OperatingSystem.IsWindows(), "Windows access control lists are not available on Unix.");

        // Arrange
        ChatMessage[] messages = CreateAttachmentMessages();
        SecurityIdentifier currentUser = WindowsIdentity.GetCurrent().User!;

        // Act
        (List<AttachmentFile>? attachments, string? tempDir) = await InvokeProcessDataContentAttachmentsAsync(messages);
        string tempFilePath = Assert.Single(attachments!).Path;
        DirectorySecurity directorySecurity = new DirectoryInfo(tempDir!).GetAccessControl();
        FileSecurity fileSecurity = new FileInfo(tempFilePath).GetAccessControl();
        InvokeCleanupTempDir(tempDir);

        // Assert
        Assert.True(directorySecurity.AreAccessRulesProtected);
        AssertOwnerOnlyAccess(directorySecurity, currentUser);
        Assert.True(fileSecurity.AreAccessRulesProtected);
        AssertOwnerOnlyAccess(fileSecurity, currentUser);
        Assert.False(Directory.Exists(tempDir));
    }

    [Fact]
    public async Task ProcessDataContentAttachmentsAsync_WhenSavingFails_RemovesTempDirectoryAsync()
    {
        // Arrange
        ChatMessage[] messages = CreateAttachmentMessages();
        string testRoot = Path.Join(Path.GetTempPath(), $"af_copilot_test_{Guid.NewGuid():N}");
        Directory.CreateDirectory(testRoot);
        using var cancellationTokenSource = new CancellationTokenSource();
        cancellationTokenSource.Cancel();

        try
        {
            MethodInfo method = GetProcessDataContentAttachmentsMethod();
            bool supportsIsolatedRoot = method.GetParameters().Length == 3;
            string searchRoot = supportsIsolatedRoot ? testRoot : Path.GetTempPath();
            HashSet<string> existingDirectories = Directory.GetDirectories(searchRoot, "af_copilot_*").ToHashSet();

            // Act
            await Assert.ThrowsAnyAsync<OperationCanceledException>(
                () => InvokeProcessDataContentAttachmentsAsync(messages, testRoot, cancellationTokenSource.Token));
            string[] leakedDirectories = Directory.GetDirectories(searchRoot, "af_copilot_*")
                .Where(path => !existingDirectories.Contains(path))
                .ToArray();

            foreach (string leakedDirectory in leakedDirectories)
            {
                Directory.Delete(leakedDirectory, recursive: true);
            }

            // Assert
            Assert.Empty(leakedDirectories);
        }
        finally
        {
            Directory.Delete(testRoot, recursive: true);
        }
    }

    [Fact]
    [Trait("Category", "Assurance")]
    [UnsupportedOSPlatform("windows")]
    public async Task ProcessDataContentAttachmentsAsync_OnUnix_DeniesDirectoryAccessToUnprivilegedUserAsync()
    {
        Assert.SkipWhen(OperatingSystem.IsWindows(), "Unix account permissions are not available on Windows.");

        // Arrange
        (string? runner, string[] prefix) = await GetUnprivilegedUserRunnerAsync();
        Assert.SkipWhen(runner is null, "This assurance test requires root with runuser or passwordless sudo.");
        ChatMessage[] messages = CreateAttachmentMessages();
        string controlDir = Path.Join(Path.GetTempPath(), $"af_copilot_control_{Guid.NewGuid():N}");
        Directory.CreateDirectory(
            controlDir,
            UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute |
            UnixFileMode.GroupRead | UnixFileMode.GroupExecute |
            UnixFileMode.OtherRead | UnixFileMode.OtherExecute);
        string? tempDir = null;

        try
        {
            (int controlExitCode, _, string controlError) = await RunProcessAsync(
                runner!,
                [.. prefix, "/bin/ls", "--", controlDir]);
            Assert.True(controlExitCode == 0, $"The unprivileged control listing failed: {controlError}");

            (List<AttachmentFile>? attachments, string? stagedTempDir) = await InvokeProcessDataContentAttachmentsAsync(messages);
            _ = Assert.Single(attachments!);
            tempDir = Assert.IsType<string>(stagedTempDir);

            // Act - list the staging directory as the unprivileged nobody account.
            (int exitCode, _, _) = await RunProcessAsync(runner, [.. prefix, "/bin/ls", "--", tempDir]);

            // Assert
            Assert.NotEqual(0, exitCode);
        }
        finally
        {
            InvokeCleanupTempDir(tempDir);
            Directory.Delete(controlDir);
        }
    }

    private static ChatMessage[] CreateAttachmentMessages()
        => [new ChatMessage(ChatRole.User, [new DataContent(new byte[] { 1, 2, 3 }, "application/octet-stream") { Name = "attachment.bin" }])];

    private static async Task<(List<AttachmentFile>? Attachments, string? TempDir)> InvokeProcessDataContentAttachmentsAsync(
        IEnumerable<ChatMessage> messages,
        string? tempRoot = null,
        CancellationToken cancellationToken = default)
    {
        MethodInfo method = GetProcessDataContentAttachmentsMethod();
        object?[] parameters = method.GetParameters().Length == 3
            ? [messages, tempRoot, cancellationToken]
            : [messages, cancellationToken];
        var task = (Task<(List<AttachmentFile>? Attachments, string? TempDir)>)method.Invoke(
            obj: null,
            parameters: parameters)!;
        return await task;
    }

    private static MethodInfo GetProcessDataContentAttachmentsMethod()
        => typeof(MicrosoftCopilotAgent).GetMethod(
            "ProcessDataContentAttachmentsAsync",
            BindingFlags.Static | BindingFlags.NonPublic)!;

    private static async Task<(string? Runner, string[] Prefix)> GetUnprivilegedUserRunnerAsync()
    {
        if (File.Exists("/usr/sbin/runuser"))
        {
            (int idExitCode, string userId, _) = await RunProcessAsync("/usr/bin/id", ["-u"]);
            if (idExitCode == 0 && userId.Trim() == "0")
            {
                return ("/usr/sbin/runuser", ["-u", "nobody", "--"]);
            }
        }

        if (File.Exists("/usr/bin/sudo"))
        {
            string[] prefix = ["-n", "-u", "nobody", "--"];
            (int sudoExitCode, _, _) = await RunProcessAsync("/usr/bin/sudo", [.. prefix, "/usr/bin/true"]);
            if (sudoExitCode == 0)
            {
                return ("/usr/bin/sudo", prefix);
            }
        }

        return (null, []);
    }

    private static async Task<(int ExitCode, string StandardOutput, string StandardError)> RunProcessAsync(
        string fileName,
        IEnumerable<string> arguments)
    {
        var startInfo = new ProcessStartInfo
        {
            FileName = fileName,
            RedirectStandardError = true,
            RedirectStandardOutput = true,
            UseShellExecute = false,
        };

        foreach (string argument in arguments)
        {
            startInfo.ArgumentList.Add(argument);
        }

        using var process = new Process { StartInfo = startInfo };
        Assert.True(process.Start());
        Task<string> standardOutput = process.StandardOutput.ReadToEndAsync();
        Task<string> standardError = process.StandardError.ReadToEndAsync();
        await process.WaitForExitAsync();
        return (process.ExitCode, await standardOutput, await standardError);
    }

    private static void InvokeCleanupTempDir(string? tempDir)
    {
        MethodInfo method = typeof(MicrosoftCopilotAgent).GetMethod(
            "CleanupTempDir",
            BindingFlags.Static | BindingFlags.NonPublic)!;
        method.Invoke(obj: null, parameters: [tempDir]);
    }

    [SupportedOSPlatform("windows")]
    private static void AssertOwnerOnlyAccess(FileSystemSecurity security, SecurityIdentifier currentUser)
    {
        AuthorizationRuleCollection rules = security.GetAccessRules(
            includeExplicit: true,
            includeInherited: true,
            targetType: typeof(SecurityIdentifier));

        FileSystemAccessRule rule = Assert.Single(rules.Cast<FileSystemAccessRule>());
        Assert.Equal(currentUser, rule.IdentityReference);
        Assert.Equal(AccessControlType.Allow, rule.AccessControlType);
        Assert.Equal(FileSystemRights.FullControl, rule.FileSystemRights);
    }

    private static object CreateNonDefaultValue(Type type, int index)
    {
        Type? nullableType = Nullable.GetUnderlyingType(type);
        if (nullableType is not null)
        {
            return nullableType == typeof(bool) ? false : CreateNonDefaultValue(nullableType, index);
        }

        if (type == typeof(bool))
        {
            return true;
        }

        if (type == typeof(string))
        {
            return $"value-{index}";
        }

        if (type == typeof(SessionLifecycleMode))
        {
            return SessionLifecycleMode.PerTurn;
        }

        if (type.IsEnum)
        {
            return Enum.GetValues(type).GetValue(0)!;
        }

        if (typeof(Delegate).IsAssignableFrom(type))
        {
            MethodInfo invokeMethod = type.GetMethod(nameof(Action.Invoke))!;
            ParameterExpression[] parameters = invokeMethod.GetParameters()
                .Select(parameter => Expression.Parameter(parameter.ParameterType, parameter.Name))
                .ToArray();
            Expression body = invokeMethod.ReturnType == typeof(void)
                ? Expression.Empty()
                : Expression.Default(invokeMethod.ReturnType);
            return Expression.Lambda(type, body, parameters).Compile();
        }

        if (type == typeof(int) || type == typeof(long))
        {
            return Convert.ChangeType(index + 1, type);
        }

        if (type.IsGenericType)
        {
            Type genericType = type.GetGenericTypeDefinition();
            Type[] genericArguments = type.GetGenericArguments();
            if (genericType == typeof(IList<>) || genericType == typeof(ICollection<>) || genericType == typeof(List<>))
            {
                object list = Activator.CreateInstance(typeof(List<>).MakeGenericType(genericArguments))!;
                if (genericArguments[0] == typeof(string))
                {
                    ((IList)list).Add($"item-{index}");
                }

                return list;
            }

            if (genericType == typeof(IDictionary<,>) || genericType == typeof(Dictionary<,>))
            {
                object dict = Activator.CreateInstance(typeof(Dictionary<,>).MakeGenericType(genericArguments))!;
                if (genericArguments[0] == typeof(string) && genericArguments[1] == typeof(bool))
                {
                    ((IDictionary)dict)[$"key-{index}"] = true;
                }

                return dict;
            }
        }

        if (type.IsInterface)
        {
            Type mockType = typeof(Mock<>).MakeGenericType(type);
            object mock = Activator.CreateInstance(mockType)!;
            PropertyInfo objectProperty = mockType.GetProperties()
                .Single(property => property.Name == nameof(Mock<object>.Object) && property.PropertyType == type);
            return objectProperty.GetValue(mock)!;
        }

        if (type == typeof(ExtensionSources) || type == typeof(GitHubMcpToolConfig))
        {
            object dto = Activator.CreateInstance(type)!;
            int dtoIndex = index;
            PopulateNestedOptions(dto, type, ref dtoIndex);
            return dto;
        }

        return RuntimeHelpers.GetUninitializedObject(type);
    }

    private static void PopulateNestedOptions(object target, Type declaredType, ref int valueIndex)
    {
        PropertyInfo[] properties = declaredType
            .GetProperties(BindingFlags.Instance | BindingFlags.Public)
            .Where(property => property.CanRead && property.CanWrite)
            .ToArray();

        foreach (PropertyInfo property in properties)
        {
            property.SetValue(target, CreateNonDefaultValue(property.PropertyType, valueIndex++));
        }
    }

    private static bool AreValuesEquivalent(object? expected, object? actual)
    {
        if (Equals(expected, actual))
        {
            return true;
        }

        if (expected is null || actual is null || expected is string || actual is string)
        {
            return false;
        }

        if (expected is IDictionary expectedDict && actual is IDictionary actualDict)
        {
            if (expectedDict.Count != actualDict.Count)
            {
                return false;
            }

            foreach (DictionaryEntry entry in expectedDict)
            {
                if (!actualDict.Contains(entry.Key) || !Equals(entry.Value, actualDict[entry.Key]))
                {
                    return false;
                }
            }

            return true;
        }

        if (expected is IEnumerable expectedSeq && actual is IEnumerable actualSeq)
        {
            return expectedSeq.Cast<object?>().SequenceEqual(actualSeq.Cast<object?>());
        }

        if (expected.GetType() == actual.GetType() &&
            (expected is ExtensionSources || expected is GitHubMcpToolConfig))
        {
            PropertyInfo[] dtoProperties = expected.GetType()
                .GetProperties(BindingFlags.Instance | BindingFlags.Public)
                .Where(property => property.CanRead && property.CanWrite)
                .ToArray();

            return dtoProperties.All(property =>
                AreValuesEquivalent(property.GetValue(expected), property.GetValue(actual)));
        }

        return false;
    }

    private static Task<PreToolUseHookOutput?> InvokePreToolUseAsync(CreateSessionOptions sessionOptions, string toolName)
    {
        var input = new PreToolUseHookInput { ToolName = toolName };
        return sessionOptions.Hooks.Handlers!.OnPreToolUse!(input, new HookInvocation());
    }

    private static CreateSessionOptions GetSessionOptionsFromAgent(MicrosoftCopilotAgent agent)
    {
        FieldInfo field = typeof(MicrosoftCopilotAgent).GetField(
            "_sessionOptions",
            BindingFlags.Instance | BindingFlags.NonPublic)!;
        return (CreateSessionOptions)field.GetValue(agent)!;
    }

    private sealed class CapturingLoggerFactory : ILoggerFactory
    {
        public List<(LogLevel Level, string Message)> Entries { get; } = [];

        public void AddProvider(ILoggerProvider provider)
        {
        }

        public ILogger CreateLogger(string categoryName) => new CapturingLogger(this.Entries);

        public void Dispose()
        {
        }

        private sealed class CapturingLogger(List<(LogLevel Level, string Message)> entries) : ILogger
        {
            public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;

            public bool IsEnabled(LogLevel logLevel) => true;

            public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
                => entries.Add((logLevel, formatter(state, exception)));
        }
    }
}
