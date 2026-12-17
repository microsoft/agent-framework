// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI;

/// <summary>
/// Provides an <see cref="AIAgent"/> that delegates to an <see cref="IChatClient"/> implementation.
/// </summary>
/// <remarks>
/// <para>
/// <strong>Security considerations:</strong> The <see cref="ChatClientAgent"/> orchestrates data flow across trust boundaries.
/// The underlying AI service is an external endpoint and LLM responses should be treated as untrusted output. Developers should be aware of:
/// <list type="bullet">
/// <item><description><strong>Hallucination:</strong> LLMs may generate plausible-sounding but factually incorrect information.
/// Do not treat LLM output as authoritative without verification.</description></item>
/// <item><description><strong>Indirect prompt injection:</strong> Data retrieved by tools, AI context providers, or chat history providers may
/// contain adversarial content designed to influence LLM behavior or exfiltrate data through tool calls.</description></item>
/// <item><description><strong>Malicious payloads:</strong> LLM output may contain content that is harmful if rendered or executed without
/// sanitization — for example, HTML/JavaScript for cross-site scripting, SQL for injection, or shell commands.</description></item>
/// <item><description><strong>Tool invocation:</strong> By default, all tools provided to the agent are invoked without user approval.
/// The AI selects which functions to call and with what arguments. Function arguments should be treated as untrusted input.
/// Developers should require explicit approval for tools with side effects, data sensitivity, or irreversibility.</description></item>
/// </list>
/// Developers should validate and sanitize LLM output before rendering it in HTML, executing it as code, using it in database queries,
/// or passing it to any security-sensitive context. Apply defense-in-depth by combining tool approval requirements with output validation.
/// </para>
/// <para>
/// <strong>Changing tools while approvals are outstanding:</strong> an approval request can outlive the deployment that issued it.
/// A pending request records the call the model asked for, including its arguments, and waits for a human — who may not be available
/// for some time, with the session suspended in the meantime. If the agent is upgraded while a request is outstanding and the tool it
/// refers to has changed shape, then when the session is reloaded and the user approves, the stored arguments no longer match the tool
/// and the call fails. The model is generally able to recover by calling the tool again in its new form, so this is not usually fatal,
/// but developers making breaking changes to an <see cref="ApprovalRequiredAIFunction"/> — renaming or removing parameters, or changing
/// their types — should expect it. Replacing a tool's implementation is a normal part of developing an agent and is not by itself a
/// problem.
/// </para>
/// <para>
/// <strong>Tools that become approval-required mid-flow:</strong> when a tool needs no approval, the framework answers on the caller's
/// behalf, and it may carry that answer to the following turn. Because approval requirements are re-checked on each turn, a tool that
/// has become an <see cref="ApprovalRequiredAIFunction"/> in the meantime does not inherit the earlier answer: the pending call is
/// rejected rather than executed, so it never runs without a human being asked. The model is normally able to recover by issuing the
/// call again, at which point it is surfaced for approval in the ordinary way. Applications that vary their tool set between turns
/// should therefore expect an occasional extra round-trip while a change takes effect.
/// </para>
/// </remarks>
public sealed partial class ChatClientAgent : AIAgent
{
    /// <summary>
    /// The key of the <see cref="ChatMessage.AdditionalProperties"/> entry that marks a response message persisted
    /// from a streaming run that was cancelled before completion.
    /// </summary>
    /// <remarks>
    /// This marker is only added when <see cref="ChatClientAgentOptions.PersistPartialMessagesOnCancellation"/> or
    /// <see cref="ChatClientAgentRunOptions.PersistPartialMessagesOnCancellation"/> is enabled. Its value is <see langword="true"/>.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public const string PartialResponseMessageMarkerKey = "agent_framework.partial_response_message";

    private readonly ChatClientAgentOptions? _agentOptions;
    private readonly HashSet<string> _aiContextProviderStateKeys;
    private readonly AIAgentMetadata _agentMetadata;
    private readonly ILogger _logger;
    private readonly Type _chatClientType;

    /// <summary>
    /// Initializes a new instance of the <see cref="ChatClientAgent"/> class.
    /// </summary>
    /// <param name="chatClient">The chat client to use when running the agent.</param>
    /// <param name="instructions">
    /// Optional system instructions that guide the agent's behavior. These instructions are provided to the <see cref="IChatClient"/>
    /// with each invocation to establish the agent's role and behavior.
    /// </param>
    /// <param name="name">
    /// Optional name for the agent. This name is used for identification and logging purposes.
    /// </param>
    /// <param name="description">
    /// Optional human-readable description of the agent's purpose and capabilities.
    /// This description can be useful for documentation and agent discovery scenarios.
    /// </param>
    /// <param name="tools">
    /// Optional collection of tools that the agent can invoke during conversations.
    /// These tools augment any tools that may be provided to the agent via <see cref="ChatOptions.Tools"/> when
    /// the agent is run.
    /// By default, all provided tools are invoked without user approval. The AI selects which functions to call and chooses
    /// the arguments — these arguments should be treated as untrusted input. Developers should require explicit approval
    /// for tools that have side effects, access sensitive data, or perform irreversible operations.
    /// </param>
    /// <param name="loggerFactory">
    /// Optional logger factory for creating loggers used by the agent and its components.
    /// </param>
    /// <param name="services">
    /// Optional service provider for resolving dependencies required by AI functions and other agent components.
    /// This is particularly important when using custom tools that require dependency injection.
    /// This is only relevant when the <see cref="IChatClient"/> doesn't already contain a <see cref="FunctionInvokingChatClient"/>
    /// and the <see cref="ChatClientAgent"/> needs to insert one.
    /// </param>
    /// <exception cref="ArgumentNullException"><paramref name="chatClient"/> is <see langword="null"/>.</exception>
    public ChatClientAgent(IChatClient chatClient, string? instructions = null, string? name = null, string? description = null, IList<AITool>? tools = null, ILoggerFactory? loggerFactory = null, IServiceProvider? services = null)
        : this(
              chatClient,
              new ChatClientAgentOptions
              {
                  ChatOptions = (tools is null && string.IsNullOrWhiteSpace(instructions)) ? null : new ChatOptions
                  {
                      Tools = tools,
                      Instructions = instructions
                  },
                  Name = name,
                  Description = description
              },
              loggerFactory,
              services)
    {
    }

    /// <summary>
    /// Initializes a new instance of the <see cref="ChatClientAgent"/> class.
    /// </summary>
    /// <param name="chatClient">The chat client to use when running the agent.</param>
    /// <param name="options">
    /// Configuration options that control all aspects of the agent's behavior, including chat settings,
    /// chat history provider factories, context provider factories, and other advanced configurations.
    /// </param>
    /// <param name="loggerFactory">
    /// Optional logger factory for creating loggers used by the agent and its components.
    /// </param>
    /// <param name="services">
    /// Optional service provider for resolving dependencies required by AI functions and other agent components.
    /// This is particularly important when using custom tools that require dependency injection.
    /// This is only relevant when the <see cref="IChatClient"/> doesn't already contain a <see cref="FunctionInvokingChatClient"/>
    /// and the <see cref="ChatClientAgent"/> needs to insert one.
    /// </param>
    /// <exception cref="ArgumentNullException"><paramref name="chatClient"/> is <see langword="null"/>.</exception>
    public ChatClientAgent(IChatClient chatClient, ChatClientAgentOptions? options, ILoggerFactory? loggerFactory = null, IServiceProvider? services = null)
    {
        _ = Throw.IfNull(chatClient);

        // Options must be cloned since ChatClientAgentOptions is mutable.
        this._agentOptions = options?.Clone();

        this._agentMetadata = new AIAgentMetadata(chatClient.GetService<ChatClientMetadata>()?.ProviderName);

        // Get the type of the chat client before wrapping it as an agent invoking chat client.
        this._chatClientType = chatClient.GetType();

        // If the user has not opted out of using our default decorators, we wrap the chat client.
        this.ChatClient = options?.UseProvidedChatClientAsIs is true ? chatClient : chatClient.WithDefaultAgentMiddleware(options, services);

        // Use the ChatHistoryProvider from options if provided.
        // If one was not provided, and we later find out that the underlying service does not manage chat history server-side,
        // we will use the default InMemoryChatHistoryProvider at that time.
        this.ChatHistoryProvider = options?.ChatHistoryProvider ?? new InMemoryChatHistoryProvider();
        this.AIContextProviders = this._agentOptions?.AIContextProviders as IReadOnlyList<AIContextProvider> ?? this._agentOptions?.AIContextProviders?.ToList();

        // Validate that no two providers share any StateKeys, since they would overwrite each other's state in the session.
        this._aiContextProviderStateKeys = ValidateAndCollectStateKeys(this._agentOptions?.AIContextProviders, this.ChatHistoryProvider);

        this._logger = (loggerFactory ?? chatClient.GetService<ILoggerFactory>() ?? NullLoggerFactory.Instance).CreateLogger<ChatClientAgent>();

        // Warn if using a custom chat client stack with simulated service stored persistence but no PerServiceCallChatHistoryPersistingChatClient.
        this.WarnOnMissingPerServiceCallChatHistoryPersistingChatClient();
    }

    /// <summary>
    /// Gets the underlying chat client used by the agent to invoke chat completions.
    /// </summary>
    /// <value>
    /// The <see cref="IChatClient"/> instance that backs this agent.
    /// </value>
    /// <remarks>
    /// This may return the original client provided when the <see cref="ChatClientAgent"/> was constructed, or it may
    /// return a pipeline of decorating <see cref="IChatClient"/> instances applied around that inner client.
    /// </remarks>
    public IChatClient ChatClient { get; }

    /// <summary>
    /// Gets the <see cref="ChatHistoryProvider"/> used by this agent, to support cases where the chat history is not stored by the agent service.
    /// </summary>
    /// <remarks>
    /// This property may be null in case the agent stores messages in the underlying agent service.
    /// </remarks>
    public ChatHistoryProvider? ChatHistoryProvider { get; private set; }

    /// <summary>
    /// Gets the list of <see cref="AIContextProvider"/> instances used by this agent, to support cases where additional context is needed for each agent run.
    /// </summary>
    /// <remarks>
    /// This property may be null in case no additional context providers were configured.
    /// </remarks>
    public IReadOnlyList<AIContextProvider>? AIContextProviders { get; }

    /// <inheritdoc/>
    protected override string? IdCore => this._agentOptions?.Id;

    /// <inheritdoc/>
    public override string? Name => this._agentOptions?.Name;

    /// <inheritdoc/>
    public override string? Description => this._agentOptions?.Description;

    /// <summary>
    /// Gets the system instructions that guide the agent's behavior during conversations.
    /// </summary>
    /// <value>
    /// A string containing the system instructions that are provided to the underlying chat client
    /// to establish the agent's role, personality, and behavioral guidelines. May be <see langword="null"/>
    /// if no specific instructions were configured.
    /// </value>
    /// <remarks>
    /// These instructions are typically provided to the AI model as system messages to establish
    /// the context and expected behavior for the agent's responses.
    /// </remarks>
    public string? Instructions => this._agentOptions?.ChatOptions?.Instructions;

    /// <summary>
    /// Gets of the default <see cref="ChatOptions"/> used by the agent.
    /// </summary>
    internal ChatOptions? ChatOptions => this._agentOptions?.ChatOptions;

    /// <inheritdoc/>
    protected override async Task<AgentResponse> RunCoreAsync(
        IEnumerable<ChatMessage> messages,
        AgentSession? session = null,
        AgentRunOptions? options = null,
        CancellationToken cancellationToken = default)
    {
        var inputMessages = Throw.IfNull(messages) as IReadOnlyCollection<ChatMessage> ?? messages.ToList();

#pragma warning disable MAAI001
        FeatureUsage.MarkUsed((int)FeatureIndex.CoreAgent);
#pragma warning restore MAAI001

        // Collect the usage reported by sub-agents invoked during this run (including by context providers),
        // so that it can be rolled up into this run's usage.
        var subAgentUsage = new SubAgentUsageScope.UsageAccumulator();
        SubAgentUsageScope.Current = subAgentUsage;

        (ChatClientAgentSession safeSession,
         ChatOptions? chatOptions,
         List<ChatMessage> inputMessagesForChatClient,
         ChatClientAgentContinuationToken? _) =
            await this.PrepareSessionAndMessagesAsync(session, inputMessages, options, cancellationToken).ConfigureAwait(false);

        // Update the run context with the resolved session so any downstream classes
        // always have a valid session, even when the caller passed null.
        EnsureRunContextHasSession(safeSession);

        var chatClient = this.ChatClient;
        chatClient = ApplyRunOptionsTransformations(options, chatClient);

        var loggingAgentName = this.GetLoggingAgentName();
        this._logger.LogAgentChatClientInvokingAgent(nameof(RunAsync), this.Id, loggingAgentName, this._chatClientType);

        // Call the IChatClient and notify the AIContextProvider of any failures.
        ChatResponse chatResponse;
        try
        {
            chatResponse = await chatClient.GetResponseAsync(inputMessagesForChatClient, chatOptions, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception ex)
        {
            await this.NotifyProvidersOfFailureAtEndOfRunAsync(safeSession, ex, inputMessagesForChatClient, chatOptions, cancellationToken).ConfigureAwait(false);
            throw;
        }

        this._logger.LogAgentChatClientInvokedAgent(nameof(RunAsync), this.Id, loggingAgentName, this._chatClientType, inputMessages.Count);

        // We can derive the type of supported session from whether we have a conversation id,
        // so let's update it and set the conversation id for the service session case.
        var forceEndOfRunPersistence = chatOptions?.ContinuationToken is not null || chatOptions?.AllowBackgroundResponses is true;
        this.UpdateSessionConversationIdAtEndOfRun(safeSession, chatResponse.ConversationId, cancellationToken, forceUpdate: forceEndOfRunPersistence);

        // Ensure that the author name is set for each message in the response. Service responses are normally normalized
        // as they arrive by PromptCachePreservingChatClient; keeping this end-of-run pass covers messages synthesized by
        // FunctionInvokingChatClient (such as tool-result messages) and custom UseProvidedChatClientAsIs pipelines.
        foreach (ChatMessage chatResponseMessage in chatResponse.Messages)
        {
            chatResponseMessage.AuthorName ??= this.Name;
        }

        // Notify providers of all new messages unless persistence is handled per-service-call by the decorator.
        // When background responses are allowed, force notification since per-service-call persistence
        // is unreliable (the caller may stop consuming the stream before the decorator can persist).
        await this.NotifyProvidersOfNewMessagesAtEndOfRunAsync(safeSession, inputMessagesForChatClient, chatResponse.Messages, chatOptions, cancellationToken, forceNotify: forceEndOfRunPersistence).ConfigureAwait(false);

        // Roll up the usage of any sub-agents invoked during this run. The function-invoking client only reports the
        // usage of the model calls it made itself, so this has to happen after it returns.
        if (subAgentUsage.GetTotal() is { } subAgentTotal)
        {
            chatResponse.Usage = SubAgentUsageScope.Merge(chatResponse.Usage, subAgentTotal);
        }

        return new AgentResponse(chatResponse)
        {
            AgentId = this.Id,
            ContinuationToken = WrapContinuationToken(chatResponse.ContinuationToken)
        };
    }

    /// <summary>
    /// Configures the specified <see cref="IChatClient"/> instance based on the provided run options and chat options.
    /// </summary>
    /// <remarks>This method applies transformations and customizations to the chat client and chat options
    /// based on the provided <paramref name="options"/>. If no applicable options are provided, the original <paramref
    /// name="chatClient"/> is returned unchanged.</remarks>
    /// <param name="options">The run options to apply. If <paramref name="options"/> is of type <see cref="ChatClientAgentRunOptions"/>,
    /// additional configuration such as tool transformations and custom chat client creation may be applied.</param>
    /// <param name="chatClient">The <see cref="IChatClient"/> instance to configure. If a custom chat client factory is provided in <see
    /// cref="ChatClientAgentRunOptions.ChatClientFactory"/>, a new <see cref="IChatClient"/> instance may be created.</param>
    /// <returns>The configured <see cref="IChatClient"/> instance. If a custom chat client factory is used, the returned
    /// instance may differ from the input <paramref name="chatClient"/>.</returns>
    private static IChatClient ApplyRunOptionsTransformations(AgentRunOptions? options, IChatClient chatClient)
    {
        if (options is ChatClientAgentRunOptions agentChatOptions && agentChatOptions.ChatClientFactory is not null)
        {
            // If we have a custom chat client factory, we should use it to create a new chat client with the transformed tools.
            chatClient = agentChatOptions.ChatClientFactory(chatClient);
            _ = Throw.IfNull(chatClient);
        }

        return chatClient;
    }

    /// <inheritdoc/>
    protected override async IAsyncEnumerable<AgentResponseUpdate> RunCoreStreamingAsync(
        IEnumerable<ChatMessage> messages,
        AgentSession? session = null,
        AgentRunOptions? options = null,
        [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        var inputMessages = Throw.IfNull(messages) as IReadOnlyCollection<ChatMessage> ?? messages.ToList();

#pragma warning disable MAAI001
        FeatureUsage.MarkUsed((int)FeatureIndex.CoreAgent);
#pragma warning restore MAAI001

        // Collect the usage reported by sub-agents invoked during this run (including by context providers),
        // so that it can be rolled up into this run's usage. The scope is re-established after each yield, since
        // the code resumes in the caller's execution context.
        var subAgentUsage = new SubAgentUsageScope.UsageAccumulator();
        SubAgentUsageScope.Current = subAgentUsage;

        (ChatClientAgentSession safeSession,
         ChatOptions? chatOptions,
         List<ChatMessage> inputMessagesForChatClient,
         ChatClientAgentContinuationToken? continuationToken) =
            await this.PrepareSessionAndMessagesAsync(session, inputMessages, options, cancellationToken).ConfigureAwait(false);

        // Update the run context with the resolved session so any downstream classes
        // always have a valid session, even when the caller passed null.
        EnsureRunContextHasSession(safeSession);

        var chatClient = this.ChatClient;

        chatClient = ApplyRunOptionsTransformations(options, chatClient);

        var loggingAgentName = this.GetLoggingAgentName();

        this._logger.LogAgentChatClientInvokingAgent(nameof(RunStreamingAsync), this.Id, loggingAgentName, this._chatClientType);

        List<ChatResponseUpdate> responseUpdates = GetResponseUpdates(continuationToken);

        IAsyncEnumerator<ChatResponseUpdate> responseUpdatesEnumerator;

        try
        {
            // Using the enumerator to ensure we consider the case where no updates are returned for notification.
            responseUpdatesEnumerator = chatClient.GetStreamingResponseAsync(inputMessagesForChatClient, chatOptions, cancellationToken).GetAsyncEnumerator(cancellationToken);
        }
        catch (Exception ex)
        {
            await this.NotifyProvidersOfFailureAtEndOfRunAsync(safeSession, ex, GetInputMessages(inputMessagesForChatClient, continuationToken), chatOptions, cancellationToken).ConfigureAwait(false);
            throw;
        }

        this._logger.LogAgentChatClientInvokedStreamingAgent(nameof(RunStreamingAsync), this.Id, loggingAgentName, this._chatClientType);

        // Ensure the inner enumerator is always disposed, even if the consumer breaks out early
        // (e.g. ToolApprovalAgent does `yield break` after emitting an approval request). Without
        // this, downstream decorators like PerServiceCallChatHistoryPersistingChatClient would be
        // left suspended at `yield return`, never running their finally blocks, and any in-flight
        // FunctionResultContent / FunctionCallContent state would not be persisted before the next
        // turn, leaving the next request to the model with dangling tool calls.
        ChatClientAgentContinuationToken? lastContinuationToken = null;
        try
        {
            bool hasUpdates;
            try
            {
                // Ensure we start the streaming request
                hasUpdates = await responseUpdatesEnumerator.MoveNextAsync().ConfigureAwait(false);
            }
            catch (Exception ex) when (this.ShouldNotifyProvidersOfPartialMessagesAtEndOfRun(ex, safeSession, chatOptions, options, continuationToken, responseUpdates, cancellationToken))
            {
                await this.NotifyProvidersOfPartialMessagesOnCancellationAsync(safeSession, GetInputMessages(inputMessagesForChatClient, continuationToken), responseUpdates, chatOptions).ConfigureAwait(false);
                throw;
            }
            catch (Exception ex)
            {
                await this.NotifyProvidersOfFailureAtEndOfRunAsync(safeSession, ex, GetInputMessages(inputMessagesForChatClient, continuationToken), chatOptions, cancellationToken).ConfigureAwait(false);
                throw;
            }

            while (hasUpdates)
            {
                var update = responseUpdatesEnumerator.Current;
                if (update is not null)
                {
                    update.AuthorName ??= this.Name;

                    responseUpdates.Add(update);

                    lastContinuationToken = WrapContinuationToken(update.ContinuationToken, GetInputMessages(inputMessages, continuationToken), responseUpdates);
                    yield return new(update)
                    {
                        AgentId = this.Id,
                        ContinuationToken = lastContinuationToken
                    };
                }

                try
                {
                    // Re-ensure the run context has the resolved session before each MoveNextAsync.
                    // The base class RunStreamingAsync restores the original context (potentially with
                    // null session) after each yield, so we must re-establish it for the decorator.
                    EnsureRunContextHasSession(safeSession);

                    // Likewise, re-establish the sub-agent usage scope for any tools invoked while resuming.
                    SubAgentUsageScope.Current = subAgentUsage;
                    hasUpdates = await responseUpdatesEnumerator.MoveNextAsync().ConfigureAwait(false);
                }
                catch (Exception ex) when (this.ShouldNotifyProvidersOfPartialMessagesAtEndOfRun(ex, safeSession, chatOptions, options, continuationToken, responseUpdates, cancellationToken))
                {
                    await this.NotifyProvidersOfPartialMessagesOnCancellationAsync(safeSession, GetInputMessages(inputMessagesForChatClient, continuationToken), responseUpdates, chatOptions).ConfigureAwait(false);
                    throw;
                }
                catch (Exception ex)
                {
                    await this.NotifyProvidersOfFailureAtEndOfRunAsync(safeSession, ex, GetInputMessages(inputMessagesForChatClient, continuationToken), chatOptions, cancellationToken).ConfigureAwait(false);
                    throw;
                }
            }

            var chatResponse = responseUpdates.ToChatResponse();

            var forceEndOfRunPersistence = continuationToken is not null || chatOptions?.AllowBackgroundResponses is true;

            // We can derive the type of supported session from whether we have a conversation id,
            // so let's update it and set the conversation id for the service session case.
            this.UpdateSessionConversationIdAtEndOfRun(safeSession, chatResponse.ConversationId, cancellationToken, forceUpdate: forceEndOfRunPersistence);

            // Notify providers of all new messages unless persistence is handled per-service-call by the decorator.
            // When resuming from a continuation token or using background responses, force notification
            // to send the combined data (per-service-call persistence is unreliable for these scenarios).
            await this.NotifyProvidersOfNewMessagesAtEndOfRunAsync(safeSession, GetInputMessages(inputMessagesForChatClient, continuationToken), chatResponse.Messages, chatOptions, cancellationToken, forceNotify: forceEndOfRunPersistence).ConfigureAwait(false);
        }
        finally
        {
            await responseUpdatesEnumerator.DisposeAsync().ConfigureAwait(false);
        }

        // Roll up the usage of any sub-agents invoked during this run as a final update carrying only usage, so that
        // aggregating the stream (e.g. with ToAgentResponse) includes it. The function-invoking client only reports
        // the usage of the model calls it made itself.
        if (subAgentUsage.GetTotal() is { } subAgentTotal)
        {
            // No role, author name or message id is set, so that aggregation attaches it to the last message rather
            // than starting a new one. The continuation token of the last update is preserved so that the final
            // update still reflects whether the response can be resumed.
            yield return new AgentResponseUpdate(role: null, contents: [SubAgentUsageScope.CreateSubAgentUsageContent(subAgentTotal)])
            {
                AgentId = this.Id,
                ContinuationToken = lastContinuationToken,
            };
        }
    }

    /// <inheritdoc/>
    public override object? GetService(Type serviceType, object? serviceKey = null) =>
        base.GetService(serviceType, serviceKey) ??
        (serviceType == typeof(AIAgentMetadata) ? this._agentMetadata
        : serviceType == typeof(IChatClient) ? this.ChatClient
        : serviceType == typeof(ChatOptions) ? this._agentOptions?.ChatOptions
        : serviceType == typeof(ChatClientAgentOptions) ? this._agentOptions
        : this.AIContextProviders?.Select(provider => provider.GetService(serviceType, serviceKey)).FirstOrDefault(s => s is not null)
        ?? this.ChatHistoryProvider?.GetService(serviceType, serviceKey)
        ?? this.ChatClient.GetService(serviceType, serviceKey));

    /// <inheritdoc/>
    protected override ValueTask<AgentSession> CreateSessionCoreAsync(CancellationToken cancellationToken = default)
    {
        return new(new ChatClientAgentSession());
    }

    /// <summary>
    /// Creates a new agent session instance using an existing conversation identifier to continue that conversation.
    /// </summary>
    /// <param name="conversationId">The identifier of an existing conversation to continue.</param>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests.</param>
    /// <returns>
    /// A value task representing the asynchronous operation. The task result contains a new <see cref="AgentSession"/> instance configured to work with the specified conversation.
    /// </returns>
    /// <remarks>
    /// <para>
    /// This method creates an <see cref="AgentSession"/> that relies on server-side chat history storage, where the chat history
    /// is maintained by the underlying AI service rather than by a local <see cref="ChatHistoryProvider"/>.
    /// </para>
    /// <para>
    /// Agent threads created with this method will only work with <see cref="ChatClientAgent"/>
    /// instances that support server-side conversation storage through their underlying <see cref="IChatClient"/>.
    /// </para>
    /// </remarks>
    public ValueTask<AgentSession> CreateSessionAsync(string conversationId, CancellationToken cancellationToken = default)
    {
        return new(new ChatClientAgentSession()
        {
            ConversationId = conversationId,
        });
    }

    /// <inheritdoc/>
    protected override ValueTask<JsonElement> SerializeSessionCoreAsync(AgentSession session, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
    {
        _ = Throw.IfNull(session);

        if (session is not ChatClientAgentSession typedSession)
        {
            throw new InvalidOperationException($"The provided session type '{session.GetType().Name}' is not compatible with this agent. Only sessions of type '{nameof(ChatClientAgentSession)}' can be serialized by this agent.");
        }

        return new(typedSession.Serialize(jsonSerializerOptions));
    }

    /// <inheritdoc/>
    protected override ValueTask<AgentSession> DeserializeSessionCoreAsync(JsonElement serializedState, JsonSerializerOptions? jsonSerializerOptions = null, CancellationToken cancellationToken = default)
    {
        return new(ChatClientAgentSession.Deserialize(serializedState, jsonSerializerOptions));
    }

    #region Private

    /// <summary>
    /// Notifies the <see cref="ChatHistoryProvider"/> and all <see cref="AIContextProviders"/> of successfully completed messages.
    /// </summary>
    /// <remarks>
    /// This method is also called by <see cref="PerServiceCallChatHistoryPersistingChatClient"/> to persist messages per-service-call.
    /// </remarks>
    internal async Task NotifyProvidersOfNewMessagesAsync(
        ChatClientAgentSession session,
        IEnumerable<ChatMessage> requestMessages,
        IEnumerable<ChatMessage> responseMessages,
        ChatOptions? chatOptions,
        CancellationToken cancellationToken)
    {
        ChatHistoryProvider? chatHistoryProvider = this.ResolveChatHistoryProvider(session, chatOptions);

        if (chatHistoryProvider is not null)
        {
            var invokedContext = new ChatHistoryProvider.InvokedContext(this, session, requestMessages, responseMessages);
            await chatHistoryProvider.InvokedAsync(invokedContext, cancellationToken).ConfigureAwait(false);
        }

        if (this.AIContextProviders is { Count: > 0 } contextProviders)
        {
            AIContextProvider.InvokedContext invokedContext = new(this, session, requestMessages, responseMessages);

            foreach (var contextProvider in contextProviders)
            {
                await contextProvider.InvokedAsync(invokedContext, cancellationToken).ConfigureAwait(false);
            }
        }
    }

    /// <summary>
    /// Notifies the <see cref="ChatHistoryProvider"/> and all <see cref="AIContextProviders"/> of a failure during a service call.
    /// </summary>
    /// <remarks>
    /// This method is also called by <see cref="PerServiceCallChatHistoryPersistingChatClient"/> to report failures per-service-call.
    /// </remarks>
    internal async Task NotifyProvidersOfFailureAsync(
        ChatClientAgentSession session,
        Exception ex,
        IEnumerable<ChatMessage> requestMessages,
        ChatOptions? chatOptions,
        CancellationToken cancellationToken)
    {
        ChatHistoryProvider? chatHistoryProvider = this.ResolveChatHistoryProvider(session, chatOptions);

        if (chatHistoryProvider is not null)
        {
            var invokedContext = new ChatHistoryProvider.InvokedContext(this, session, requestMessages, ex);
            await chatHistoryProvider.InvokedAsync(invokedContext, cancellationToken).ConfigureAwait(false);
        }

        if (this.AIContextProviders is { Count: > 0 } contextProviders)
        {
            AIContextProvider.InvokedContext invokedContext = new(this, session, requestMessages, ex);

            foreach (var contextProvider in contextProviders)
            {
                await contextProvider.InvokedAsync(invokedContext, cancellationToken).ConfigureAwait(false);
            }
        }
    }

    /// <summary>
    /// Configures and returns chat options by merging the provided run options with the agent's default chat options.
    /// </summary>
    /// <remarks>This method prioritizes the chat options provided in <paramref name="runOptions"/> over the
    /// agent's default chat options. Any unset properties in the run options will be filled using the agent's chat
    /// options. If both are <see langword="null"/>, the method returns <see langword="null"/>.</remarks>
    /// <param name="runOptions">Optional run options that may include specific chat configuration settings.</param>
    /// <returns>A <see cref="ChatOptions"/> object representing the merged chat configuration, or <see langword="null"/> if
    /// neither the run options nor the agent's chat options are available.</returns>
    private (ChatOptions?, ChatClientAgentContinuationToken?) CreateConfiguredChatOptions(AgentRunOptions? runOptions)
    {
        ChatOptions? requestChatOptions = (runOptions as ChatClientAgentRunOptions)?.ChatOptions?.Clone();

        // If no agent chat options were provided, return the request chat options with just agent run options overrides.
        if (this._agentOptions?.ChatOptions is null)
        {
            return ApplyAgentRunOptionsOverrides(requestChatOptions, runOptions);
        }

        // If no request chat options were provided, use the agent's chat options clone with agent run options overrides.
        if (requestChatOptions is null)
        {
            return ApplyAgentRunOptionsOverrides(this._agentOptions?.ChatOptions.Clone(), runOptions);
        }

        // If both are present, we need to merge them.
        // The merge strategy will prioritize the request options over the agent options,
        // and will fill the blanks with agent options where the request options were not set.
        requestChatOptions.AllowMultipleToolCalls ??= this._agentOptions.ChatOptions.AllowMultipleToolCalls;
        requestChatOptions.ConversationId ??= this._agentOptions.ChatOptions.ConversationId;
        requestChatOptions.FrequencyPenalty ??= this._agentOptions.ChatOptions.FrequencyPenalty;
        requestChatOptions.MaxOutputTokens ??= this._agentOptions.ChatOptions.MaxOutputTokens;
        requestChatOptions.ModelId ??= this._agentOptions.ChatOptions.ModelId;
        requestChatOptions.PresencePenalty ??= this._agentOptions.ChatOptions.PresencePenalty;
        requestChatOptions.ResponseFormat ??= this._agentOptions.ChatOptions.ResponseFormat;
        requestChatOptions.Reasoning ??= this._agentOptions.ChatOptions.Reasoning;
        requestChatOptions.Seed ??= this._agentOptions.ChatOptions.Seed;
        requestChatOptions.Temperature ??= this._agentOptions.ChatOptions.Temperature;
        requestChatOptions.TopP ??= this._agentOptions.ChatOptions.TopP;
        requestChatOptions.TopK ??= this._agentOptions.ChatOptions.TopK;
        requestChatOptions.ToolMode ??= this._agentOptions.ChatOptions.ToolMode;

        // Merge instructions by concatenating them if both are present.
        requestChatOptions.Instructions = !string.IsNullOrWhiteSpace(requestChatOptions.Instructions) && !string.IsNullOrWhiteSpace(this.Instructions)
            ? $"{this.Instructions}\n{requestChatOptions.Instructions}"
            : (!string.IsNullOrWhiteSpace(requestChatOptions.Instructions)
            ? requestChatOptions.Instructions
            : this.Instructions);

        // Merge only the additional properties from the agent if they are not already set in the request options.
        if (requestChatOptions.AdditionalProperties is not null && this._agentOptions.ChatOptions.AdditionalProperties is not null)
        {
            foreach (var kvp in this._agentOptions.ChatOptions.AdditionalProperties)
            {
                _ = requestChatOptions.AdditionalProperties.TryAdd(kvp.Key, kvp.Value);
            }
        }
        else
        {
            requestChatOptions.AdditionalProperties ??= this._agentOptions.ChatOptions.AdditionalProperties?.Clone();
        }

        // Chain the raw representation factory from the request options with the agent's factory if available.
        if (this._agentOptions.ChatOptions.RawRepresentationFactory is { } agentFactory)
        {
            requestChatOptions.RawRepresentationFactory = requestChatOptions.RawRepresentationFactory is { } requestFactory
                ? chatClient => requestFactory(chatClient) ?? agentFactory(chatClient)
                : agentFactory;
        }

        // We concatenate the request stop sequences with the agent's stop sequences when available.
        if (this._agentOptions.ChatOptions.StopSequences is { Count: not 0 })
        {
            if (requestChatOptions.StopSequences is null || requestChatOptions.StopSequences.Count == 0)
            {
                // If the request stop sequences are not set or empty, we use the agent's stop sequences directly.
                requestChatOptions.StopSequences = [.. this._agentOptions.ChatOptions.StopSequences];
            }
            else if (requestChatOptions.StopSequences is List<string> requestStopSequences)
            {
                // If the request stop sequences are set, we concatenate them with the agent's stop sequences.
                requestStopSequences.AddRange(this._agentOptions.ChatOptions.StopSequences);
            }
            else
            {
                // If both agent's and request's stop sequences are set, we concatenate them.
                foreach (string stopSequence in this._agentOptions.ChatOptions.StopSequences)
                {
                    requestChatOptions.StopSequences.Add(stopSequence);
                }
            }
        }

        // We concatenate the request tools with the agent's tools when available.
        if (this._agentOptions.ChatOptions.Tools is { Count: not 0 })
        {
            if (requestChatOptions.Tools is not { Count: > 0 })
            {
                // If the request tools are not set or empty, we use the agent's tools.
                requestChatOptions.Tools = [.. this._agentOptions.ChatOptions.Tools];
            }
            else
            {
                if (requestChatOptions.Tools is List<AITool> requestTools)
                {
                    // If the request tools are set, we concatenate them with the agent's tools.
                    requestTools.AddRange(this._agentOptions.ChatOptions.Tools);
                }
                else
                {
                    // If the both agent's and request's tools are set, we concatenate all tools.
                    foreach (var tool in this._agentOptions.ChatOptions.Tools)
                    {
                        requestChatOptions.Tools.Add(tool);
                    }
                }
            }
        }

        return ApplyAgentRunOptionsOverrides(requestChatOptions, runOptions);

        static (ChatOptions?, ChatClientAgentContinuationToken?) ApplyAgentRunOptionsOverrides(ChatOptions? chatOptions, AgentRunOptions? agentRunOptions)
        {
            if (agentRunOptions?.AllowBackgroundResponses is not null)
            {
                chatOptions ??= new ChatOptions();
                chatOptions.AllowBackgroundResponses = agentRunOptions.AllowBackgroundResponses;
            }

            if (agentRunOptions?.ResponseFormat is not null)
            {
                chatOptions ??= new ChatOptions();
                chatOptions.ResponseFormat = agentRunOptions.ResponseFormat;
            }

            ChatClientAgentContinuationToken? agentContinuationToken = null;

            if ((agentRunOptions?.ContinuationToken ?? chatOptions?.ContinuationToken) is { } continuationToken)
            {
                agentContinuationToken = ChatClientAgentContinuationToken.FromToken(continuationToken);
                chatOptions ??= new ChatOptions();
                chatOptions.ContinuationToken = agentContinuationToken!.InnerToken;
            }

            // Add/Replace any additional properties from the AgentRunOptions, since they should always take precedence.
            if (agentRunOptions?.AdditionalProperties is { Count: > 0 })
            {
                chatOptions ??= new ChatOptions();
                chatOptions.AdditionalProperties ??= [];
                foreach (var kvp in agentRunOptions.AdditionalProperties)
                {
                    chatOptions.AdditionalProperties[kvp.Key] = kvp.Value;
                }
            }

            return (chatOptions, agentContinuationToken);
        }
    }

    /// <summary>
    /// Prepares the session, chat options, and messages for agent execution.
    /// </summary>
    /// <param name="session">The conversation session to use or create.</param>
    /// <param name="inputMessages">The input messages to use.</param>
    /// <param name="runOptions">Optional parameters for agent invocation.</param>
    /// <param name="cancellationToken">The <see cref="CancellationToken"/> to monitor for cancellation requests. The default is <see cref="CancellationToken.None"/>.</param>
    /// <returns>A tuple containing the session, chat options, messages and continuation token.</returns>
    private async Task
        <(
            ChatClientAgentSession AgentSession,
            ChatOptions? ChatOptions,
            List<ChatMessage> InputMessagesForChatClient,
            ChatClientAgentContinuationToken? ContinuationToken
        )> PrepareSessionAndMessagesAsync(
        AgentSession? session,
        IEnumerable<ChatMessage> inputMessages,
        AgentRunOptions? runOptions,
        CancellationToken cancellationToken)
    {
        (ChatOptions? chatOptions, ChatClientAgentContinuationToken? continuationToken) = this.CreateConfiguredChatOptions(runOptions);

        // Supplying a session for background responses is required to prevent inconsistent experience
        // for callers if they forget to provide the session for initial or follow-up runs.
        if (chatOptions?.AllowBackgroundResponses is true && session is null)
        {
            throw new InvalidOperationException("A session must be provided when continuing a background response with a continuation token.");
        }

        if ((continuationToken is not null || chatOptions?.AllowBackgroundResponses is true) && this.RequiresPerServiceCallChatHistoryPersistence && this._logger.IsEnabled(LogLevel.Warning))
        {
            var warningAgentName = this.GetLoggingAgentName();
            this._logger.LogAgentChatClientBackgroundResponseFallback(this.Id, warningAgentName);
        }

        session ??= await this.CreateSessionAsync(cancellationToken).ConfigureAwait(false);
        if (session is not ChatClientAgentSession typedSession)
        {
            throw new InvalidOperationException($"The provided session type '{session.GetType().Name}' is not compatible with this agent. Only sessions of type '{nameof(ChatClientAgentSession)}' can be used by this agent.");
        }

        // Supplying messages when continuing a background response is not allowed.
        if (chatOptions?.ContinuationToken is not null && inputMessages.Any())
        {
            throw new InvalidOperationException("Input messages are not allowed when continuing a background response using a continuation token.");
        }

        // If a user provided two different session ids, via the session object and options, we should throw
        // since we don't know which one to use.
        if (!string.IsNullOrWhiteSpace(typedSession.ConversationId) && !string.IsNullOrWhiteSpace(chatOptions?.ConversationId) && typedSession.ConversationId != chatOptions!.ConversationId)
        {
            throw new InvalidOperationException(
                $"""
                The {nameof(chatOptions.ConversationId)} provided via {nameof(this.ChatOptions)} is different to the id of the provided {nameof(AgentSession)}.
                Only one id can be used for a run.
                """);
        }

        // Only create or update ChatOptions if we have an id on the session and we don't have the same one already in ChatOptions.
        if (!string.IsNullOrWhiteSpace(typedSession.ConversationId) && typedSession.ConversationId != chatOptions?.ConversationId)
        {
            chatOptions ??= new();
            chatOptions.ConversationId = typedSession.ConversationId;
        }

        IEnumerable<ChatMessage> inputMessagesForChatClient = inputMessages;

        // Populate the session messages only if we are not continuing an existing response as it's not allowed.
        // When RequirePerServiceCallChatHistoryPersistence is active, the PerServiceCallChatHistoryPersistingChatClient
        // owns the chat history lifecycle — it loads history before each service call. The agent
        // must not load history itself, as that would result in duplicate messages.
        if (chatOptions?.ContinuationToken is null && !this.RequiresPerServiceCallChatHistoryPersistence)
        {
            // Add any existing messages from the session to the messages to be sent to the chat client.
            // The ChatHistoryProvider returns the merged result (history + input messages).
            inputMessagesForChatClient = await this.LoadChatHistoryAsync(typedSession, inputMessagesForChatClient, chatOptions, cancellationToken).ConfigureAwait(false);
        }

        // AIContextProviders should always be invoked (unless continuing an existing response)
        // to contribute additional messages, tools, and instructions — even when the decorator
        // handles history loading.
        if (chatOptions?.ContinuationToken is null && this.AIContextProviders is { Count: > 0 } aiContextProviders)
        {
            var aiContext = new AIContext
            {
                Instructions = chatOptions?.Instructions,
                Messages = inputMessagesForChatClient,
                Tools = chatOptions?.Tools
            };

            foreach (var aiContextProvider in aiContextProviders)
            {
                var invokingContext = new AIContextProvider.InvokingContext(this, typedSession, aiContext);
                aiContext = await aiContextProvider.InvokingAsync(invokingContext, cancellationToken).ConfigureAwait(false);
            }

            // Materialize the accumulated messages and tools once at the end of the provider pipeline.
            inputMessagesForChatClient = aiContext.Messages ?? [];

            var tools = aiContext.Tools as IList<AITool> ?? aiContext.Tools?.ToList();
            if (chatOptions?.Tools is { Count: > 0 } || tools is { Count: > 0 })
            {
                chatOptions ??= new();
                chatOptions.Tools = tools;
            }

            if (chatOptions?.Instructions is not null || aiContext.Instructions is not null)
            {
                chatOptions ??= new();
                chatOptions.Instructions = aiContext.Instructions;
            }
        }

        // Materialize the accumulated messages once at the end of the provider pipeline, reusing the existing list if possible.
        List<ChatMessage> messagesList = inputMessagesForChatClient as List<ChatMessage> ?? inputMessagesForChatClient.ToList();

        return (typedSession, chatOptions, messagesList, continuationToken);
    }

    internal void UpdateSessionConversationId(ChatClientAgentSession session, string? responseConversationId, CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(responseConversationId) && !string.IsNullOrWhiteSpace(session.ConversationId))
        {
            // We were passed an AgentSession that has an id for service managed chat history, but we got no conversation id back from the chat client,
            // meaning the service doesn't support service managed chat history, so the session cannot be used with this service.
            throw new InvalidOperationException("Service did not return a valid conversation id when using an AgentSession with service managed chat history.");
        }

        if (!string.IsNullOrWhiteSpace(responseConversationId))
        {
            if (this._agentOptions?.ChatHistoryProvider is not null)
            {
                // The agent has a ChatHistoryProvider configured, but the service returned a conversation id,
                // meaning the service manages chat history server-side. Both cannot be used simultaneously.
                if (this._agentOptions?.WarnOnChatHistoryProviderConflict is true
                    && this._logger.IsEnabled(LogLevel.Warning))
                {
                    var loggingAgentName = this.GetLoggingAgentName();
                    this._logger.LogAgentChatClientHistoryProviderConflict(
                        nameof(ChatClientAgentSession.ConversationId),
                        nameof(this.ChatHistoryProvider),
                        this.Id,
                        loggingAgentName);
                }

                if (this._agentOptions?.ThrowOnChatHistoryProviderConflict is true)
                {
                    throw new InvalidOperationException(
                        $"Only {nameof(ChatClientAgentSession.ConversationId)} or {nameof(this.ChatHistoryProvider)} may be used, but not both. The service returned a conversation id indicating server-side chat history management, but the agent has a {nameof(this.ChatHistoryProvider)} configured.");
                }

                if (this._agentOptions?.ClearOnChatHistoryProviderConflict is true)
                {
                    this.ChatHistoryProvider = null;
                }
            }

            session.ConversationId = responseConversationId;
        }
    }

    /// <summary>
    /// Updates the session conversation ID at the end of an agent run.
    /// </summary>
    /// <remarks>
    /// When a <see cref="PerServiceCallChatHistoryPersistingChatClient"/> handles per-service-call
    /// conversation ID updates, this end-of-run update is skipped. When the decorator is
    /// absent, the update is performed here. When <paramref name="forceUpdate"/> is <see langword="true"/>
    /// (continuation token scenarios), the update is always performed.
    /// </remarks>
    private void UpdateSessionConversationIdAtEndOfRun(ChatClientAgentSession session, string? responseConversationId, CancellationToken cancellationToken, bool forceUpdate = false)
    {
        if (!forceUpdate && this.RequiresPerServiceCallChatHistoryPersistence)
        {
            return;
        }

        this.UpdateSessionConversationId(session, responseConversationId, cancellationToken);
    }

    /// <summary>
    /// Notifies providers of successfully completed messages at the end of an agent run.
    /// </summary>
    /// <remarks>
    /// When a <see cref="PerServiceCallChatHistoryPersistingChatClient"/> handles per-service-call
    /// notification, this end-of-run notification is skipped. When no decorator is present,
    /// all messages are persisted.
    /// When <paramref name="forceNotify"/> is <see langword="true"/> (continuation token or
    /// background response scenarios), notification is always performed with all messages because
    /// per-service-call persistence is unreliable in these scenarios.
    /// </remarks>
    private Task NotifyProvidersOfNewMessagesAtEndOfRunAsync(
        ChatClientAgentSession session,
        IEnumerable<ChatMessage> requestMessages,
        IEnumerable<ChatMessage> responseMessages,
        ChatOptions? chatOptions,
        CancellationToken cancellationToken,
        bool forceNotify = false)
    {
        if (!forceNotify && this.RequiresPerServiceCallChatHistoryPersistence)
        {
            return Task.CompletedTask;
        }

        return this.NotifyProvidersOfNewMessagesAsync(session, requestMessages, responseMessages, chatOptions, cancellationToken);
    }

    /// <summary>
    /// Notifies providers of a failure at the end of an agent run.
    /// </summary>
    /// <remarks>
    /// When a <see cref="PerServiceCallChatHistoryPersistingChatClient"/> handles per-service-call
    /// notification (including failure), this end-of-run notification is skipped to avoid
    /// duplicate notification. In all other cases, failure is reported at the end of the run.
    /// </remarks>
    private Task NotifyProvidersOfFailureAtEndOfRunAsync(
        ChatClientAgentSession session,
        Exception ex,
        IEnumerable<ChatMessage> requestMessages,
        ChatOptions? chatOptions,
        CancellationToken cancellationToken)
    {
        if (this.RequiresPerServiceCallChatHistoryPersistence)
        {
            return Task.CompletedTask;
        }

        return this.NotifyProvidersOfFailureAsync(session, ex, requestMessages, chatOptions, cancellationToken);
    }

    /// <summary>
    /// Determines whether providers should be notified of the partial messages of a cancelled streaming run at the end of the run,
    /// instead of being notified of a failure.
    /// </summary>
    /// <remarks>
    /// This method is evaluated in an exception filter, so it must not have side effects.
    /// It returns <see langword="false"/> when per-service-call persistence is active (the
    /// <see cref="PerServiceCallChatHistoryPersistingChatClient"/> handles the notification), when chat history is
    /// managed by the service, or when the run involves background responses or continuation tokens, either supplied by
    /// the caller or received in the response updates. In the latter case, the caller can resume the run with the received
    /// token, and the resumed run persists the request and the updates received so far, so persisting them here would
    /// duplicate them in the chat history.
    /// </remarks>
    private bool ShouldNotifyProvidersOfPartialMessagesAtEndOfRun(
        Exception ex,
        ChatClientAgentSession session,
        ChatOptions? chatOptions,
        AgentRunOptions? runOptions,
        ChatClientAgentContinuationToken? continuationToken,
        List<ChatResponseUpdate> responseUpdates,
        CancellationToken cancellationToken) =>
        !this.RequiresPerServiceCallChatHistoryPersistence
        && continuationToken is null
        && chatOptions?.AllowBackgroundResponses is not true
        && string.IsNullOrWhiteSpace(chatOptions?.ConversationId)
        && string.IsNullOrWhiteSpace(session.ConversationId)
        && !responseUpdates.Any(update => !string.IsNullOrWhiteSpace(update.ConversationId) || update.ContinuationToken is not null)
        && this.ShouldNotifyProvidersOfPartialMessagesOnCancellation(ex, runOptions, cancellationToken);

    /// <summary>
    /// Determines whether providers should be notified of the partial messages received before a cancellation.
    /// </summary>
    /// <remarks>
    /// Returns <see langword="true"/> only when <paramref name="ex"/> is an <see cref="OperationCanceledException"/> caused by
    /// the caller's <paramref name="cancellationToken"/>, and partial persistence on cancellation is enabled either per run via
    /// <see cref="ChatClientAgentRunOptions.PersistPartialMessagesOnCancellation"/> or at agent level via
    /// <see cref="ChatClientAgentOptions.PersistPartialMessagesOnCancellation"/>.
    /// This method is evaluated in exception filters, so it must not have side effects.
    /// It is also called by <see cref="PerServiceCallChatHistoryPersistingChatClient"/>.
    /// </remarks>
    internal bool ShouldNotifyProvidersOfPartialMessagesOnCancellation(Exception ex, AgentRunOptions? runOptions, CancellationToken cancellationToken) =>
        ex is OperationCanceledException
        && cancellationToken.IsCancellationRequested
        && ((runOptions as ChatClientAgentRunOptions)?.PersistPartialMessagesOnCancellation
            ?? this._agentOptions?.PersistPartialMessagesOnCancellation
            ?? false);

    /// <summary>
    /// Notifies the <see cref="ChatHistoryProvider"/> and all <see cref="AIContextProviders"/> of the request messages and the
    /// sanitized partial response of a cancelled streaming run, through the same channel used for successfully completed messages.
    /// </summary>
    /// <remarks>
    /// The notification is best effort: it uses <see cref="CancellationToken.None"/> because the caller's token is already
    /// cancelled, and any failure is logged and swallowed so that the original <see cref="OperationCanceledException"/>
    /// is not masked. This method is also called by <see cref="PerServiceCallChatHistoryPersistingChatClient"/>.
    /// When the notification succeeds, the tool approval state kept in the session for calls whose results are now in the
    /// chat history is consumed, as it would be at the end of a completed run, while the state of unfinished calls is kept.
    /// </remarks>
    /// <param name="session">The session of the cancelled run.</param>
    /// <param name="requestMessages">The request messages to persist.</param>
    /// <param name="responseUpdates">The response updates received before the cancellation.</param>
    /// <param name="chatOptions">The chat options of the cancelled run.</param>
    /// <param name="historyMessages">
    /// The messages known to be stored in the chat history, including <paramref name="requestMessages"/>, used to find
    /// the tool calls that are settled. When <see langword="null"/>, only <paramref name="requestMessages"/> are used.
    /// </param>
    internal async Task NotifyProvidersOfPartialMessagesOnCancellationAsync(
        ChatClientAgentSession session,
        IEnumerable<ChatMessage> requestMessages,
        IEnumerable<ChatResponseUpdate> responseUpdates,
        ChatOptions? chatOptions,
        IEnumerable<ChatMessage>? historyMessages = null)
    {
        try
        {
            var requestMessagesList = requestMessages as IReadOnlyCollection<ChatMessage> ?? requestMessages.ToList();
            var partialResponseMessages = CreatePartialResponseMessages(responseUpdates);

            await this.NotifyProvidersOfNewMessagesAsync(session, requestMessagesList, partialResponseMessages, chatOptions, CancellationToken.None).ConfigureAwait(false);

            RemoveSettledToolApprovalState(session, (historyMessages ?? requestMessagesList).Concat(partialResponseMessages));
        }
        catch (Exception notifyException)
        {
            this._logger.LogAgentChatClientPartialMessagesNotificationFailed(this.Id, this.GetLoggingAgentName(), notifyException);
        }
    }

    /// <summary>
    /// Removes the tool approval state kept in the session for the tool calls whose results are contained in the
    /// specified messages, which must all be stored in the chat history.
    /// </summary>
    /// <remarks>
    /// <see cref="ApprovalResponseBindingChatClient"/> and <see cref="ApprovalNotRequiredFunctionBypassingChatClient"/>
    /// keep their state when a streaming run does not complete, so that it can be retried. Once the results of those calls
    /// are persisted, the state must be consumed, otherwise the next run would settle or execute the same calls again.
    /// </remarks>
    private static void RemoveSettledToolApprovalState(ChatClientAgentSession session, IEnumerable<ChatMessage> persistedMessages)
    {
        HashSet<string> settledCallIds = new(
            persistedMessages.SelectMany(message => message.Contents).OfType<ToolResultContent>().Select(result => result.CallId),
            StringComparer.Ordinal);

        if (settledCallIds.Count == 0)
        {
            return;
        }

        ApprovalResponseBindingChatClient.RemoveSettledPendingApprovalRequests(session, settledCallIds);
        ApprovalNotRequiredFunctionBypassingChatClient.RemoveSettledAutoApprovals(session, settledCallIds);
    }

    /// <summary>
    /// Builds the response messages to persist for a cancelled streaming run from the updates received so far.
    /// </summary>
    /// <remarks>
    /// Only the tool calls without a matching tool result in the partial response are removed, so that the stored
    /// history remains valid for the next service call; all other content is kept as received.
    /// Tool calls are only matched within the partial response, because the request messages are expected
    /// to contain settled history only, so the response never contains results for tool calls from the request.
    /// Messages left without content after removing their unsettled tool calls are dropped, and every remaining
    /// message is marked with <see cref="PartialResponseMessageMarkerKey"/>.
    /// </remarks>
    internal static List<ChatMessage> CreatePartialResponseMessages(IEnumerable<ChatResponseUpdate> responseUpdates)
    {
        IList<ChatMessage> responseMessages = responseUpdates.ToChatResponse().Messages;

        HashSet<string> toolResultIds = new(
            responseMessages.SelectMany(m => m.Contents).OfType<ToolResultContent>().Select(toolResult => toolResult.CallId),
            StringComparer.Ordinal);

        List<ChatMessage> partialMessages = [];
        foreach (var message in responseMessages)
        {
            List<AIContent> contents = message.Contents
                .Where(content => content is not ToolCallContent toolCall || toolResultIds.Contains(toolCall.CallId))
                .ToList();

            if (contents.Count == 0 && message.Contents.Count > 0)
            {
                // The message only contained unsettled tool calls, so it is dropped. Messages that were already empty
                // are kept, because they may still carry other valuable data.
                continue;
            }

            message.Contents = contents;
            message.AdditionalProperties ??= new();
            message.AdditionalProperties[PartialResponseMessageMarkerKey] = true;
            partialMessages.Add(message);
        }

        return partialMessages;
    }

    /// <summary>
    /// Gets a value indicating whether the agent is configured to simulate service-stored chat history.
    /// When <see langword="true"/>, end-of-run persistence and history loading are skipped because a
    /// per-service-call decorator (such as <see cref="PerServiceCallChatHistoryPersistingChatClient"/> or a
    /// user-supplied equivalent) is expected to handle the history lifecycle.
    /// </summary>
    private bool RequiresPerServiceCallChatHistoryPersistence
    {
        get
        {
            return this._agentOptions?.RequirePerServiceCallChatHistoryPersistence is true;
        }
    }

    /// <summary>
    /// Ensures that <see cref="AIAgent.CurrentRunContext"/> contains the resolved session.
    /// </summary>
    /// <remarks>
    /// The base class sets <see cref="AIAgent.CurrentRunContext"/> with the raw session parameter
    /// (which may be null) and restores it after each yield in streaming scenarios. After
    /// <see cref="PrepareSessionAndMessagesAsync"/> resolves or creates a session, we update the
    /// context so the <see cref="PerServiceCallChatHistoryPersistingChatClient"/> decorator always has a valid session.
    /// The original agent from the context is preserved to maintain the top-of-stack agent in
    /// decorated agent scenarios.
    /// </remarks>
    private static void EnsureRunContextHasSession(ChatClientAgentSession safeSession)
    {
        var context = CurrentRunContext;
        if (context is not null && context.Session != safeSession)
        {
            CurrentRunContext = new(context.Agent, safeSession, context.RequestMessages, context.RunOptions);
        }
    }

    /// <summary>
    /// Checks for potential misconfiguration when using a custom chat client stack and logs warnings.
    /// </summary>
    private void WarnOnMissingPerServiceCallChatHistoryPersistingChatClient()
    {
        if (this._agentOptions?.UseProvidedChatClientAsIs is not true)
        {
            return;
        }

        if (this._agentOptions?.RequirePerServiceCallChatHistoryPersistence is not true)
        {
            return;
        }

        var persistingClient = this.ChatClient.GetService<PerServiceCallChatHistoryPersistingChatClient>();
        if (persistingClient is null && this._logger.IsEnabled(LogLevel.Warning))
        {
            var loggingAgentName = this.GetLoggingAgentName();
            this._logger.LogAgentChatClientMissingPersistingClient(
                this.Id,
                loggingAgentName); // CodeQL [CWE-359] False positive: Agent name is not personal information, but rather just the name of a code component (agent in this case).
        }
    }

    private ChatHistoryProvider? ResolveChatHistoryProvider(ChatClientAgentSession session, ChatOptions? chatOptions)
    {
        // A service that manages chat history server-side disengages the chat history provider so that history
        // is not stored in two places. The service is considered to store history when a conversation id is
        // present either on the options (explicitly supplied by the caller) or on the session (returned by the
        // service on a previous or the current run).
        //
        // The per-service-call persistence check must remain: PerServiceCallChatHistoryPersistingChatClient
        // calls back into LoadChatHistoryAsync/NotifyProviders (which reach here) precisely when per-service-call
        // persistence is active, and in its simulated path it stamps a sentinel onto session.ConversationId.
        // Without this check that sentinel would be mistaken for service-stored history and wrongly disengage
        // the provider the decorator depends on.
        bool serviceStoresHistory =
            !this.RequiresPerServiceCallChatHistoryPersistence
            && (!string.IsNullOrWhiteSpace(chatOptions?.ConversationId)
                || !string.IsNullOrWhiteSpace(session.ConversationId));

        ChatHistoryProvider? provider = serviceStoresHistory ? null : this.ChatHistoryProvider;

        // If someone provided an override ChatHistoryProvider via AdditionalProperties, we should use that instead.
        if (chatOptions?.AdditionalProperties?.TryGetValue(out ChatHistoryProvider? overrideProvider) is true)
        {
            if (this._agentOptions?.ThrowOnChatHistoryProviderConflict is true && serviceStoresHistory)
            {
                throw new InvalidOperationException(
                    $"Only {nameof(ChatClientAgentSession.ConversationId)} or {nameof(this.ChatHistoryProvider)} may be used, but not both. A {nameof(ChatClientAgentSession.ConversationId)} indicating server-side chat history management is present (on the {nameof(ChatClientAgentSession)} or the {nameof(this.ChatOptions)}), but an override {nameof(this.ChatHistoryProvider)} was provided via {nameof(AgentRunOptions.AdditionalProperties)}.");
            }

            // Validate that the override provider's StateKeys do not clash with any AIContextProvider's StateKeys.
            if (overrideProvider is not null)
            {
                foreach (var key in overrideProvider.StateKeys)
                {
                    if (this._aiContextProviderStateKeys.Contains(key))
                    {
                        throw new InvalidOperationException(
                            $"The ChatHistoryProvider '{overrideProvider.GetType().Name}' uses state key '{key}' which is already used by one of the configured AIContextProviders. Each provider must use unique state keys to avoid overwriting each other's state.");
                    }
                }
            }

            provider = overrideProvider;
        }

        return provider;
    }

    /// <summary>
    /// Loads chat history from the resolved <see cref="ChatHistoryProvider"/> and prepends it to the given messages.
    /// </summary>
    /// <remarks>
    /// This method is used by both the agent (during <see cref="PrepareSessionAndMessagesAsync"/>) and by
    /// <see cref="PerServiceCallChatHistoryPersistingChatClient"/> to load history before each service call.
    /// </remarks>
    internal async Task<IEnumerable<ChatMessage>> LoadChatHistoryAsync(
        ChatClientAgentSession session,
        IEnumerable<ChatMessage> messages,
        ChatOptions? chatOptions,
        CancellationToken cancellationToken)
    {
        var chatHistoryProvider = this.ResolveChatHistoryProvider(session, chatOptions);
        if (chatHistoryProvider is null)
        {
            return messages;
        }

        var invokingContext = new ChatHistoryProvider.InvokingContext(this, session, messages);
        return await chatHistoryProvider.InvokingAsync(invokingContext, cancellationToken).ConfigureAwait(false);
    }

    private static ChatClientAgentContinuationToken? WrapContinuationToken(ResponseContinuationToken? continuationToken, IEnumerable<ChatMessage>? inputMessages = null, List<ChatResponseUpdate>? responseUpdates = null)
    {
        if (continuationToken is null)
        {
            return null;
        }

        return new(continuationToken)
        {
            // Save input messages to the continuation token so they can be added to the session and
            // provided to the context provider in the last successful streaming resumption run.
            // That's necessary for scenarios where initial streaming run is interrupted and streaming is resumed later.
            InputMessages = inputMessages?.Any() is true ? inputMessages : null,

            // Save all updates received so far to the continuation token so they can be provided to the
            // message store and context provider in the last successful streaming resumption run.
            // That's necessary for scenarios where a streaming run is interrupted after some updates were received.
            ResponseUpdates = responseUpdates?.Count > 0 ? responseUpdates : null
        };
    }

    private static IEnumerable<ChatMessage> GetInputMessages(IReadOnlyCollection<ChatMessage> inputMessages, ChatClientAgentContinuationToken? token)
    {
        // First, use input messages if provided.
        if (inputMessages.Count > 0)
        {
            return inputMessages;
        }

        // Fallback to messages saved in the continuation token if available.
        return token?.InputMessages ?? [];
    }

    private static List<ChatResponseUpdate> GetResponseUpdates(ChatClientAgentContinuationToken? token)
    {
        // Restore any previously received updates from the continuation token.
        return token?.ResponseUpdates?.ToList() ?? [];
    }

    private string GetLoggingAgentName() => this.Name ?? "UnnamedAgent";

    /// <summary>
    /// Validates that all configured providers have unique <see cref="AIContextProvider.StateKeys"/> values
    /// and returns a <see cref="HashSet{T}"/> of the AIContextProvider state keys.
    /// </summary>
    private static HashSet<string> ValidateAndCollectStateKeys(IEnumerable<AIContextProvider>? aiContextProviders, ChatHistoryProvider? chatHistoryProvider)
    {
        HashSet<string> stateKeys = new(StringComparer.Ordinal);

        if (aiContextProviders is not null)
        {
            foreach (var provider in aiContextProviders)
            {
                foreach (var key in provider.StateKeys)
                {
                    if (!stateKeys.Add(key))
                    {
                        throw new InvalidOperationException(
                            $"Multiple providers use the same state key '{key}'. Each provider must use a unique state key to avoid overwriting each other's state.");
                    }
                }
            }
        }

        if (chatHistoryProvider is null
            && stateKeys.Contains(nameof(InMemoryChatHistoryProvider)))
        {
            throw new InvalidOperationException(
                $"The default {nameof(InMemoryChatHistoryProvider)} uses the state key '{nameof(InMemoryChatHistoryProvider)}', which is already used by one of the configured AIContextProviders. Each provider must use a unique state key to avoid overwriting each other's state. To resolve this, either configure a different state key for the AIContextProvider that is using '{nameof(InMemoryChatHistoryProvider)}' as its state key, or provide a custom ChatHistoryProvider with a unique state key.");
        }

        if (chatHistoryProvider is not null)
        {
            foreach (var key in chatHistoryProvider.StateKeys)
            {
                if (stateKeys.Contains(key))
                {
                    throw new InvalidOperationException(
                        $"The ChatHistoryProvider '{chatHistoryProvider.GetType().Name}' uses state key '{key}' which is already used by one of the configured AIContextProviders. Each provider must use unique state keys to avoid overwriting each other's state. To resolve this, either configure different state keys for the AIContextProvider that shares keys with the ChatHistoryProvider, or reconfigure the custom ChatHistoryProvider with unique state keys.");
                }
            }
        }

        return stateKeys;
    }

    #endregion
}
