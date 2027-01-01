// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Converters;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Models;
using Microsoft.Agents.AI.Hosting.OpenAI.Responses.Streaming;
using Microsoft.Agents.AI.Workflows;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting.OpenAI.Responses;

/// <summary>
/// Extension methods for <see cref="AgentResponseUpdate"/>.
/// </summary>
internal static class AgentResponseUpdateExtensions
{
    private const string GenericWorkflowErrorMessage = "An error occurred while executing the workflow.";

    /// <summary>
    /// Converts a stream of <see cref="AgentResponseUpdate"/> to stream of <see cref="StreamingResponseEvent"/>.
    /// </summary>
    /// <param name="updates">The agent run response updates.</param>
    /// <param name="request">The create response request.</param>
    /// <param name="context">The agent invocation context.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>A stream of response events.</returns>
    public static async IAsyncEnumerable<StreamingResponseEvent> ToStreamingResponseAsync(
        this IAsyncEnumerable<AgentResponseUpdate> updates,
        CreateResponse request,
        AgentInvocationContext context,
        [EnumeratorCancellation] CancellationToken cancellationToken = default)
    {
        var seq = new SequenceNumber();
        var createdAt = DateTimeOffset.UtcNow;
        var latestUsage = ResponseUsage.Zero;
        yield return new StreamingResponseCreated { SequenceNumber = seq.Increment(), Response = CreateResponse(status: ResponseStatus.InProgress) };
        yield return new StreamingResponseInProgress { SequenceNumber = seq.Increment(), Response = CreateResponse(status: ResponseStatus.InProgress) };

        var outputIndex = 0;
        List<ItemResource> items = [];
        var updateEnumerator = updates.GetAsyncEnumerator(cancellationToken);
        await using var _ = updateEnumerator.ConfigureAwait(false);

        // Track active item IDs by executor ID to pair invoked/completed/failed events
        Dictionary<string, string> executorItemIds = [];

        // Track server-executed (InformationalOnly) function calls and pair them with their
        // FunctionResultContent items in document order.
        var suppressionTracker = new InformationalFunctionCallTracker();

        // FunctionInvokingChatClient yields a FunctionCallContent before invoking the tool locally
        // and flips InformationalOnly to true in place once executed, before yielding its result.
        // It can also yield a server-handled FunctionResultContent before its matching call.
        // Buffer updates while any buffered call is still non-informational or any buffered result
        // is still unmatched, then flush as soon as all buffered items resolve (resuming live
        // streaming) or when the stream ends (confirming client-executable calls / orphan results).
        List<AgentResponseUpdate>? bufferedUpdates = null;

        // Stash MCP tool calls by CallId so the result can emit a combined mcp_call item,
        // matching the OpenAI Responses wire format where call and result share one item.
        Dictionary<string, McpServerToolCallContent>? pendingMcpCalls = null;

        AgentResponseUpdate? previousUpdate = null;
        StreamingEventGenerator? generator = null;
        bool isWorkflowStream = false;
        while (await updateEnumerator.MoveNextAsync().ConfigureAwait(false))
        {
            cancellationToken.ThrowIfCancellationRequested();
            var update = updateEnumerator.Current;

            if (bufferedUpdates is not null && suppressionTracker.CanFlush())
            {
                foreach (var evt in FlushBufferedUpdates(isEndOfStream: false))
                {
                    cancellationToken.ThrowIfCancellationRequested();
                    yield return evt;
                }
            }

            if (bufferedUpdates is not null ||
                (update.RawRepresentation is not WorkflowEvent && InformationalFunctionCallTracker.ContainsTrackedFunctionContent(update.Contents)))
            {
                (bufferedUpdates ??= []).Add(update);
                suppressionTracker.OnUpdateBuffered(update);

                // Immediately flush when this update resolves all buffered function calls/results
                // (e.g., an already-informational call, a matched result, or a reversed pair).
                if (suppressionTracker.CanFlush())
                {
                    foreach (var evt in FlushBufferedUpdates(isEndOfStream: false))
                    {
                        cancellationToken.ThrowIfCancellationRequested();
                        yield return evt;
                    }
                }

                continue;
            }

            foreach (var evt in ProcessUpdate(update, listIndex: -1, suppressedResults: null))
            {
                cancellationToken.ThrowIfCancellationRequested();
                yield return evt;
            }
        }

        if (bufferedUpdates is not null)
        {
            foreach (var evt in FlushBufferedUpdates(isEndOfStream: true))
            {
                cancellationToken.ThrowIfCancellationRequested();
                yield return evt;
            }
        }

        // Finalize the active generator.
        cancellationToken.ThrowIfCancellationRequested();
        foreach (var evt in generator?.Complete() ?? [])
        {
            cancellationToken.ThrowIfCancellationRequested();
            OnEvent(evt);
            yield return evt;
        }

        // Flush any MCP tool calls that reached stream completion without a matching result.
        if (pendingMcpCalls is { Count: > 0 })
        {
            foreach (McpServerToolCallContent pendingCall in pendingMcpCalls.Values)
            {
                cancellationToken.ThrowIfCancellationRequested();
                outputIndex = items.Count;
                MCPCallItemResource mcpItem = McpCallEventGenerator.CreateItemResource(
                    pendingCall,
                    result: null,
                    context.JsonSerializerOptions);

                StreamingOutputItemAdded added = new()
                {
                    SequenceNumber = seq.Increment(),
                    OutputIndex = outputIndex,
                    Item = mcpItem
                };
                OnEvent(added);
                yield return added;

                cancellationToken.ThrowIfCancellationRequested();
                StreamingOutputItemDone done = new()
                {
                    SequenceNumber = seq.Increment(),
                    OutputIndex = outputIndex,
                    Item = mcpItem
                };
                OnEvent(done);
                yield return done;
            }
        }

        cancellationToken.ThrowIfCancellationRequested();
        yield return new StreamingResponseCompleted { SequenceNumber = seq.Increment(), Response = CreateResponse(status: ResponseStatus.Completed, outputs: items) };

        IEnumerable<StreamingResponseEvent> FlushBufferedUpdates(bool isEndOfStream)
        {
            List<AgentResponseUpdate> toFlush = bufferedUpdates!;
            bufferedUpdates = null;

            IList<AIContent>?[] contentLists = new IList<AIContent>?[toFlush.Count];
            for (int i = 0; i < toFlush.Count; i++)
            {
                if (toFlush[i].RawRepresentation is not WorkflowEvent)
                {
                    contentLists[i] = toFlush[i].Contents;
                }
            }

            HashSet<(int ListIndex, int ContentIndex)>? suppressedResults = suppressionTracker.EvaluateBatch(
                contentLists,
                isEndOfStream);

            for (int i = 0; i < toFlush.Count; i++)
            {
                cancellationToken.ThrowIfCancellationRequested();
                foreach (StreamingResponseEvent evt in ProcessUpdate(toFlush[i], listIndex: i, suppressedResults))
                {
                    cancellationToken.ThrowIfCancellationRequested();
                    yield return evt;
                }
            }
        }

        IEnumerable<StreamingResponseEvent> ProcessUpdate(
            AgentResponseUpdate update,
            int listIndex,
            HashSet<(int ListIndex, int ContentIndex)>? suppressedResults)
        {
            cancellationToken.ThrowIfCancellationRequested();

            // Special-case for agent framework workflow events.
            if (update.RawRepresentation is WorkflowEvent workflowEvent)
            {
                isWorkflowStream = true;

                // Convert executor events to standard OpenAI output_item events
                if (workflowEvent is ExecutorInvokedEvent invokedEvent)
                {
                    var itemId = IdGenerator.NewId(prefix: "item");
                    // Store the item ID for this executor so we can reuse it for completion/failure
                    executorItemIds[invokedEvent.ExecutorId] = itemId;

                    var item = new ExecutorActionItemResource
                    {
                        Id = itemId,
                        ExecutorId = invokedEvent.ExecutorId,
                        Status = "in_progress",
                        CreatedAt = DateTimeOffset.UtcNow.ToUnixTimeSeconds()
                    };

                    yield return new StreamingOutputItemAdded
                    {
                        SequenceNumber = seq.Increment(),
                        OutputIndex = outputIndex,
                        Item = item
                    };
                }
                else if (workflowEvent is ExecutorCompletedEvent completedEvent)
                {
                    // Reuse the item ID from the invoked event, or generate a new one if not found
                    var itemId = executorItemIds.TryGetValue(completedEvent.ExecutorId, out var existingId)
                        ? existingId
                        : IdGenerator.NewId(prefix: "item");

                    // Remove from tracking as this executor run is now complete
                    executorItemIds.Remove(completedEvent.ExecutorId);
                    JsonElement? resultData = null;
                    if (completedEvent.Data != null && JsonSerializer.IsReflectionEnabledByDefault)
                    {
                        resultData = JsonSerializer.SerializeToElement(
                            completedEvent.Data,
                            OpenAIHostingJsonUtilities.DefaultOptions.GetTypeInfo(typeof(object)));
                    }

                    var item = new ExecutorActionItemResource
                    {
                        Id = itemId,
                        ExecutorId = completedEvent.ExecutorId,
                        Status = "completed",
                        Result = resultData,
                        CreatedAt = DateTimeOffset.UtcNow.ToUnixTimeSeconds()
                    };

                    yield return new StreamingOutputItemDone
                    {
                        SequenceNumber = seq.Increment(),
                        OutputIndex = outputIndex,
                        Item = item
                    };
                }
                else if (workflowEvent is ExecutorFailedEvent failedEvent)
                {
                    // Reuse the item ID from the invoked event, or generate a new one if not found
                    var itemId = executorItemIds.TryGetValue(failedEvent.ExecutorId, out var existingId)
                        ? existingId
                        : IdGenerator.NewId(prefix: "item");

                    // Remove from tracking as this executor run has now failed
                    executorItemIds.Remove(failedEvent.ExecutorId);

                    var item = new ExecutorActionItemResource
                    {
                        Id = itemId,
                        ExecutorId = failedEvent.ExecutorId,
                        Status = "failed",
                        Error = GetClientErrorMessage(update),
                        CreatedAt = DateTimeOffset.UtcNow.ToUnixTimeSeconds()
                    };

                    yield return new StreamingOutputItemDone
                    {
                        SequenceNumber = seq.Increment(),
                        OutputIndex = outputIndex,
                        Item = item
                    };
                }
                else
                {
                    // For other workflow events (not executor-specific), keep the old format as fallback
                    yield return CreateWorkflowEventResponse(workflowEvent, update, seq.Increment(), outputIndex);
                }
                if (workflowEvent is not RequestInfoEvent || !update.Contents.Any(content => content is ToolApprovalRequestContent))
                {
                    yield break;
                }
            }

            if (previousUpdate is null)
            {
                previousUpdate = update;
            }
            else if (!IsSameMessage(update, previousUpdate))
            {
                // Finalize the current generator and derive outputIndex from completed output items
                // so updates that emit no output item (omitted informational-only tool messages,
                // buffered MCP calls, local DevUI approval events, or usage-only updates)
                // do not create gaps against response.output.
                if (generator is not null)
                {
                    foreach (var evt in generator.Complete())
                    {
                        OnEvent(evt);
                        yield return evt;
                    }

                    generator = null;
                    outputIndex = items.Count;
                }

                previousUpdate = update;
            }

            for (int contentIndex = 0; contentIndex < update.Contents.Count; contentIndex++)
            {
                cancellationToken.ThrowIfCancellationRequested();
                var content = update.Contents[contentIndex];

                // Workflow approvals must use the scoped request ID from RequestInfoEvent,
                // not the inner agent's earlier approval update.
                if (isWorkflowStream && content is ToolApprovalRequestContent && update.RawRepresentation is not RequestInfoEvent)
                {
                    continue;
                }

                // Usage content is handled separately.
                if (content is UsageContent usageContent && usageContent.Details != null)
                {
                    latestUsage += usageContent.Details.ToResponseUsage();
                    continue;
                }

                // Server-executed function calls (and already-informational approval requests) plus their
                // paired results are internal notifications, not client-executable Responses items.
                if (InformationalFunctionCallTracker.IsInformationalFunctionCall(content))
                {
                    continue;
                }

                if (content is FunctionResultContent && suppressedResults?.Contains((listIndex, contentIndex)) == true)
                {
                    continue;
                }

                // Register live function approval calls so a deferred InformationalOnly flip later in the
                // stream still suppresses their paired FunctionResultContent without blocking live delivery.
                if (content is ToolApprovalRequestContent { ToolCall: FunctionCallContent { InformationalOnly: false } liveApprovalCall })
                {
                    suppressionTracker.TrackLiveApprovalCall(liveApprovalCall);
                }

                // Preserve annotation-only updates on the active assistant message without closing it.
                if (content.GetType() == typeof(AIContent))
                {
                    if (generator is AssistantMessageEventGenerator assistantGenerator && content.Annotations is { Count: > 0 })
                    {
                        foreach (var evt in assistantGenerator.ProcessContent(content))
                        {
                            OnEvent(evt);
                            yield return evt;
                        }
                    }

                    continue;
                }

                // Stash MCP tool calls for later correlation with their results.
                // The OpenAI mcp_call item combines call and result into a single output item.
                if (content is McpServerToolCallContent mcpCall)
                {
                    (pendingMcpCalls ??= new(StringComparer.Ordinal))[mcpCall.CallId] = mcpCall;
                    continue;
                }

                // Skip orphaned MCP results before closing any active generator or advancing outputIndex.
                if (content is McpServerToolResultContent orphanMcpResult &&
                    pendingMcpCalls?.ContainsKey(orphanMcpResult.CallId) != true)
                {
                    continue;
                }

                // Create a new generator if there is no existing one or the existing one does not support the content.
                if (generator?.IsSupported(content) != true)
                {
                    // Finalize the current generator, if there is one.
                    if (generator is not null)
                    {
                        foreach (var evt in generator.Complete())
                        {
                            OnEvent(evt);
                            yield return evt;
                        }

                        // Derive the next output index from completed output items so generators that emit
                        // only custom DevUI events (such as local function approvals) do not leave gaps.
                        outputIndex = items.Count;
                    }

                    // Create a new generator based on the content type.
                    generator = content switch
                    {
                        TextContent => new AssistantMessageEventGenerator(context.IdGenerator, seq, outputIndex),
                        TextReasoningContent => new TextReasoningContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        FunctionCallContent => new FunctionCallEventGenerator(context.IdGenerator, seq, outputIndex, context.JsonSerializerOptions),
                        FunctionResultContent => new FunctionResultEventGenerator(context.IdGenerator, seq, outputIndex),
                        McpServerToolResultContent when pendingMcpCalls is not null => new McpCallEventGenerator(seq, outputIndex, context.JsonSerializerOptions, pendingMcpCalls),
                        ToolApprovalRequestContent { ToolCall: FunctionCallContent or McpServerToolCallContent } => new ToolApprovalRequestEventGenerator(context.IdGenerator, seq, outputIndex, context.JsonSerializerOptions),
                        ToolApprovalResponseContent => new ToolApprovalResponseEventGenerator(context.IdGenerator, seq, outputIndex),
                        ErrorContent => new ErrorContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        UriContent uriContent when uriContent.HasTopLevelMediaType("image") => new ImageContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        DataContent dataContent when dataContent.HasTopLevelMediaType("image") => new ImageContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        DataContent dataContent when dataContent.HasTopLevelMediaType("audio") => new AudioContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        HostedFileContent => new HostedFileContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        DataContent => new FileContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        _ => null
                    };

                    // If no generator could be created, skip this content.
                    if (generator is null)
                    {
                        continue;
                    }
                }

                foreach (var evt in generator.ProcessContent(content))
                {
                    cancellationToken.ThrowIfCancellationRequested();
                    OnEvent(evt);
                    yield return evt;
                    cancellationToken.ThrowIfCancellationRequested();
                }
            }
        }

        void OnEvent(StreamingResponseEvent evt)
        {
            if (evt is StreamingOutputItemDone itemDone)
            {
                items.Add(itemDone.Item);
            }
        }

        Response CreateResponse(ResponseStatus status = ResponseStatus.Completed, IEnumerable<ItemResource>? outputs = null)
        {
            return new Response
            {
                Agent = request.Agent?.ToAgentId(),
                Background = request.Background,
                Conversation = request.Conversation ?? new ConversationReference { Id = context.ConversationId },
                CreatedAt = createdAt.ToUnixTimeSeconds(),
                Error = null,
                Id = context.ResponseId,
                Instructions = request.Instructions,
                Logprobs = request.Logprobs,
                MaxOutputTokens = request.MaxOutputTokens,
                MaxToolCalls = request.MaxToolCalls,
                Metadata = request.Metadata != null ? new Dictionary<string, string>(request.Metadata) : [],
                Model = request.Model,
                Output = outputs?.ToList() ?? [],
                ParallelToolCalls = request.ParallelToolCalls ?? true,
                PreviousResponseId = request.PreviousResponseId,
                Prompt = request.Prompt,
                PromptCacheKey = request.PromptCacheKey,
                Reasoning = request.Reasoning,
                SafetyIdentifier = request.SafetyIdentifier,
                ServiceTier = request.ServiceTier,
                Status = status,
                Store = request.Store ?? true,
                Temperature = request.Temperature ?? 1.0,
                Text = request.Text,
                ToolChoice = request.ToolChoice,
                Tools = [.. request.Tools ?? []],
                TopLogprobs = request.TopLogprobs,
                TopP = request.TopP ?? 1.0,
                Truncation = request.Truncation,
                Usage = latestUsage,
#pragma warning disable CS0618 // Type or member is obsolete
                User = request.User,
#pragma warning restore CS0618 // Type or member is obsolete
            };
        }
    }

    private static bool IsSameMessage(AgentResponseUpdate? first, AgentResponseUpdate? second)
    {
        return IsSameValue(first?.MessageId, second?.MessageId)
            && IsSameValue(first?.AuthorName, second?.AuthorName)
            && IsSameRole(first?.Role, second?.Role);

        static bool IsSameValue(string? str1, string? str2) =>
            str1 is not { Length: > 0 } || str2 is not { Length: > 0 } || str1 == str2;

        static bool IsSameRole(ChatRole? value1, ChatRole? value2) =>
            !value1.HasValue || !value2.HasValue || value1.Value == value2.Value;
    }

    /// <summary>
    /// Gets the error text to send to the client for a failed workflow update.
    /// </summary>
    /// <remarks>
    /// The workflow host places client-facing error text in <see cref="ErrorContent"/> according to its
    /// exception detail setting. The exception carried by the workflow event is never sent to the client.
    /// </remarks>
    private static string GetClientErrorMessage(AgentResponseUpdate update) =>
        update.Contents.OfType<ErrorContent>().FirstOrDefault()?.Message is { Length: > 0 } message
            ? message
            : GenericWorkflowErrorMessage;

    private static StreamingWorkflowEventComplete CreateWorkflowEventResponse(WorkflowEvent workflowEvent, AgentResponseUpdate update, int sequenceNumber, int outputIndex)
    {
        // Extract executor_id if this is an ExecutorEvent
        string? executorId = null;
        if (workflowEvent is ExecutorEvent execEvent)
        {
            executorId = execEvent.ExecutorId;
        }
        JsonElement eventData;
        if (JsonSerializer.IsReflectionEnabledByDefault)
        {
            JsonElement? dataElement = null;
            if (workflowEvent.Data is Exception exception)
            {
                // A workflow event carrying an exception ends the response as failed. Report only the error
                // text selected by the workflow host; the exception itself is never sent to the client.
                throw new InvalidOperationException(GetClientErrorMessage(update), exception);
            }

            if (workflowEvent.Data is not null)
            {
                dataElement = JsonSerializer.SerializeToElement(workflowEvent.Data, OpenAIHostingJsonUtilities.DefaultOptions.GetTypeInfo(typeof(object)));
            }

            var eventDataObj = new WorkflowEventData
            {
                EventType = workflowEvent.GetType().Name,
                Data = dataElement,
                ExecutorId = executorId,
                Timestamp = DateTime.UtcNow.ToString("O")
            };

            eventData = JsonSerializer.SerializeToElement(eventDataObj, OpenAIHostingJsonUtilities.DefaultOptions.GetTypeInfo(typeof(WorkflowEventData)));
        }
        else
        {
            eventData = JsonSerializer.SerializeToElement(
                "Unsupported. Workflow event serialization is currently only supported when JsonSerializer.IsReflectionEnabledByDefault is true.",
                OpenAIHostingJsonContext.Default.String);
        }

        // Create the properly typed streaming workflow event
        return new StreamingWorkflowEventComplete
        {
            SequenceNumber = sequenceNumber,
            OutputIndex = outputIndex,
            Data = eventData,
            ExecutorId = executorId,
            ItemId = IdGenerator.NewId(prefix: "wf", stringLength: 8, delimiter: "")
        };
    }
}
