// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Workflows;
using Microsoft.Agents.AI.Workflows.Declarative;
using Microsoft.Extensions.AI;

namespace DifferentialRunner;

internal static class WorkflowRunner
{
    internal static async Task<List<string>> RunAsync(string yaml, string input)
    {
        using StringReader reader = new(yaml);
        Workflow workflow = DeclarativeWorkflowBuilder.Build<string>(reader, new(new LocalInputProvider()));
        using CancellationTokenSource deadline = new(TimeSpan.FromSeconds(10));
        StreamingRun run = await InProcessExecution.RunStreamingAsync(workflow, input, cancellationToken: deadline.Token).ConfigureAwait(false);
        await using var runCleanup = run.ConfigureAwait(false);
        List<string> messages = [];
        await foreach (WorkflowEvent evt in run.WatchStreamAsync(deadline.Token).ConfigureAwait(false))
        {
            switch (evt)
            {
                case MessageActivityEvent activity:
                    messages.Add(activity.Message);
                    break;
                case WorkflowErrorEvent error:
                    throw new InvalidOperationException("Declarative workflow failed.", error.Exception);
                case ExecutorFailedEvent failed:
                    throw new InvalidOperationException($"Declarative workflow executor failed: {failed.Data}");
            }
        }

        return messages;
    }

    // The .NET root executor uses the provider to register input, even without any agent actions.
    private sealed class LocalInputProvider : ResponseAgentProvider
    {
        public override Task<string> CreateConversationAsync(CancellationToken cancellationToken = default) =>
            Task.FromResult("differential-conversation");

        public override Task<ChatMessage> CreateMessageAsync(
            string conversationId, ChatMessage conversationMessage, CancellationToken cancellationToken = default) =>
            Task.FromResult(conversationMessage);

        public override Task<ChatMessage> GetMessageAsync(
            string conversationId, string messageId, CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();

        public override IAsyncEnumerable<AgentResponseUpdate> InvokeAgentAsync(
            string agentId, string? agentVersion, string? conversationId, IEnumerable<ChatMessage>? messages,
            IDictionary<string, object?>? inputArguments, CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();

        public override IAsyncEnumerable<ChatMessage> GetMessagesAsync(
            string conversationId, int? limit = null, string? after = null, string? before = null,
            bool newestFirst = false, CancellationToken cancellationToken = default) =>
            throw new NotSupportedException();
    }
}
