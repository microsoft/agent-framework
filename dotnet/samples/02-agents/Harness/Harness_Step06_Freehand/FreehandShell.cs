// Copyright (c) Microsoft. All rights reserved.

using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Agents.AI.Tools.Shell;
using Microsoft.Extensions.AI;

namespace Harness_Step06_Freehand;

/// <summary>
/// Helpers for creating a sandboxed .NET 11 Docker shell and exposing the single Freehand
/// <c>bash(command, timeout_s)</c> tool with model-chosen per-call timeouts and bounded stream capture.
/// </summary>
internal static class FreehandShell
{
    /// <summary>Docker image used for the native C# .NET 11 ledger project inside the sandbox.</summary>
    public const string DotNetSdkImage = "mcr.microsoft.com/dotnet/sdk:11.0";

    /// <summary>Default per-command timeout in seconds when the model omits <c>timeout_s</c>.</summary>
    public const int DefaultTimeoutSeconds = 600;

    /// <summary>Maximum allowed per-command timeout in seconds.</summary>
    public const int MaxTimeoutSeconds = 3600;

    /// <summary>Per-stream (stdout and stderr) output truncation cap in bytes.</summary>
    public const int OutputLimitBytes = 16_000;

    /// <summary>Container-side stream capture cap in bytes, safely below ShellSession's 64,000-byte overflow threshold.</summary>
    public const int ContainerStreamCapBytes = 48 * 1024;

    /// <summary>
    /// Creates a hardened <see cref="DockerShellExecutor"/> configured for offline .NET 11 SDK builds and runs.
    /// </summary>
    public static DockerShellExecutor CreateDockerExecutor(string hostWorkspace)
    {
        string dockerBinary = FindDockerBinaryPath();
        return new DockerShellExecutor(
            dockerBinary,
            new DockerShellExecutorOptions
            {
                Image = DotNetSdkImage,
                Mode = ShellMode.Persistent,
                HostWorkdir = hostWorkspace,
                ContainerWorkdir = "/workspace",
                MountReadonly = false, // The model must edit both code and transcript.jsonl.
                Network = DockerNetworkMode.None,
                // .NET SDK + Roslyn need more headroom than the 512 MiB / 256 pids defaults.
                MemoryBytes = 2L * 1024 * 1024 * 1024,
                PidsLimit = 512,
                User = ResolveContainerUser(),
                ReadOnlyRoot = true,
                UnsafeExtraRunArgs = ["--cpus", "2"],
                // Host-side outer safety ceiling above the per-call GNU timeout (which handles per-command deadlines).
                Timeout = TimeSpan.FromSeconds(MaxTimeoutSeconds + 30),
                MaxOutputBytes = OutputLimitBytes,
                // Keep all dotnet/NuGet scratch files under the writable /tmp tmpfs and disable persistent
                // MSBuild/Roslyn background servers so commands exit cleanly inside a read-only container.
                Environment = new Dictionary<string, string>(StringComparer.Ordinal)
                {
                    ["HOME"] = "/tmp",
                    ["DOTNET_CLI_HOME"] = "/tmp",
                    ["NUGET_PACKAGES"] = "/tmp/nuget",
                    ["DOTNET_SKIP_FIRST_TIME_EXPERIENCE"] = "1",
                    ["DOTNET_CLI_TELEMETRY_OPTOUT"] = "1",
                    ["DOTNET_NOLOGO"] = "1",
                    ["MSBUILDDISABLENODEREUSE"] = "1",
                    ["DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER"] = "1",
                    ["DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE"] = "1",
                },
            });
    }

    /// <summary>
    /// Builds the single Freehand <c>bash(command, timeout_s)</c> tool backed by <paramref name="executor"/>.
    /// Each tool result ends with the current one-line meter status from <paramref name="meter"/>.
    /// </summary>
    public static AIFunction CreateFreehandBashTool(DockerShellExecutor executor, UsageMeter meter)
    {
        return AIFunctionFactory.Create(
            async (
                [Description("The bash command or script to run inside /workspace.")] string command,
                [Description("Optional timeout in seconds for this command (1 to 3600). Default: 600.")] double? timeout_s = null,
                CancellationToken cancellationToken = default) =>
            {
                string timeoutTag = timeout_s.HasValue
                    ? string.Create(CultureInfo.InvariantCulture, $"   (timeout {timeout_s.Value:0.#}s)")
                    : string.Empty;
                Console.WriteLine($"\n$ {command}{timeoutTag}");

                ShellResult result = await RunWithPerCallTimeoutAsync(
                    executor,
                    command,
                    timeout_s,
                    cancellationToken).ConfigureAwait(false);

                string output = result.FormatForModel();
                string preview = output.Length > 500 ? output[..500] + "..." : output;
                Console.WriteLine(preview);

                return $"{output}\n{meter.FormatStatusLine()}";
            },
            new AIFunctionFactoryOptions
            {
                Name = "bash",
                Description = "Run a command in a persistent bash shell in the /workspace directory.",
            });
    }

    /// <summary>
    /// Executes <paramref name="command"/> inside <paramref name="executor"/> under a per-call GNU <c>timeout</c>
    /// while preserving working directory and exported variables across calls and bounding both stdout and stderr
    /// with a rolling head+tail filter inside the container before bytes reach the host process.
    /// </summary>
    private static async Task<ShellResult> RunWithPerCallTimeoutAsync(
        DockerShellExecutor executor,
        string command,
        double? timeoutSeconds,
        CancellationToken cancellationToken)
    {
        int effectiveSeconds = timeoutSeconds.HasValue
            ? Math.Clamp((int)Math.Ceiling(timeoutSeconds.Value), 1, MaxTimeoutSeconds)
            : DefaultTimeoutSeconds;

        string encoded = Convert.ToBase64String(Encoding.UTF8.GetBytes(command));

        // Preserve a bounded head + rolling tail inside the container via a tiny perl filter so both initial
        // context and final test errors survive truncation without risking host memory growth on verbose stderr.
        // Install a SIGINT/SIGTERM handler so timed-out commands flush buffered diagnostics before exit.
        const string HeadTailPerl =
            "$| = 1; binmode STDIN; binmode STDOUT; " +
            "my $lim = shift @ARGV; my $half = int($lim / 2); " +
            "my ($head, $tail, $buf, $trunc, $flushed) = ('', '', '', 0, 0); " +
            "my $flush = sub { return if $flushed; $flushed = 1; print $head; print \"\\n... [truncated] ...\\n\" if $trunc; print $tail; }; " +
            "$SIG{INT} = $SIG{TERM} = sub { $flush->(); exit 0; }; " +
            "while (read(STDIN, $buf, 4096)) { " +
            "  if (length($head) < $half) { my $n = $half - length($head); $head .= substr($buf, 0, $n); $buf = substr($buf, $n); } " +
            "  if (length($buf)) { $tail .= $buf; if (length($tail) > $half) { $trunc = 1; $tail = substr($tail, -$half); } } " +
            "} " +
            "$flush->();";
        string filterEncoded = Convert.ToBase64String(Encoding.UTF8.GetBytes(HeadTailPerl));

        const string InnerExec =
            "bash --noprofile --norc -c '" +
            "[ -f /tmp/.fh_env ] && [ ! -L /tmp/.fh_env ] && source /tmp/.fh_env 2>/dev/null || true; " +
            "[ -f /tmp/.fh_pwd ] && [ ! -L /tmp/.fh_pwd ] && cd \"$(cat /tmp/.fh_pwd)\" 2>/dev/null || true; " +
            "trap \"pwd > \\\"$__FH_DIR/pwd.tmp\\\" && rm -rf /tmp/.fh_pwd && mv -fT \\\"$__FH_DIR/pwd.tmp\\\" /tmp/.fh_pwd 2>/dev/null || true; " +
            "export -p | grep -Ev \\\"^declare -x (PWD|OLDPWD|SHLVL|_|BASH.*|EUID|UID|PPID|GROUPS|__FH_DIR)=\\\" > \\\"$__FH_DIR/env.tmp\\\" 2>/dev/null && rm -rf /tmp/.fh_env && mv -fT \\\"$__FH_DIR/env.tmp\\\" /tmp/.fh_env 2>/dev/null || true\" EXIT; " +
            "source \"$__FH_DIR/cmd.sh\"'";

        string runnerScript = string.Create(
            CultureInfo.InvariantCulture,
            $"{{ {{ {{ {InnerExec}; echo $? > \"$__FH_DIR/rc\"; }} 2>&1 1>&3 | perl \"$__FH_DIR/cap.pl\" {ContainerStreamCapBytes} >&2; }} 3>&1 | perl \"$__FH_DIR/cap.pl\" {ContainerStreamCapBytes}; }}\n");
        string runnerEncoded = Convert.ToBase64String(Encoding.UTF8.GetBytes(runnerScript));

        // Perform ALL staging inside the GNU timeout-bounded process using a fresh mktemp -d directory so
        // no file operations happen before timeout starts and a prior command cannot pre-plant a FIFO at
        // predictable staging paths. Also enforce a host-side watchdog deadline on executor.RunAsync.
        const string StagedExecScript =
            "__fh_d=\"$(mktemp -d /tmp/.fh.XXXXXX)\" || exit 1; " +
            "trap \"rm -rf \\\"$__fh_d\\\"\" EXIT; " +
            "printf \"%s\" \"$1\" | base64 -d > \"$__fh_d/cmd.sh\" || exit 1; " +
            "printf \"%s\" \"$2\" | base64 -d > \"$__fh_d/cap.pl\" || exit 1; " +
            "printf \"%s\" \"$3\" | base64 -d > \"$__fh_d/run.sh\" || exit 1; " +
            "__FH_DIR=\"$__fh_d\" bash --noprofile --norc \"$__fh_d/run.sh\"; " +
            "exit \"$(cat \"$__fh_d/rc\" 2>/dev/null || echo 1)\"";

        string wrapped =
            string.Create(CultureInfo.InvariantCulture, $"timeout --signal=INT --kill-after=5 {effectiveSeconds} ") +
            $"bash --noprofile --norc -c '{StagedExecScript}' _ '{encoded}' '{filterEncoded}' '{runnerEncoded}'; " +
            "__fh_to=$?; " +
            "if [ \"$__fh_to\" -eq 124 ] || [ \"$__fh_to\" -eq 137 ]; then (exit 124); " +
            "else (exit \"$__fh_to\"); fi";

        using CancellationTokenSource watchdogCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        watchdogCts.CancelAfter(TimeSpan.FromSeconds(effectiveSeconds + 20));
        try
        {
            ShellResult result = await executor.RunAsync(wrapped, watchdogCts.Token).ConfigureAwait(false);
            return result.ExitCode == 124 ? result with { TimedOut = true } : result;
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested && watchdogCts.IsCancellationRequested)
        {
            throw new TimeoutException(
                $"Command exceeded the host-side watchdog limit ({effectiveSeconds + 20}s).");
        }
    }

    private static string FindDockerBinaryPath()
    {
        string binaryName = RuntimeInformation.IsOSPlatform(OSPlatform.Windows) ? "docker.exe" : "docker";
        string? pathEnv = System.Environment.GetEnvironmentVariable("PATH");
        if (!string.IsNullOrEmpty(pathEnv))
        {
            string? found = pathEnv
                .Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
                .Select(segment => Path.Join(segment, binaryName))
                .FirstOrDefault(File.Exists);
            if (found is not null)
            {
                return found;
            }
        }

        string[] fallbacks = RuntimeInformation.IsOSPlatform(OSPlatform.Windows)
            ? [@"C:\Program Files\Docker\Docker\resources\bin\docker.exe"]
            : ["/usr/bin/docker", "/usr/local/bin/docker", "/opt/homebrew/bin/docker"];

        string? fallbackMatch = fallbacks.FirstOrDefault(File.Exists);
        if (fallbackMatch is not null)
        {
            return fallbackMatch;
        }

        throw new FileNotFoundException(
            $"Could not find '{binaryName}' on PATH or standard install locations. Install Docker Desktop / Docker Engine first.");
    }

    private static ContainerUser ResolveContainerUser()
    {
        // On Windows Docker Desktop, bind-mounted host folders are mounted writable inside Linux containers,
        // so ContainerUser.Default (65534:65534) writes cleanly without POSIX UID/GID mapping.
        if (RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
        {
            return ContainerUser.Default;
        }

        string uid = RunIdCommand("-u");
        string gid = RunIdCommand("-g");
        ContainerUser user = new(uid, gid);
        if (user.IsRoot)
        {
            throw new InvalidOperationException(
                "Refusing to launch the sandbox container as root (UID 0). Run this sample as a non-root user.");
        }

        return user;
    }

    private static string RunIdCommand(string flag)
    {
        ProcessStartInfo psi = new()
        {
            FileName = "/usr/bin/id",
            RedirectStandardOutput = true,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        psi.ArgumentList.Add(flag);

        using Process proc = Process.Start(psi)
            ?? throw new InvalidOperationException("Failed to resolve host UID/GID via /usr/bin/id.");
        string output = proc.StandardOutput.ReadToEnd().Trim();
        proc.WaitForExit();
        if (proc.ExitCode != 0 || string.IsNullOrEmpty(output))
        {
            throw new InvalidOperationException($"Failed to resolve host UID/GID via 'id {flag}'.");
        }

        return output;
    }
}
