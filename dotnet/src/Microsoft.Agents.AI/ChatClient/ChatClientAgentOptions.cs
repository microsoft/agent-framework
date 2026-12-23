// Copyright (c) Microsoft. All rights reserved.

using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using Microsoft.Extensions.AI;
using Microsoft.Shared.DiagnosticIds;

namespace Microsoft.Agents.AI;

/// <summary>
/// Represents metadata for a chat client agent, including its identifier, name, instructions, and description.
/// </summary>
/// <remarks>
/// This class is used to encapsulate information about a chat client agent, such as its unique
/// identifier, display name, operational instructions, and a descriptive summary. It can be used to store and transfer
/// agent-related metadata within a chat application.
/// </remarks>
public sealed class ChatClientAgentOptions
{
    /// <summary>
    /// Gets or sets the agent id.
    /// </summary>
    public string? Id { get; set; }

    /// <summary>
    /// Gets or sets the agent name.
    /// </summary>
    public string? Name { get; set; }

    /// <summary>
    /// Gets or sets the agent description.
    /// </summary>
    public string? Description { get; set; }

    /// <summary>
    /// Gets or sets the default chatOptions to use.
    /// </summary>
    public ChatOptions? ChatOptions { get; set; }

    /// <summary>
    /// Gets or sets the <see cref="ChatHistoryProvider"/> instance to use for providing chat history for this agent.
    /// </summary>
    public ChatHistoryProvider? ChatHistoryProvider { get; set; }

    /// <summary>
    /// Gets or sets the list of <see cref="AIContextProvider"/> instances to use for providing additional context for each agent run.
    /// </summary>
    public IEnumerable<AIContextProvider>? AIContextProviders { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether to use the provided <see cref="IChatClient"/> instance as is,
    /// without applying any default decorators.
    /// </summary>
    /// <remarks>
    /// By default the <see cref="ChatClientAgent"/> applies decorators to the provided <see cref="IChatClient"/>
    /// for doing for example automatic function invocation. Setting this property to <see langword="true"/>
    /// disables adding these default decorators.
    /// Disabling is recommended if you want to decorate the <see cref="IChatClient"/> with different decorators
    /// than the default ones. The provided <see cref="IChatClient"/> instance should then already be decorated
    /// with the desired decorators.
    /// </remarks>
    public bool UseProvidedChatClientAsIs { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether functions may be invoked concurrently when a model response
    /// contains multiple function calls.
    /// </summary>
    /// <remarks>
    /// This setting is independent of <see cref="ChatOptions.AllowMultipleToolCalls"/>, which controls whether
    /// a model may return multiple tool calls in a single response. The default is <see langword="false"/>.
    /// This option has no effect when <see cref="UseProvidedChatClientAsIs"/> is <see langword="true"/>.
    /// When using a custom chat client stack, configure <see cref="FunctionInvokingChatClient.AllowConcurrentInvocation"/>
    /// directly on its <see cref="FunctionInvokingChatClient"/> instance.
    /// </remarks>
    public bool AllowConcurrentInvocation { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether to set the <see cref="ChatClientAgent.ChatHistoryProvider"/> to <see langword="null"/>
    /// if the underlying AI service indicates that it manages chat history (for example, by returning a conversation id in the response), but a <see cref="ChatHistoryProvider"/> is configured for the agent.
    /// </summary>
    /// <remarks>
    /// Note that even if this setting is set to <see langword="false"/>, the <see cref="ChatHistoryProvider"/> will still not be used if the underlying AI service indicates that it manages chat history.
    /// </remarks>
    /// <value>
    /// Default is <see langword="true"/>.
    /// </value>
    public bool ClearOnChatHistoryProviderConflict { get; set; } = true;

    /// <summary>
    /// Gets or sets a value indicating whether to log a warning if the underlying AI service indicates that it manages chat history
    /// (for example, by returning a conversation id in the response), but a <see cref="ChatHistoryProvider"/> is configured for the agent.
    /// </summary>
    /// <value>
    /// Default is <see langword="true"/>.
    /// </value>
    public bool WarnOnChatHistoryProviderConflict { get; set; } = true;

    /// <summary>
    /// Gets or sets a value indicating whether an exception is thrown if the underlying AI service indicates that it manages chat history
    /// (for example, by returning a conversation id in the response), but a <see cref="ChatHistoryProvider"/> is configured for the agent.
    /// </summary>
    /// <value>
    /// Default is <see langword="true"/>.
    /// </value>
    public bool ThrowOnChatHistoryProviderConflict { get; set; } = true;

    /// <summary>
    /// Gets or sets a value indicating whether the <see cref="ChatClientAgent"/> should persist
    /// chat history after each individual service call within the <see cref="FunctionInvokingChatClient"/>
    /// loop, rather than at the end of the full agent run.
    /// </summary>
    /// <remarks>
    /// <para>
    /// When set to <see langword="true"/>, a <see cref="PerServiceCallChatHistoryPersistingChatClient"/>
    /// decorator becomes active in the chat client pipeline. It handles two complementary scenarios:
    /// </para>
    /// <list type="bullet">
    /// <item>
    /// <term>Framework-managed chat history</term>
    /// <description>
    /// The decorator loads history from the <see cref="ChatHistoryProvider"/> before each service call
    /// and persists new request and response messages after each call. It returns a sentinel
    /// <see cref="ChatOptions.ConversationId"/> on the response, causing the
    /// <see cref="FunctionInvokingChatClient"/> to treat the conversation as service-managed — clearing
    /// accumulated history between iterations and not injecting duplicate <see cref="FunctionCallContent"/>
    /// during approval-response processing.
    /// </description>
    /// </item>
    /// <item>
    /// <term>AI Service-stored chat history</term>
    /// <description>
    /// When the service manages its own chat history (returning a real <see cref="ChatOptions.ConversationId"/>),
    /// the decorator updates <see cref="ChatClientAgentSession.ConversationId"/> after each service call so
    /// that intermediate ConversationId changes are captured immediately. For some services (e.g., the
    /// Conversations API with the Responses API), there is only one thread with one ID, so every service
    /// call updates it anyway and updating the <see cref="ChatClientAgentSession.ConversationId"/> has little effect
    /// since it's the same ID. For other services (e.g., Responses API with Response IDs), a new ID is generated
    /// with each service call, so updating the <see cref="ChatClientAgentSession.ConversationId"/> ensures that the
    /// latest ID is always captured, even mid-run.
    /// Enabling this option ensures consistent per-service-call behavior across all service types.
    /// </description>
    /// </item>
    /// </list>
    /// <para>
    /// When set to <see langword="false"/> (the default), the <see cref="ChatClientAgent"/> handles
    /// chat history persistence at the end of the full agent run via the <see cref="ChatHistoryProvider"/> if using
    /// framework-managed chat history. For AI service-stored chat history, the <see cref="ChatClientAgentSession.ConversationId"/>
    /// updates happen only at the end of the run.
    /// </para>
    /// <para>
    /// When setting the <see cref="UseProvidedChatClientAsIs"/> setting to <see langword="true"/> and
    /// <see cref="RequirePerServiceCallChatHistoryPersistence"/> to <see langword="true"/>, ensure that your custom chat client stack includes a
    /// <see cref="PerServiceCallChatHistoryPersistingChatClient"/> to enable per-service-call persistence.
    /// If no <see cref="PerServiceCallChatHistoryPersistingChatClient"/> is provided, and you are not storing chat history via other means,
    /// no chat history may be stored.
    /// When using a custom chat client stack, you can add a <see cref="PerServiceCallChatHistoryPersistingChatClient"/>
    /// manually via the <see cref="ChatClientBuilderExtensions.UsePerServiceCallChatHistoryPersistence"/>
    /// extension method.
    /// </para>
    /// </remarks>
    /// <value>
    /// Default is <see langword="false"/>.
    /// </value>
    public bool RequirePerServiceCallChatHistoryPersistence { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether to include a <see cref="MessageInjectingChatClient"/>
    /// in the chat client pipeline.
    /// </summary>
    /// <remarks>
    /// <para>
    /// When set to <see langword="true"/>, a <see cref="MessageInjectingChatClient"/> is added to the pipeline
    /// between the <see cref="FunctionInvokingChatClient"/> and the inner client. This enables external code
    /// (such as tool delegates) to inject messages into the function execution loop via the
    /// <see cref="MessageInjectingChatClient"/> class, which can be resolved from the chat client using
    /// <c>GetService&lt;MessageInjectingChatClient&gt;()</c>.
    /// </para>
    /// <para>
    /// This setting can be used independently of <see cref="RequirePerServiceCallChatHistoryPersistence"/>,
    /// however it is recommended to also enable per-service-call persistence when using message injection
    /// so that injected messages are persisted to chat history between service calls.
    /// </para>
    /// <para>
    /// When setting the <see cref="UseProvidedChatClientAsIs"/> setting to <see langword="true"/> and
    /// <see cref="EnableMessageInjection"/> to <see langword="true"/>, ensure that your custom chat client stack
    /// includes a <see cref="MessageInjectingChatClient"/>. You can add one manually via the
    /// <see cref="ChatClientBuilderExtensions.UseMessageInjection"/> extension method.
    /// </para>
    /// </remarks>
    /// <value>
    /// Default is <see langword="false"/>.
    /// </value>
    public bool EnableMessageInjection { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether to disable storing automatically approved function calls in the
    /// session state for tools that do not require approval when they are returned alongside tools that do.
    /// </summary>
    /// <remarks>
    /// <para>
    /// <see cref="FunctionInvokingChatClient"/> has an all-or-nothing behavior for approvals: when any tool
    /// in a response is an <see cref="ApprovalRequiredAIFunction"/>, it converts all <see cref="FunctionCallContent"/>
    /// items to <see cref="ToolApprovalRequestContent"/>, even for tools that do not require approval.
    /// </para>
    /// <para>
    /// By default (when this property is <see langword="false"/>), an <see cref="ApprovalNotRequiredFunctionBypassingChatClient"/>
    /// decorator is injected above <see cref="FunctionInvokingChatClient"/> in the pipeline. This decorator identifies approval
    /// requests for tools that do not require approval, removes them from the response, and stores them in the session.
    /// On the next request, the stored items are automatically re-injected as approved, so the caller only needs
    /// to handle approval requests for tools that truly require human approval.
    /// </para>
    /// <para>
    /// A stored decision is re-checked against the tools available to the request that would act on it, and is
    /// only reused while the tool it refers to still does not require approval. If that tool has since become an
    /// <see cref="ApprovalRequiredAIFunction"/>, or is no longer available, the stored decision is discarded and
    /// the pending call is rejected rather than executed. The model is normally able to recover from this by
    /// issuing the call again, at which point it is surfaced to the caller for approval in the ordinary way.
    /// Callers that vary their tool set between requests should therefore expect an occasional extra round-trip,
    /// and an approval request for a call they had not been asked about before.
    /// </para>
    /// <para>
    /// Set this property to <see langword="true"/> to disable this behavior, in which case all tool calls in a
    /// response containing an approval-required tool are surfaced as approval requests.
    /// </para>
    /// <para>
    /// This option has no effect when <see cref="UseProvidedChatClientAsIs"/> is <see langword="true"/>.
    /// When using a custom chat client stack, you can add an <see cref="ApprovalNotRequiredFunctionBypassingChatClient"/>
    /// manually via the <see cref="ChatClientBuilderExtensions.UseApprovalNotRequiredFunctionBypassing"/>
    /// extension method.
    /// </para>
    /// </remarks>
    /// <value>
    /// Default is <see langword="false"/>.
    /// </value>
    public bool DisableApprovalNotRequiredFunctionBypassing { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether to disable binding inbound tool-approval responses to the
    /// model-originated approval requests that the framework surfaced.
    /// </summary>
    /// <remarks>
    /// <para>
    /// By default (when this property is <see langword="false"/>), an <see cref="ApprovalResponseBindingChatClient"/>
    /// decorator is injected as the outermost decorator above <see cref="FunctionInvokingChatClient"/>. It records each
    /// <see cref="ToolApprovalRequestContent"/> the framework surfaces and, on the next request, binds every
    /// <see cref="ToolApprovalResponseContent"/> to its recorded request: the response's tool call is rebound to the
    /// model-originated call, and only approvals tied to a genuine, framework-issued request take effect. This keeps an
    /// approved call aligned with exactly what a human was asked to approve.
    /// </para>
    /// <para>
    /// Any recorded request left unanswered on the next run is automatically rejected, including when only some
    /// requests are answered or no messages are supplied. The rejected tool is not executed. This allows the
    /// conversation to continue without leaving unanswered tool calls. Disabling binding also disables this behavior.
    /// Generated rejection responses are included in the returned messages before tool results, so end-of-run
    /// history saving can record them. Caller-supplied approval responses are not returned again.
    /// </para>
    /// <para>
    /// Binding applies to responses for every tool category, including tools that do not require human approval. A
    /// response takes effect only when its matching request was recorded in the current <see cref="AgentSession"/> by
    /// the framework. Request content supplied or replayed by the caller does not establish that binding, so hosts must
    /// persist the agent session across requests that participate in the same continuation. A recorded request can
    /// be answered only once per session branch.
    /// </para>
    /// <para>
    /// Set this property to <see langword="true"/> to disable this behavior. Keeping it enabled is recommended, as it
    /// strengthens tool-response provenance and human-in-the-loop approval controls; disable it only when equivalent
    /// binding is enforced elsewhere.
    /// </para>
    /// <para>
    /// This option has no effect when <see cref="UseProvidedChatClientAsIs"/> is <see langword="true"/>.
    /// When using a custom chat client stack, you can add an <see cref="ApprovalResponseBindingChatClient"/>
    /// manually via the <see cref="ChatClientBuilderExtensions.UseApprovalResponseBinding"/> extension method.
    /// </para>
    /// </remarks>
    /// <value>
    /// Default is <see langword="false"/>.
    /// </value>
    public bool DisableApprovalResponseBinding { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether to enable bypassing that stores invocable (backend) function
    /// calls in the session state and executes them on the next request when they are returned alongside
    /// declaration-only (frontend) function calls in the same response.
    /// </summary>
    /// <remarks>
    /// <para>
    /// <see cref="FunctionInvokingChatClient"/> terminates the function-calling loop as soon as it encounters
    /// a non-invocable (declaration-only) <see cref="FunctionCallContent"/>, returning every
    /// <see cref="FunctionCallContent"/> in that iteration — including invocable backend calls — to the caller
    /// unexecuted. When the caller only resolves the declaration-only call (for example an AG-UI frontend
    /// tool), the backend call's <c>call_id</c> is left orphaned, which causes the AI provider to reject the
    /// next request.
    /// </para>
    /// <para>
    /// When this property is set to <see langword="true"/>, an <see cref="InvocableFunctionBypassingChatClient"/>
    /// decorator is injected above <see cref="FunctionInvokingChatClient"/> in the pipeline. For responses that
    /// contain both invocable and declaration-only function calls, the decorator removes the invocable calls,
    /// stores them in the session, and returns only the declaration-only calls to the caller. On the next
    /// request the stored calls are re-injected as pre-approved responses so
    /// <see cref="FunctionInvokingChatClient"/> reconstructs and executes them.
    /// </para>
    /// <para>
    /// This option has no effect when <see cref="UseProvidedChatClientAsIs"/> is <see langword="true"/>.
    /// When using a custom chat client stack, you can add an <see cref="InvocableFunctionBypassingChatClient"/>
    /// manually via the <see cref="ChatClientBuilderExtensions.UseInvocableFunctionBypassing"/>
    /// extension method.
    /// </para>
    /// </remarks>
    /// <value>
    /// Default is <see langword="false"/>.
    /// </value>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public bool EnableInvocableFunctionBypassing { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether the <see cref="ChatClientAgent"/> should persist the request
    /// messages and the partial response received so far when a streaming run is cancelled via its
    /// <see cref="System.Threading.CancellationToken"/>.
    /// </summary>
    /// <remarks>
    /// <para>
    /// By default, a cancelled run is treated as a failed run: providers are notified with
    /// <see cref="ChatHistoryProvider.InvokedContext.InvokeException"/> set, and nothing is stored.
    /// </para>
    /// <para>
    /// When set to <see langword="true"/> and a streaming run is cancelled by the caller's cancellation token, the agent
    /// builds a response from the updates received so far, removes the tool calls that have not been settled (a
    /// <see cref="FunctionCallContent"/> without a matching <see cref="FunctionResultContent"/>) while keeping all other
    /// content, marks each persisted response message with
    /// <see cref="ChatClientAgent.PartialResponseMessageMarkerKey"/> in <see cref="ChatMessage.AdditionalProperties"/>,
    /// and notifies the <see cref="ChatHistoryProvider"/> and the <see cref="ChatClientAgent.AIContextProviders"/>
    /// as for a successful invocation. The original <see cref="System.OperationCanceledException"/> is always rethrown,
    /// and failures while persisting the partial interaction are logged and swallowed.
    /// </para>
    /// <para>
    /// This setting only applies to framework-managed chat history. It has no effect on non-streaming runs,
    /// on service-managed chat history, on runs that use continuation tokens or background responses, or when
    /// the stream is disposed early by the consumer without cancelling the token.
    /// </para>
    /// <para>
    /// This value can be overridden per run via <see cref="ChatClientAgentRunOptions.PersistPartialMessagesOnCancellation"/>.
    /// </para>
    /// </remarks>
    /// <value>
    /// Default is <see langword="false"/>.
    /// </value>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public bool PersistPartialMessagesOnCancellation { get; set; }

    /// <summary>
    /// Creates a new instance of <see cref="ChatClientAgentOptions"/> with the same values as this instance.
    /// </summary>
    public ChatClientAgentOptions Clone()
        => new()
        {
            Id = this.Id,
            Name = this.Name,
            Description = this.Description,
            ChatOptions = this.ChatOptions?.Clone(),
            ChatHistoryProvider = this.ChatHistoryProvider,
            AIContextProviders = this.AIContextProviders is null ? null : new List<AIContextProvider>(this.AIContextProviders),
            UseProvidedChatClientAsIs = this.UseProvidedChatClientAsIs,
            AllowConcurrentInvocation = this.AllowConcurrentInvocation,
            ClearOnChatHistoryProviderConflict = this.ClearOnChatHistoryProviderConflict,
            WarnOnChatHistoryProviderConflict = this.WarnOnChatHistoryProviderConflict,
            ThrowOnChatHistoryProviderConflict = this.ThrowOnChatHistoryProviderConflict,
            RequirePerServiceCallChatHistoryPersistence = this.RequirePerServiceCallChatHistoryPersistence,
            EnableMessageInjection = this.EnableMessageInjection,
            DisableApprovalNotRequiredFunctionBypassing = this.DisableApprovalNotRequiredFunctionBypassing,
            DisableApprovalResponseBinding = this.DisableApprovalResponseBinding,
            EnableInvocableFunctionBypassing = this.EnableInvocableFunctionBypassing,
            PersistPartialMessagesOnCancellation = this.PersistPartialMessagesOnCancellation,
        };
}
