// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Threading.Channels;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Purview.Models.Jobs;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Moq;

namespace Microsoft.Agents.AI.Purview.UnitTests;

/// <summary>Tests queue admission and draining of background jobs.</summary>
public sealed class ChannelHandlerTests
{
    [Fact]
    public async Task QueueJob_WhenAtCapacity_RejectsOverflowAndDrainsAcceptedJobsAsync()
    {
        // Arrange
        var channel = Channel.CreateBounded<BackgroundJobBase>(1);
        var handler = new ChannelHandler(new PurviewSettings("TestApp") { PendingBackgroundJobLimit = 1 }, NullLogger.Instance, channel);
        TaskCompletionSource<bool> releaseReader = new(TaskCreationOptions.RunContinuationsAsynchronously);
        List<BackgroundJobBase> processed = [];
        handler.AddRunner(async queue =>
        {
            await releaseReader.Task;
            await foreach (var job in queue.Reader.ReadAllAsync())
            {
                processed.Add(job);
            }
        });
        var accepted = new TestJob();
        var overflow = new TestJob();

        // Act
        try
        {
            handler.QueueJob(accepted);
            Assert.Throws<PurviewJobLimitExceededException>(() => handler.QueueJob(overflow));
        }
        finally
        {
            releaseReader.SetResult(true);
            Task shutdown = handler.StopAndWaitForCompletionAsync();
            Assert.Same(shutdown, await Task.WhenAny(shutdown, Task.Delay(TimeSpan.FromSeconds(10), TestContext.Current.CancellationToken)));
            await shutdown;
        }

        // Assert
        Assert.Same(accepted, Assert.Single(processed));
        var closed = Assert.Throws<PurviewJobException>(() => handler.QueueJob(overflow));
        Assert.Contains("closed", closed.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void QueueJob_WithoutConsumers_RejectsInvalidAndUnserviceableJobs()
    {
        // Arrange
        var channel = Channel.CreateBounded<BackgroundJobBase>(1);
        var handler = new ChannelHandler(new PurviewSettings("TestApp"), NullLogger.Instance, channel);

        // Act
        var invalid = Assert.Throws<PurviewJobException>(() => handler.QueueJob(null!));
        var unserviceable = Assert.Throws<PurviewJobException>(() => handler.QueueJob(new TestJob()));

        // Assert
        Assert.Contains("null job", invalid.Message, StringComparison.Ordinal);
        Assert.Contains("No listeners", unserviceable.Message, StringComparison.Ordinal);
        Assert.False(channel.Reader.TryRead(out _));
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void QueueJob_WhenIgnoringAdmissionFailure_LogsOnlyWhenErrorLoggingIsEnabled(bool logErrors)
    {
        // Arrange
        var logger = new Mock<ILogger>();
        logger.Setup(x => x.IsEnabled(LogLevel.Error)).Returns(logErrors);
        var channel = Channel.CreateBounded<BackgroundJobBase>(1);
        var handler = new ChannelHandler(new PurviewSettings("TestApp") { IgnoreExceptions = true }, logger.Object, channel);

        // Act
        handler.QueueJob(new TestJob());

        // Assert
        Assert.False(channel.Reader.TryRead(out _));
        logger.Verify(x => x.Log(
            LogLevel.Error,
            It.IsAny<EventId>(),
            It.Is<It.IsAnyType>((state, _) => state.ToString()!.Contains("No listeners", StringComparison.Ordinal)),
            It.IsAny<PurviewJobException>(),
            It.IsAny<Func<It.IsAnyType, Exception?, string>>()),
            logErrors ? Times.Once() : Times.Never());
    }

    private sealed class TestJob : BackgroundJobBase;
}
