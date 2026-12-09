// Copyright (c) Microsoft. All rights reserved.

#pragma warning disable OPENAI001 // Responses API preview types.

using Azure.AI.Extensions.OpenAI;
using Azure.AI.Projects;
using Microsoft.Agents.AI;
using Microsoft.Agents.AI.Compaction;
using Microsoft.Agents.AI.Tools.Shell;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.Logging;

namespace Harness_Step06_Freehand;

/// <summary>
/// Identifies which harness configuration is being built and evaluated.
/// </summary>
internal enum HarnessArm
{
    /// <summary>Minimal Freehand agent: descriptive runtime prompt, single self-timed bash tool, editable transcript.jsonl, meter.</summary>
    Freehand,

    /// <summary>Default MAF HarnessAgent: opinionated guidelines, Todo, Mode (execute), FileMemory, FileAccess, Skills, 30s Docker shell, auto-compaction.</summary>
    DefaultHarness,

    /// <summary>Lean MAF HarnessAgent: HarnessAgent with optional providers disabled, minimal instructions, 600s Docker shell, and auto-compaction.</summary>
    LeanHarness,
}

/// <summary>
/// Holds an assembled agent together with its disposable resources and live telemetry handles.
/// </summary>
internal sealed class BuiltHarnessRun : IAsyncDisposable
{
    private readonly List<IAsyncDisposable> _asyncDisposables = [];
    private readonly List<IDisposable> _disposables = [];
    private readonly List<string> _tempDirsToDelete = [];
    private readonly List<DockerShellExecutor> _containersToConfirmStopped = [];

    public required AIAgent Agent { get; init; }

    public required UsageMeterChatClient Meter { get; init; }

    public FileChatHistoryProvider? FileHistory { get; init; }

    public CountingCompactionStrategy? CompactionCounter { get; init; }

    public void Track(IAsyncDisposable disposable)
    {
        this._asyncDisposables.Add(disposable);
        if (disposable is DockerShellExecutor dockerExecutor)
        {
            this._containersToConfirmStopped.Add(dockerExecutor);
        }
    }

    public void Track(IDisposable disposable) => this._disposables.Add(disposable);

    public void TrackTempDir(string dir) => this._tempDirsToDelete.Add(dir);

    /// <summary>
    /// Disposes tracked resources and verifies that all tracked Docker containers have stopped before returning,
    /// failing closed so host-side verification never runs while a container could still mutate the workspace.
    /// </summary>
    public async Task DisposeAndVerifyShutdownAsync(CancellationToken cancellationToken = default)
    {
        await this.DisposeAsync().ConfigureAwait(false);
        foreach (DockerShellExecutor container in this._containersToConfirmStopped)
        {
            await FreehandShell.EnsureContainerStoppedAsync(container, cancellationToken).ConfigureAwait(false);
        }
    }

    public async ValueTask DisposeAsync()
    {
        foreach (IAsyncDisposable d in this._asyncDisposables)
        {
            try
            {
                await d.DisposeAsync().ConfigureAwait(false);
            }
            catch (Exception ex) when (ex is IOException or InvalidOperationException or ObjectDisposedException or System.ComponentModel.Win32Exception)
            {
                Console.Error.WriteLine($"Warning: failed to dispose {d.GetType().Name}: {ex.Message}");
            }
        }

        foreach (IDisposable d in this._disposables)
        {
            try
            {
                d.Dispose();
            }
            catch (Exception ex) when (ex is IOException or InvalidOperationException or ObjectDisposedException or System.ComponentModel.Win32Exception)
            {
                Console.Error.WriteLine($"Warning: failed to dispose {d.GetType().Name}: {ex.Message}");
            }
        }

        foreach (string dir in this._tempDirsToDelete)
        {
            Scenarios.ScenarioHelpers.TryDeleteDirectory(dir);
        }
    }
}

/// <summary>
/// Compaction wrapper that counts how many times an inner <see cref="CompactionStrategy"/> actually compacted history.
/// </summary>
internal sealed class CountingCompactionStrategy : CompactionStrategy
{
    private readonly CompactionStrategy _inner;

    public CountingCompactionStrategy(CompactionStrategy inner)
        : base(CompactionTriggers.Always)
    {
        this._inner = inner;
    }

    /// <summary>Gets the number of times compaction modified the message index.</summary>
    public int CompactionCount { get; private set; }

    /// <inheritdoc />
    protected override async ValueTask<bool> CompactCoreAsync(
        CompactionMessageIndex index,
        ILogger logger,
        CancellationToken cancellationToken)
    {
        bool compacted = await this._inner.CompactAsync(index, logger, cancellationToken).ConfigureAwait(false);
        if (compacted)
        {
            this.CompactionCount++;
        }

        return compacted;
    }
}

/// <summary>
/// Builds the three comparable MAF agent configurations: Freehand, DefaultHarness, and LeanHarness.
/// </summary>
internal static class FreehandAgentFactory
{
    /// <summary>Transcript file name stored inside the workspace for Freehand runs.</summary>
    public const string TranscriptFileName = "transcript.jsonl";

    /// <summary>Maximum tool-loop iterations allowed per run so limits are governed by budget/context rather than a low turn cap.</summary>
    public const int MaxIterations = 500;

    /// <summary>
    /// A ~200-word descriptive prompt explaining only how the Freehand runtime works.
    /// No workflow steps, no behavioral rules, no tool-selection prescriptions, and no runtime reminders.
    /// </summary>
    public static string BuildFreehandPrompt() =>
        $"""
        You are running inside a minimal agent runtime in a .NET 11 SDK Linux container.

        How the runtime works:
        - You have one tool, `bash`, which runs a command in a persistent shell inside `/workspace`
          (no network access). The default timeout is {FreehandShell.DefaultTimeoutSeconds} seconds;
          pass `timeout_s` (1 to {FreehandShell.MaxTimeoutSeconds}) to override it per command.
          The working directory and exported variables persist between calls. Output above
          {FreehandShell.OutputLimitBytes:N0} bytes per stream is truncated in the middle.
        - Each turn, the runtime sends your context to the model and runs the tool calls you make.
          When you reply without calling a tool, the run ends and that reply is your final answer.
        - Your context is the JSON Lines file `/workspace/{TranscriptFileName}`. Each line is one
          serialized message (role + contents). The assistant tool-call message is saved before
          `bash` executes. If you edit the transcript during a tool call, preserve unresolved tool
          calls and both sides of every retained call/result pair; invalid edits are reverted.
          The runtime reloads your edited file before the next model call.
        - Every tool result ends with a status line: turn number, context size against the context
          limit, cumulative tokens, estimated cost against the budget, and elapsed time. The run
          stops when the budget is used up, or before a model call whose context would exceed the limit.

        Nothing else is decided for you. How you approach the task, which commands or scripts you
        write, and how you manage your context are all yours to decide.
        """;

    private const string LeanHarnessInstructions =
        """
        You are an autonomous software engineering assistant running with a Docker bash shell rooted at `/workspace` (a .NET 11 SDK container with no network access).
        Use `run_shell` to inspect files, run commands, edit code, and verify your work before replying with your final summary.
        """;

    private const string DefaultHarnessSupplementalInstructions =
        """
        You are working autonomously in a headless environment with `/workspace` mounted inside a .NET 11 SDK Linux container (no network access).
        You have `run_shell` to execute commands inside `/workspace` as well as `file_access_*` tools mapped to `/workspace`.
        Complete the task end to end and verify your results before replying with your final summary.
        """;

    /// <summary>
    /// Assembles the requested <see cref="HarnessArm"/> wired to <paramref name="projectClient"/> and <paramref name="workspace"/>.
    /// </summary>
    public static async Task<BuiltHarnessRun> CreateAsync(
        HarnessArm arm,
        AIProjectClient projectClient,
        string modelDeployment,
        string workspace,
        double budgetUsd,
        int contextLimitTokens,
        ReasoningEffort? reasoningEffort = null,
        bool verboseConsole = true,
        CancellationToken cancellationToken = default)
    {
        // Always disable server-side response storage so local history (and Freehand edits) is authoritative,
        // and include encrypted reasoning content so reasoning models preserve chain-of-thought across turns.
        IChatClient leafClient = projectClient
            .GetProjectOpenAIClient()
            .GetResponsesClient()
            .AsIChatClientWithStoredOutputDisabled(modelDeployment);

        ModelPricing pricing = ModelPricing.ForModel(modelDeployment);
        ReasoningOptions? reasoning = reasoningEffort.HasValue
            ? new ReasoningOptions { Effort = reasoningEffort.Value }
            : null;

        return arm switch
        {
            HarnessArm.Freehand => await BuildFreehandAsync(
                leafClient, pricing, workspace, budgetUsd, contextLimitTokens, reasoning, verboseConsole, cancellationToken).ConfigureAwait(false),
            HarnessArm.DefaultHarness => await BuildDefaultHarnessAsync(
                leafClient, pricing, workspace, budgetUsd, contextLimitTokens, reasoning, cancellationToken).ConfigureAwait(false),
            HarnessArm.LeanHarness => await BuildLeanHarnessAsync(
                leafClient, pricing, workspace, budgetUsd, contextLimitTokens, reasoning, cancellationToken).ConfigureAwait(false),
            _ => throw new ArgumentOutOfRangeException(nameof(arm), arm, "Unknown harness arm."),
        };
    }

    private static async Task<BuiltHarnessRun> BuildFreehandAsync(
        IChatClient leafClient,
        ModelPricing pricing,
        string workspace,
        double budgetUsd,
        int contextLimitTokens,
        ReasoningOptions? reasoning,
        bool verboseConsole,
        CancellationToken cancellationToken)
    {
        DockerShellExecutor shell = FreehandShell.CreateDockerExecutor(workspace, fixedTimeout: null);
        await shell.InitializeAsync(cancellationToken).ConfigureAwait(false);

        FileChatHistoryProvider historyProvider = new(Path.Join(workspace, TranscriptFileName));
        UsageMeterChatClient meter = new(leafClient, pricing, budgetUsd, contextLimitTokens);
        AIFunction bashTool = FreehandShell.CreateFreehandBashTool(shell, meter, verboseConsole);

        // Pass meter directly to AsAIAgent so WithDefaultAgentMiddleware builds:
        //   ... -> FunctionInvokingChatClient -> PerServiceCallChatHistoryPersistingChatClient -> DeferredOpenTelemetryChatClient -> UsageMeterChatClient -> leafClient
        // UsageMeterChatClient sits inner to PerServiceCallChatHistoryPersistingChatClient, so pre-call
        // budget and context checks always inspect the full reconstructed (and model-edited) transcript.
        ChatClientAgent agent = meter.AsAIAgent(new ChatClientAgentOptions
        {
            Name = "Freehand",
            ChatHistoryProvider = historyProvider,
            RequirePerServiceCallChatHistoryPersistence = true,
            ChatOptions = new ChatOptions
            {
                Instructions = BuildFreehandPrompt(),
                Tools = [bashTool],
                Reasoning = reasoning,
            },
        });

        // Raise the iteration cap after construction so budget and context limits govern termination instead of a low turn cap.
        FunctionInvokingChatClient ficc = agent.GetService<FunctionInvokingChatClient>()
            ?? throw new InvalidOperationException("Expected ChatClientAgent to configure a FunctionInvokingChatClient.");
        ficc.MaximumIterationsPerRequest = MaxIterations;

        BuiltHarnessRun run = new()
        {
            Agent = agent,
            Meter = meter,
            FileHistory = historyProvider,
        };
        run.Track(shell);
        return run;
    }

    private static async Task<BuiltHarnessRun> BuildDefaultHarnessAsync(
        IChatClient leafClient,
        ModelPricing pricing,
        string workspace,
        double budgetUsd,
        int contextLimitTokens,
        ReasoningOptions? reasoning,
        CancellationToken cancellationToken)
    {
        // Use DockerShellExecutor.DefaultTimeout (30s) — the documented default MAF developers wire into HarnessAgent.
        DockerShellExecutor shell = FreehandShell.CreateDockerExecutor(workspace, fixedTimeout: DockerShellExecutor.DefaultTimeout);
        await shell.InitializeAsync(cancellationToken).ConfigureAwait(false);

        // Give HarnessAgent the same USD budget ceiling, while letting MAF's ContextWindowCompactionStrategy
        // manage context growth (InputBudgetTokens == contextLimitTokens).
        UsageMeterChatClient meter = new(leafClient, pricing, budgetUsd, contextLimitTokens: null);

        const int ReservedOutputTokens = 4_000;
        CountingCompactionStrategy compaction = new(
            new ContextWindowCompactionStrategy(
                maxContextWindowTokens: contextLimitTokens + ReservedOutputTokens,
                maxOutputTokens: ReservedOutputTokens));

        // Isolate FileMemoryStore and empty skills dir in temp directories outside /workspace so they never pollute task output.
        string auxDir = Path.Join(Path.GetTempPath(), $"fh-harness-aux-{Guid.NewGuid():N}");
        string memoryDir = Path.Join(auxDir, "memory");
        string skillsDir = Path.Join(auxDir, "skills");
        Directory.CreateDirectory(memoryDir);
        Directory.CreateDirectory(skillsDir);

        AIAgent agent = meter.AsHarnessAgent(new HarnessAgentOptions
        {
            Name = "DefaultHarness",
            MaximumIterationsPerRequest = MaxIterations,
            CompactionStrategy = compaction,
            // Start AgentModeProvider in autonomous "execute" mode so headless runs do not pause waiting for user approval.
            AgentModeProviderOptions = new AgentModeProviderOptions { DefaultMode = "execute" },
            FileMemoryStore = new FileSystemAgentFileStore(memoryDir),
            // Run file_access_* operations inside the Docker container so parent-directory symlinks or FIFOs
            // stay trapped inside Docker's namespace, memory, PID, and timeout boundaries.
            FileAccessStore = new DockerWorkspaceFileStore(shell),
            AgentSkillsSource = new AgentFileSkillsSource(skillsDir),
            ToolApprovalAgentOptions = new ToolApprovalAgentOptions
            {
                AutoApprovalRules = [FileAccessProvider.AllToolsAutoApprovalRule],
            },
            DisableWebSearch = true,
            DisableOpenTelemetry = true,
            ChatOptions = new ChatOptions
            {
                Instructions = DefaultHarnessSupplementalInstructions,
                Tools = [FreehandShell.CreateFixedTimeoutShellTool(shell, (int)DockerShellExecutor.DefaultTimeout.TotalSeconds, name: "run_shell")],
                Reasoning = reasoning,
            },
        });

        BuiltHarnessRun run = new()
        {
            Agent = agent,
            Meter = meter,
            CompactionCounter = compaction,
        };
        run.Track(shell);
        run.TrackTempDir(auxDir);
        return run;
    }

    private static async Task<BuiltHarnessRun> BuildLeanHarnessAsync(
        IChatClient leafClient,
        ModelPricing pricing,
        string workspace,
        double budgetUsd,
        int contextLimitTokens,
        ReasoningOptions? reasoning,
        CancellationToken cancellationToken)
    {
        // Lean HarnessAgent: same MAF HarnessAgent class, disabling opinionated providers via HarnessAgentOptions
        // and raising the shell timeout to 600s, while keeping MAF's built-in ContextWindowCompactionStrategy.
        DockerShellExecutor shell = FreehandShell.CreateDockerExecutor(
            workspace,
            fixedTimeout: TimeSpan.FromSeconds(FreehandShell.DefaultTimeoutSeconds));
        await shell.InitializeAsync(cancellationToken).ConfigureAwait(false);

        UsageMeterChatClient meter = new(leafClient, pricing, budgetUsd, contextLimitTokens: null);

        const int ReservedOutputTokens = 4_000;
        CountingCompactionStrategy compaction = new(
            new ContextWindowCompactionStrategy(
                maxContextWindowTokens: contextLimitTokens + ReservedOutputTokens,
                maxOutputTokens: ReservedOutputTokens));

        AIAgent agent = meter.AsHarnessAgent(new HarnessAgentOptions
        {
            Name = "LeanHarness",
            MaximumIterationsPerRequest = MaxIterations,
            CompactionStrategy = compaction,
            HarnessInstructions = LeanHarnessInstructions,
            DisableTodoProvider = true,
            DisableAgentModeProvider = true,
            DisableFileMemory = true,
            DisableAgentSkillsProvider = true,
            DisableWebSearch = true,
            DisableToolAutoApproval = true,
            DisableOpenTelemetry = true,
            ChatOptions = new ChatOptions
            {
                Tools = [FreehandShell.CreateFixedTimeoutShellTool(shell, FreehandShell.DefaultTimeoutSeconds, name: "run_shell")],
                Reasoning = reasoning,
            },
        });

        BuiltHarnessRun run = new()
        {
            Agent = agent,
            Meter = meter,
            CompactionCounter = compaction,
        };
        run.Track(shell);
        return run;
    }
}
