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
/// Helpers for creating a sandboxed .NET 11 Docker shell and wrapping commands with model-chosen
/// per-call timeouts while preserving working directory and exported environment variables.
/// </summary>
internal static class FreehandShell
{
    /// <summary>Docker image used for all native C# .NET 11 tasks inside the sandbox.</summary>
    public const string DotNetSdkImage = "mcr.microsoft.com/dotnet/sdk:11.0";

    /// <summary>Default per-command timeout in seconds when the model omits <c>timeout_s</c>.</summary>
    public const int DefaultTimeoutSeconds = 600;

    /// <summary>Maximum allowed per-command timeout in seconds.</summary>
    public const int MaxTimeoutSeconds = 3600;

    /// <summary>Per-stream (stdout and stderr) output truncation cap in bytes.</summary>
    public const int OutputLimitBytes = 16_000;

    /// <summary>
    /// Creates a hardened <see cref="DockerShellExecutor"/> configured for offline .NET 11 SDK builds and tests.
    /// </summary>
    /// <param name="hostWorkspace">Host directory mounted at <c>/workspace</c>.</param>
    /// <param name="fixedTimeout">
    /// Optional fixed executor-level timeout. Pass <see langword="null"/> for Freehand (where the bash tool
    /// enforces per-call GNU <c>timeout</c>), or a fixed <see cref="TimeSpan"/> for baseline harness runs.
    /// </param>
    /// <param name="mountReadonly">
    /// When <see langword="true"/>, mounts <paramref name="hostWorkspace"/> read-only (used for external verification).
    /// </param>
    public static DockerShellExecutor CreateDockerExecutor(
        string hostWorkspace,
        TimeSpan? fixedTimeout = null,
        bool mountReadonly = false)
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
                MountReadonly = mountReadonly,
                Network = DockerNetworkMode.None,
                // .NET SDK + Roslyn need more headroom than the 512 MiB / 256 pids defaults.
                MemoryBytes = 2L * 1024 * 1024 * 1024,
                PidsLimit = 512,
                User = ResolveContainerUser(),
                ReadOnlyRoot = true,
                UnsafeExtraRunArgs = ["--cpus", "2"],
                Timeout = fixedTimeout,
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
    /// </summary>
    /// <remarks>
    /// <see cref="DockerShellExecutor.RunAsync"/> uses a construction-time timeout rather than a per-call timeout.
    /// To keep this sample self-contained with no framework changes, each invocation wraps the user script with
    /// GNU <c>timeout</c> inside the container and persists <c>PWD</c> and exported environment variables via
    /// <c>/tmp/.fh_pwd</c> and <c>/tmp/.fh_env</c>.
    /// </remarks>
    public static AIFunction CreateFreehandBashTool(
        DockerShellExecutor executor,
        UsageMeterChatClient meter,
        bool verboseConsole = true)
    {
        return AIFunctionFactory.Create(
            async (
                [Description("The bash command or script to run inside /workspace.")] string command,
                [Description("Optional timeout in seconds for this command (1 to 3600). Default: 600.")] double? timeout_s = null,
                CancellationToken cancellationToken = default) =>
            {
                if (verboseConsole)
                {
                    string timeoutTag = timeout_s.HasValue
                        ? string.Create(CultureInfo.InvariantCulture, $"   (timeout {timeout_s.Value:0.#}s)")
                        : string.Empty;
                    Console.WriteLine($"\n$ {command}{timeoutTag}");
                }

                ShellResult result = await RunWithPerCallTimeoutAsync(
                    executor,
                    command,
                    timeout_s,
                    DefaultTimeoutSeconds,
                    cancellationToken).ConfigureAwait(false);

                string output = result.FormatForModel();
                if (verboseConsole)
                {
                    string preview = output.Length > 500 ? output[..500] + "..." : output;
                    Console.WriteLine(preview);
                }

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
    /// while preserving working directory and exported variables across calls.
    /// </summary>
    public static async Task<ShellResult> RunWithPerCallTimeoutAsync(
        DockerShellExecutor executor,
        string command,
        double? timeoutSeconds,
        int defaultTimeoutSeconds,
        CancellationToken cancellationToken)
    {
        int effectiveSeconds = timeoutSeconds.HasValue
            ? Math.Clamp((int)Math.Ceiling(timeoutSeconds.Value), 1, MaxTimeoutSeconds)
            : defaultTimeoutSeconds;

        // Base64-encode the command so arbitrary quotes, newlines, heredocs, and C# code pass verbatim.
        string encoded = Convert.ToBase64String(Encoding.UTF8.GetBytes(command));

        string wrapped =
            $"printf '%s' '{encoded}' | base64 -d > /tmp/.fh_cmd.sh && " +
            string.Create(CultureInfo.InvariantCulture, $"timeout --signal=INT --kill-after=5 {effectiveSeconds} ") +
            "bash --noprofile --norc -c '" +
            "[ -f /tmp/.fh_env ] && source /tmp/.fh_env 2>/dev/null || true; " +
            "[ -f /tmp/.fh_pwd ] && cd \"$(cat /tmp/.fh_pwd)\" 2>/dev/null || true; " +
            "trap \"pwd > /tmp/.fh_pwd; export -p | grep -Ev \\\"^declare -x (PWD|OLDPWD|SHLVL|_|BASH.*|EUID|UID|PPID|GROUPS)=\\\" > /tmp/.fh_env 2>/dev/null || true\" EXIT; " +
            "source /tmp/.fh_cmd.sh'";

        ShellResult result = await executor.RunAsync(wrapped, cancellationToken).ConfigureAwait(false);
        return result.ExitCode == 124 ? result with { TimedOut = true } : result;
    }

    /// <summary>
    /// Resolves a fully qualified path to the Docker executable as required by <see cref="DockerShellExecutor"/>.
    /// </summary>
    public static string FindDockerBinaryPath()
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

        foreach (string fallback in fallbacks)
        {
            if (File.Exists(fallback))
            {
                return fallback;
            }
        }

        throw new FileNotFoundException(
            $"Could not find '{binaryName}' on PATH or standard install locations. Install Docker Desktop / Docker Engine first.");
    }

    /// <summary>
    /// Verifies that the container owned by <paramref name="executor"/> has stopped and been removed,
    /// attempting a forced removal if still present and throwing if shutdown cannot be confirmed.
    /// </summary>
    public static async Task EnsureContainerStoppedAsync(DockerShellExecutor executor, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(executor);
        string dockerBinary = executor.DockerBinaryPath;
        string containerName = executor.ContainerName;

        // First check if the container is already gone (expected after DockerShellExecutor.DisposeAsync).
        if (!await ContainerExistsAsync(dockerBinary, containerName, cancellationToken).ConfigureAwait(false))
        {
            return;
        }

        // Best-effort forced removal if best-effort teardown in DockerShellExecutor did not complete.
        _ = await RunDockerHelperAsync(dockerBinary, ["rm", "-f", containerName], cancellationToken).ConfigureAwait(false);

        if (await ContainerExistsAsync(dockerBinary, containerName, cancellationToken).ConfigureAwait(false))
        {
            throw new InvalidOperationException(
                $"Sandbox container '{containerName}' is still present after teardown; refusing to run host-side verification.");
        }
    }

    private static async Task<bool> ContainerExistsAsync(string dockerBinary, string containerName, CancellationToken cancellationToken)
    {
        var (exitCode, stdout) = await RunDockerHelperAsync(
            dockerBinary,
            ["inspect", "-f", "{{.State.Running}}", containerName],
            cancellationToken).ConfigureAwait(false);
        return exitCode == 0 && !string.IsNullOrWhiteSpace(stdout);
    }

    private static async Task<(int ExitCode, string Stdout)> RunDockerHelperAsync(
        string dockerBinary,
        string[] args,
        CancellationToken cancellationToken)
    {
        ProcessStartInfo psi = new()
        {
            FileName = dockerBinary,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        foreach (string arg in args)
        {
            psi.ArgumentList.Add(arg);
        }

        using Process proc = Process.Start(psi)
            ?? throw new IOException($"Failed to start '{dockerBinary}'.");
        using CancellationTokenSource timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeoutCts.CancelAfter(TimeSpan.FromSeconds(15));
        Task<string> stdoutTask = proc.StandardOutput.ReadToEndAsync(timeoutCts.Token);
        Task<string> stderrTask = proc.StandardError.ReadToEndAsync(timeoutCts.Token);
        await proc.WaitForExitAsync(timeoutCts.Token).ConfigureAwait(false);
        string stdout = await stdoutTask.ConfigureAwait(false);
        _ = await stderrTask.ConfigureAwait(false);
        return (proc.ExitCode, stdout);
    }

    /// <summary>
    /// Selects a non-root container user that can write to the bind-mounted workspace on both Windows and POSIX hosts.
    /// </summary>
    public static ContainerUser ResolveContainerUser()
    {
        // On Windows Docker Desktop, bind-mounted host folders are mounted world-writable (0777) inside Linux
        // containers, so ContainerUser.Default (65534:65534) writes cleanly without POSIX UID/GID mapping.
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
