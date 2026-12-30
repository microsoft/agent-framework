// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Buffers.Binary;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.Logging;

namespace Microsoft.Agents.AI.Monty.Internal;

/// <summary>One child process with length-prefixed stdin/stdout. Only bridge frames carry a tag.</summary>
internal sealed class MontyProcess : IAsyncDisposable
{
    private readonly Process _process;
    private readonly Task _drainStderr;
    private readonly int _maxFrameBytes;
    private readonly ILogger _logger;
    private readonly byte[] _header = new byte[sizeof(uint) + 1];

    public MontyProcess(string path, MontyCodeActProviderOptions options, ILogger logger, string? argument = null, bool privateTemp = false)
    {
        this._maxFrameBytes = options.MaxProtocolFrameBytes;
        this._logger = logger;
        var startInfo = new ProcessStartInfo
        {
            FileName = path,
            UseShellExecute = false,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true,
            WorkingDirectory = options.WorkingDirectory ?? string.Empty,
        };
        if (argument is not null)
        {
            startInfo.ArgumentList.Add(argument);
        }

        ProcessEnvironment.Configure(startInfo, options.WorkerEnvironment);
        if (privateTemp)
        {
            // Rust's TempDir destructors cannot run when the bridge is forcibly terminated.
            this.TempRoot = Directory.CreateTempSubdirectory("monty-");
            startInfo.Environment["TMPDIR"] = this.TempRoot.FullName;
            if (OperatingSystem.IsWindows())
            {
                startInfo.Environment["TEMP"] = startInfo.Environment["TMP"] = this.TempRoot.FullName;
            }
        }
        try
        {
            this._process = Process.Start(startInfo) ?? throw new InvalidOperationException("Failed to start Monty process.");
        }
        catch
        {
            this.DeleteTempRoot();
            throw;
        }
        this.Id = this._process.Id;
        // Native diagnostics are not sandbox stderr. Drain without retaining or logging them.
        this._drainStderr = this._process.StandardError.BaseStream.CopyToAsync(Stream.Null);
    }

    public int Id { get; }

    internal DirectoryInfo? TempRoot { get; }

    public async Task WriteAsync(ReadOnlyMemory<byte> payload, CancellationToken cancellationToken, byte? tag = null)
    {
        int length = checked(payload.Length + (tag.HasValue ? 1 : 0));
        if (length > this._maxFrameBytes)
        {
            throw new InvalidOperationException($"Monty request frame exceeded the {this._maxFrameBytes}-byte limit.");
        }

        BinaryPrimitives.WriteUInt32LittleEndian(this._header, (uint)length);
        this._header[sizeof(uint)] = tag.GetValueOrDefault();
        using var registration = new TerminationRegistration(this, cancellationToken);
        var stream = this._process.StandardInput.BaseStream;
        await stream.WriteAsync(this._header.AsMemory(0, tag.HasValue ? 5 : 4), cancellationToken).ConfigureAwait(false);
        await stream.WriteAsync(payload, cancellationToken).ConfigureAwait(false);
        await stream.FlushAsync(cancellationToken).ConfigureAwait(false);
    }

    public async Task<byte[]> ReadAsync(CancellationToken cancellationToken)
    {
        using var registration = new TerminationRegistration(this, cancellationToken);
        var stream = this._process.StandardOutput.BaseStream;
        await stream.ReadExactlyAsync(this._header.AsMemory(0, sizeof(uint)), cancellationToken).ConfigureAwait(false);
        uint length = BinaryPrimitives.ReadUInt32LittleEndian(this._header);
        if (length == 0 || length > this._maxFrameBytes)
        {
            throw new InvalidOperationException("Invalid Monty response frame length.");
        }

        var payload = new byte[length];
        await stream.ReadExactlyAsync(payload, cancellationToken).ConfigureAwait(false);
        return payload;
    }

    public async Task WaitForExitAsync(CancellationToken cancellationToken)
    {
        await this._process.WaitForExitAsync(cancellationToken).ConfigureAwait(false);
        if (this._process.ExitCode != 0)
        {
            throw new InvalidOperationException($"Monty process exited with code {this._process.ExitCode}.");
        }
    }

    public async ValueTask DisposeAsync()
    {
        bool exited = false;
        try
        {
            using var stdout = this._process.StandardOutput;
            using var stderr = this._process.StandardError;
            try
            {
                this._process.StandardInput.Dispose();
                await this._process.WaitForExitAsync().WaitAsync(TimeSpan.FromMilliseconds(100)).ConfigureAwait(false);
            }
            catch (Exception ex) when (ex is TimeoutException or IOException)
            {
                this.Terminate();
                await this._process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(1)).ConfigureAwait(false);
            }
            exited = true;
            await this._drainStderr.WaitAsync(TimeSpan.FromSeconds(1)).ConfigureAwait(false);
        }
        catch (Exception ex) when (ex is InvalidOperationException or Win32Exception or IOException or TimeoutException)
        {
            this._logger.ProcessCleanupFailed(this.Id, ex.GetType().Name);
        }
        finally
        {
            this._process.Dispose();
            if (exited)
            {
                this.DeleteTempRoot();
            }
        }
    }

    private void DeleteTempRoot()
    {
        try
        {
            this.TempRoot?.Delete(recursive: true);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            this._logger.ProcessCleanupFailed(this.Id, ex.GetType().Name);
        }
    }

    private void Terminate()
    {
        try
        {
            if (!this._process.HasExited)
            {
                this._process.Kill(entireProcessTree: true);
            }
        }
        catch (Exception ex) when (ex is InvalidOperationException or Win32Exception)
        {
            this._logger.ProcessCleanupFailed(this.Id, ex.GetType().Name);
        }
    }

    // Some redirected pipes do not interrupt an in-progress read/write on cancellation.
    internal readonly struct TerminationRegistration(MontyProcess process, CancellationToken token) : IDisposable
    {
        private readonly CancellationTokenRegistration _registration =
            token.UnsafeRegister(static state => ((MontyProcess)state!).Terminate(), process);

        public void Dispose()
        {
            if (!this._registration.Unregister())
            {
                // Wait for the callback if it is already running.
                this._registration.Dispose();
            }
            else if (token.IsCancellationRequested)
            {
                // The pipe completed cancellation before our callback ran, and we just removed it.
                process.Terminate();
            }
        }
    }
}
