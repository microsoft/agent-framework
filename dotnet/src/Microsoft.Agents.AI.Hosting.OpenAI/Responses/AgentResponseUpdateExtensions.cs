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

        // Track CallIds of server-executed (InformationalOnly) function calls so matching
        // FunctionResultContent items are omitted instead of emitted as function_call_output.
        HashSet<string>? informationalCallIds = null;

        // FunctionInvokingChatClient yields a FunctionCallContent before invoking the tool locally
        // and flips InformationalOnly to true in place once executed, before yielding its result.
        // Hold updates starting at a non-informational FunctionCallContent until either all buffered
        // calls become InformationalOnly (allowing them to be dropped and live streaming to resume)
        // or the stream ends (confirming they are client-executable calls).
        List<AgentResponseUpdate>? bufferedUpdates = null;

        AgentResponseUpdate? previousUpdate = null;
        StreamingEventGenerator? generator = null;
        while (await updateEnumerator.MoveNextAsync().ConfigureAwait(false))
        {
            cancellationToken.ThrowIfCancellationRequested();
            var update = updateEnumerator.Current;

            if (bufferedUpdates is not null && !ContainsNonInformationalFunctionCall(bufferedUpdates))
            {
                foreach (var evt in FlushBufferedUpdates())
                {
                    yield return evt;
                }
            }

            if (bufferedUpdates is not null || ContainsNonInformationalFunctionCall(update))
            {
                (bufferedUpdates ??= []).Add(update);
                continue;
            }

            foreach (var evt in ProcessUpdate(update))
            {
                yield return evt;
            }
        }

        if (bufferedUpdates is not null)
        {
            foreach (var evt in FlushBufferedUpdates())
            {
                yield return evt;
            }
        }

        // Finalize the active generator.
        foreach (var evt in generator?.Complete() ?? [])
        {
            OnEvent(evt);
            yield return evt;
        }

        yield return new StreamingResponseCompleted { SequenceNumber = seq.Increment(), Response = CreateResponse(status: ResponseStatus.Completed, outputs: items) };

        IEnumerable<StreamingResponseEvent> FlushBufferedUpdates()
        {
            List<AgentResponseUpdate> toFlush = bufferedUpdates!;
            bufferedUpdates = null;

            // Pre-scan buffered updates so informational CallIds are recorded even when a
            // FunctionResultContent appears before its matching InformationalOnly FunctionCallContent.
            foreach (AgentResponseUpdate buffered in toFlush)
            {
                if (buffered.RawRepresentation is not WorkflowEvent)
                {
                    AgentResponseExtensions.CollectInformationalFunctionCallIds(buffered.Contents, ref informationalCallIds);
                }
            }

            foreach (AgentResponseUpdate buffered in toFlush)
            {
                foreach (StreamingResponseEvent evt in ProcessUpdate(buffered))
                {
                    yield return evt;
                }
            }
        }

        IEnumerable<StreamingResponseEvent> ProcessUpdate(AgentResponseUpdate update)
        {
            // Special-case for agent framework workflow events.
            if (update.RawRepresentation is WorkflowEvent workflowEvent)
            {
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

                yield break;
            }

            if (previousUpdate is null)
            {
                previousUpdate = update;
            }
            else if (!IsSameMessage(update, previousUpdate))
            {
                // Finalize the current generator when moving to a new message.
                foreach (var evt in generator?.Complete() ?? [])
                {
                    OnEvent(evt);
                    yield return evt;
                }

                // Only advance outputIndex when the previous message actually emitted an output item;
                // omitted informational-only tool messages must not leave gaps in output_index.
                if (generator is not null)
                {
                    generator = null;
                    outputIndex++;
                }

                previousUpdate = update;
            }

            // Record informational CallIds from this update first so same-update call/result pairs
            // suppress the result regardless of content order.
            AgentResponseExtensions.CollectInformationalFunctionCallIds(update.Contents, ref informationalCallIds);

            using var contentEnumerator = update.Contents.GetEnumerator();
            while (contentEnumerator.MoveNext())
            {
                var content = contentEnumerator.Current;

                // Usage content is handled separately.
                if (content is UsageContent usageContent && usageContent.Details != null)
                {
                    latestUsage += usageContent.Details.ToResponseUsage();
                    continue;
                }

                // Server-executed function calls and their paired results are internal notifications,
                // not client-executable Responses function_call / function_call_output items.
                if (content is FunctionCallContent { InformationalOnly: true })
                {
                    continue;
                }

                if (content is FunctionResultContent functionResult &&
                    AgentResponseExtensions.IsInformationalFunctionResult(functionResult, informationalCallIds))
                {
                    continue;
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

                // Create a new generator if there is no existing one or the existing one does not support the content.
                if (generator?.IsSupported(content) != true)
                {
                    // Finalize the current generator, if there is one.
                    foreach (var evt in generator?.Complete() ?? [])
                    {
                        OnEvent(evt);
                        yield return evt;
                    }

                    // Increment output index when switching generators
                    if (generator is not null)
                    {
                        outputIndex++;
                    }

                    // Create a new generator based on the content type.
                    generator = content switch
                    {
                        TextContent => new AssistantMessageEventGenerator(context.IdGenerator, seq, outputIndex),
                        TextReasoningContent => new TextReasoningContentEventGenerator(context.IdGenerator, seq, outputIndex),
                        FunctionCallContent => new FunctionCallEventGenerator(context.IdGenerator, seq, outputIndex, context.JsonSerializerOptions),
                        FunctionResultContent => new FunctionResultEventGenerator(context.IdGenerator, seq, outputIndex),
                        ToolApprovalRequestContent => new ToolApprovalRequestEventGenerator(context.IdGenerator, seq, outputIndex, context.JsonSerializerOptions),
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
                    OnEvent(evt);
                    yield return evt;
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

    private static bool ContainsNonInformationalFunctionCall(AgentResponseUpdate update)
    {
        if (update.RawRepresentation is WorkflowEvent)
        {
            return false;
        }

        foreach (AIContent content in update.Contents)
        {
            if (content is FunctionCallContent { InformationalOnly: false })
            {
                return true;
            }
        }

        return false;
    }

    private static bool ContainsNonInformationalFunctionCall(List<AgentResponseUpdate> updates)
    {
        foreach (AgentResponseUpdate update in updates)
        {
            if (ContainsNonInformationalFunctionCall(update))
            {
                return true;
            }
        }

        return false;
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
