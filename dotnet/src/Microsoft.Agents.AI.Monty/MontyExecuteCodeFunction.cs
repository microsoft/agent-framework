// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Monty.Internal;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Monty;

/// <summary>
/// Standalone <c>execute_code</c> function backed by a Monty worker process.
/// </summary>
/// <remarks>
/// Tools and mounts are captured at construction. An approval-aware agent loop discovers
/// bundled approval through <see cref="AITool.GetService(Type, object?)"/>. Direct invocation
/// does not prompt for approval. If a tool starts requiring approval on a function that did
/// not require it, execution stops. Create a new function to pick up the new requirement.
/// Results contain text and, for captured files, <see cref="DataContent"/>.
/// </remarks>
public sealed class MontyExecuteCodeFunction : AIFunction
{
    internal const string ExecuteCodeName = "execute_code";

    private readonly MontyExecutor _executor;
    private readonly MontyExecutor.RunSnapshot _snapshot;
    private readonly AIFunction _inner;
    private readonly ApprovalRequiredAIFunction? _approvalProxy;

    /// <summary>
    /// Initializes a new instance of the <see cref="MontyExecuteCodeFunction"/> class.
    /// </summary>
    /// <param name="options">Optional function configuration.</param>
    /// <param name="loggerFactory">Optional logger factory for Monty lifecycle and security-boundary events.</param>
    public MontyExecuteCodeFunction(MontyCodeActProviderOptions? options = null, ILoggerFactory? loggerFactory = null)
        : this(new MontyExecutor(options ?? new(), loggerFactory), options)
    {
    }

    private MontyExecuteCodeFunction(MontyExecutor executor, MontyCodeActProviderOptions? options)
        : this(executor, executor.CreateSnapshot(
            MontyCodeActProvider.CollectTools(options?.Tools),
            MontyCodeActProvider.CollectMounts(options?.FileMounts)))
    {
    }

    internal MontyExecuteCodeFunction(MontyExecutor executor, MontyExecutor.RunSnapshot snapshot)
    {
        this._executor = executor;
        this._snapshot = snapshot;
        this._inner = AIFunctionFactory.Create(
            this.ExecuteCodeAsync,
            new AIFunctionFactoryOptions
            {
                Name = ExecuteCodeName,
                Description = InstructionBuilder.BuildExecuteCodeDescription(snapshot.Tools, snapshot.FileMounts, executor.UseFullToolSchema),
                ExcludeResultSchema = true,
            });
        if (MontyCodeActProvider.ComputeApprovalRequired(executor.ApprovalMode, snapshot.Tools))
        {
            this._approvalProxy = new ApprovalRequiredAIFunction(this);
        }
        executor.Logger.ContextPrepared(snapshot.Tools.Count, snapshot.FileMounts.Count, this._approvalProxy is not null);
    }

    /// <inheritdoc/>
    public override string Name => this._inner.Name;

    /// <inheritdoc/>
    public override string Description => this._inner.Description;

    /// <inheritdoc/>
    public override JsonElement JsonSchema => this._inner.JsonSchema;

    /// <inheritdoc/>
    public override object? GetService(Type serviceType, object? serviceKey = null)
    {
        if (serviceKey is null && serviceType == typeof(ApprovalRequiredAIFunction))
        {
            return this._approvalProxy;
        }

        return base.GetService(serviceType, serviceKey);
    }

    /// <inheritdoc/>
    protected override ValueTask<object?> InvokeCoreAsync(
        AIFunctionArguments arguments,
        CancellationToken cancellationToken) =>
        this._inner.InvokeAsync(arguments, cancellationToken);

    // AIFunctionFactory preserves typed AIContent results; object would serialize files into JSON.
    private Task<List<AIContent>> ExecuteCodeAsync(
        [Description("Python source code to execute in the Monty sandbox.")] string code,
        CancellationToken cancellationToken)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(code);
        FeatureUsageMarker.MarkUsed();
        return this._executor.ExecuteAsync(this._snapshot, code, this._approvalProxy is not null, cancellationToken);
    }
}
