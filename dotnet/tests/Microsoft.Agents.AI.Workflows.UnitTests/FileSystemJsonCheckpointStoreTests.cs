// Copyright (c) Microsoft. All rights reserved.

using System;
using System.IO;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Checkpointing;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

internal sealed class TempDirectory : IDisposable
{
    public DirectoryInfo DirectoryInfo { get; }

    public TempDirectory()
    {
        string tempDirPath = Path.Combine(Path.GetTempPath(), Guid.NewGuid().ToString());
        this.DirectoryInfo = Directory.CreateDirectory(tempDirPath);
    }

    public void Dispose()
    {
        this.DisposeInternal();
        GC.SuppressFinalize(this);
    }

    private void DisposeInternal()
    {
        if (this.DirectoryInfo.Exists)
        {
            try
            {
                // Best efforts
                this.DirectoryInfo.Delete(recursive: true);
            }
            catch { }
        }
    }

    ~TempDirectory()
    {
        // Best efforts
        this.DisposeInternal();
    }

    public static implicit operator DirectoryInfo(TempDirectory tempDirectory) => tempDirectory.DirectoryInfo;

    public string FullName => this.DirectoryInfo.FullName;

    public bool IsParentOf(FileInfo candidate)
    {
        if (candidate.Directory is null)
        {
            return false;
        }

        if (candidate.Directory.FullName == this.DirectoryInfo.FullName)
        {
            return true;
        }

        return this.IsParentOf(candidate.Directory);
    }

    public bool IsParentOf(DirectoryInfo candidate)
    {
        while (candidate.Parent is not null)
        {
            if (candidate.Parent.FullName == this.DirectoryInfo.FullName)
            {
                return true;
            }

            candidate = candidate.Parent;
        }

        return false;
    }
}
public sealed class FileSystemJsonCheckpointStoreTests
{
    public static JsonElement TestData => JsonSerializer.SerializeToElement(new { test = "data" });

    /// <summary>A new store creates its directory and releases its exclusive index lock on disposal.</summary>
    [Fact]
    public async Task Store_CreatesDirectoryAndAllowsReopeningAfterDisposeAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        DirectoryInfo checkpointDirectory = new($"{tempDirectory.FullName}{Path.DirectorySeparatorChar}checkpoints");
        Assert.False(checkpointDirectory.Exists);
        const string SessionId = "durable-session";

        // Act
        CheckpointInfo checkpoint;
        using (var store = new FileSystemJsonCheckpointStore(checkpointDirectory))
        {
            var conflict = Assert.Throws<InvalidOperationException>(() =>
            {
                using var overlapping = new FileSystemJsonCheckpointStore(checkpointDirectory);
            });
            Assert.Contains("already in use", conflict.Message, StringComparison.Ordinal);
            checkpoint = await store.CreateCheckpointAsync(SessionId, TestData);
        }

        using var reopened = new FileSystemJsonCheckpointStore(checkpointDirectory);
        var saved = await reopened.RetrieveCheckpointAsync(SessionId, checkpoint);

        // Assert
        Assert.Equal("data", saved.GetProperty("test").GetString());
    }

    /// <summary>Closing a checkpoint store prevents further writes through the old instance.</summary>
    [Fact]
    public async Task CreateCheckpointAsync_AfterDispose_RejectsWriteAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        using var store = new FileSystemJsonCheckpointStore(tempDirectory);
        store.Dispose();

        // Act and Assert
        await Assert.ThrowsAsync<ObjectDisposedException>(async () => await store.CreateCheckpointAsync("closed", TestData));
    }

    [Fact]
    public async Task CreateCheckpointAsync_ShouldPersistIndexToDiskBeforeDisposeAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        using FileSystemJsonCheckpointStore? store = new(tempDirectory);

        string runId = Guid.NewGuid().ToString("N");

        // Act
        CheckpointInfo checkpoint = await store.CreateCheckpointAsync(runId, TestData);

        // Assert - Check the file size before disposing to verify data was flushed to disk
        // The index.jsonl file is held exclusively by the store, so we check via FileInfo
        string indexPath = Path.Combine(tempDirectory.FullName, "index.jsonl");
        FileInfo indexFile = new(indexPath);
        indexFile.Refresh();
        long fileSizeBeforeDispose = indexFile.Length;

        // Data should already be on disk (file size > 0) before we dispose
        Assert.True(fileSizeBeforeDispose > 0);

        // Dispose to release file lock before final verification
        store.Dispose();

        string[] lines = File.ReadAllLines(indexPath);
        Assert.Single(lines);
        Assert.Contains(checkpoint.CheckpointId, lines[0]);
    }

    private async ValueTask Run_EscapeRootFolderTestAsync(string escapingPath)
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        using FileSystemJsonCheckpointStore store = new(tempDirectory);

        string naivePath = Path.Combine(tempDirectory.DirectoryInfo.FullName, escapingPath);

        // Check that the naive path is actually outside the temp directory to validate the test is meaningful
        FileInfo naiveCheckpointFile = new(naivePath);
        Assert.False(tempDirectory.IsParentOf(naiveCheckpointFile));

        // Act
        CheckpointInfo checkpointInfo = await store.CreateCheckpointAsync(escapingPath, TestData);

        // Assert
        string naivePathWithCheckpointId = Path.Combine(tempDirectory.DirectoryInfo.FullName, $"{escapingPath}_{checkpointInfo.CheckpointId}.json");
        Assert.False(new FileInfo(naivePathWithCheckpointId).Exists);

        string actualFileName = store.GetFileNameForCheckpoint(escapingPath, checkpointInfo);
        string actualFilePath = Path.Combine(tempDirectory.DirectoryInfo.FullName, actualFileName);
        FileInfo actualFile = new(actualFilePath);

        Assert.True(tempDirectory.IsParentOf(actualFile));
        Assert.True(actualFile.Exists);
    }

    [Fact]
    public async Task CreateCheckpointAsync_ShouldNotEscapeRootFolderAsync()
    {
        // The SessionId is used as part of the file name, but if it contains path characters such as /.. it can escape the root folder.
        // Testing that such characters are escaped properly to prevent directory traversal attacks, etc.

        await this.Run_EscapeRootFolderTestAsync("../valid_suffix");

#if !NETFRAMEWORK
        if (OperatingSystem.IsWindows())
        {
            // Windows allows both \ and / as path separators, so we test both
            await this.Run_EscapeRootFolderTestAsync("..\\valid_suffix");
        }
#else
        // .NET Framework is always on Windows
        await this.Run_EscapeRootFolderTestAsync("..\\valid_suffix");
#endif
    }

    [Fact]
    public async Task RetrieveIndexAsync_ShouldNotReturnDuplicates_WhenIndexContainsDuplicateEntriesAsync()
    {
        // Arrange: create a checkpoint, then simulate a duplicated index entry on disk (the same CheckpointInfo
        // written a second time). This captures the reviewer's question of whether duplicate index entries can
        // surface as duplicate checkpoints; the load path guards each add with the membership set, so they cannot.
        using TempDirectory tempDirectory = new();
        string sessionId = Guid.NewGuid().ToString("N");
        CheckpointInfo checkpoint;
        string fileName;

        using (FileSystemJsonCheckpointStore store = new(tempDirectory))
        {
            checkpoint = await store.CreateCheckpointAsync(sessionId, TestData);
            fileName = store.GetFileNameForCheckpoint(sessionId, checkpoint);
        }

        // Append a second, identical index line for the same checkpoint.
        string indexPath = Path.Combine(tempDirectory.FullName, "index.jsonl");
        string duplicateEntry = JsonSerializer.Serialize(new CheckpointFileIndexEntry(checkpoint, fileName));
        File.AppendAllText(indexPath, duplicateEntry + Environment.NewLine);

        // Act: reopen so the store reloads the now-duplicated index from disk.
        using FileSystemJsonCheckpointStore reopenedStore = new(tempDirectory);
        CheckpointInfo[] index = (await reopenedStore.RetrieveIndexAsync(sessionId)).ToArray();

        // Assert: the load path dedupes, so the checkpoint appears exactly once.
        Assert.Equal(checkpoint, Assert.Single(index));
    }

    [Fact]
    public async Task RetrieveIndexAsync_ShouldReturnDistinctCheckpointsInCommitOrderAsync()
    {
        // Arrange: several checkpoints for one session must each appear exactly once, in commit order.
        using TempDirectory tempDirectory = new();
        using FileSystemJsonCheckpointStore store = new(tempDirectory);
        string sessionId = Guid.NewGuid().ToString("N");

        CheckpointInfo first = await store.CreateCheckpointAsync(sessionId, TestData);
        CheckpointInfo second = await store.CreateCheckpointAsync(sessionId, TestData);
        CheckpointInfo third = await store.CreateCheckpointAsync(sessionId, TestData);

        // Act
        CheckpointInfo[] index = (await store.RetrieveIndexAsync(sessionId)).ToArray();

        // Assert: no duplicates, and commit order preserved.
        Assert.Equal(index.Length, index.Distinct().Count());
        Assert.Equal([first, second, third], index);
    }

    private const string InvalidPathCharsWin32 = "\\/:*?\"<>|";
    private const string InvalidPathCharsUnix = "/";
    private const string InvalidPathCharsMacOS = "/:";

    [Theory]
    [InlineData(InvalidPathCharsWin32)]
    [InlineData(InvalidPathCharsUnix)]
    [InlineData(InvalidPathCharsMacOS)]
    public async Task CreateCheckpointAsync_EscapesInvalidCharsAsync(string invalidChars)
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        using FileSystemJsonCheckpointStore store = new(tempDirectory);

        string runId = $"prefix_{invalidChars}_suffix";

        async Task createCheckpointActionAsync() => await store.CreateCheckpointAsync(runId, TestData);
        Assert.Null(await Record.ExceptionAsync(createCheckpointActionAsync));
    }

    [Fact]
    public async Task RetrieveCheckpointAsync_ShouldReturnPersistedDataAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        using FileSystemJsonCheckpointStore store = new(tempDirectory);

        string sessionId = Guid.NewGuid().ToString("N");
        JsonElement originalData = JsonSerializer.SerializeToElement(new { name = "test", value = 42 });

        // Act
        CheckpointInfo checkpoint = await store.CreateCheckpointAsync(sessionId, originalData);
        JsonElement retrieved = await store.RetrieveCheckpointAsync(sessionId, checkpoint);

        // Assert
        Assert.Equal("test", retrieved.GetProperty("name").GetString());
        Assert.Equal(42, retrieved.GetProperty("value").GetInt32());
    }

    [Fact]
    public async Task RetrieveIndexAsync_ShouldOnlyReturnCheckpointsForRequestedSessionAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        string firstSessionId = Guid.NewGuid().ToString("N");
        string secondSessionId = Guid.NewGuid().ToString("N");
        CheckpointInfo firstCheckpoint;
        CheckpointInfo secondCheckpoint;

        using (FileSystemJsonCheckpointStore store = new(tempDirectory))
        {
            firstCheckpoint = await store.CreateCheckpointAsync(firstSessionId, TestData);
            secondCheckpoint = await store.CreateCheckpointAsync(secondSessionId, TestData);

            // Act
            CheckpointInfo[] firstSessionIndex = (await store.RetrieveIndexAsync(firstSessionId)).ToArray();

            // Assert
            Assert.Equal(firstCheckpoint, Assert.Single(firstSessionIndex));
            Assert.DoesNotContain(secondCheckpoint, firstSessionIndex);
        }

        using (FileSystemJsonCheckpointStore reopenedStore = new(tempDirectory))
        {
            CheckpointInfo[] secondSessionIndex = (await reopenedStore.RetrieveIndexAsync(secondSessionId)).ToArray();

            Assert.Equal(secondCheckpoint, Assert.Single(secondSessionIndex));
            Assert.DoesNotContain(firstCheckpoint, secondSessionIndex);
        }
    }

    [Fact]
    public async Task RetrieveIndexAsync_ShouldFilterByParentCheckpointAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        string sessionId = Guid.NewGuid().ToString("N");
        CheckpointInfo parentCheckpoint;
        CheckpointInfo childCheckpoint;
        CheckpointInfo unrelatedCheckpoint;

        using (FileSystemJsonCheckpointStore store = new(tempDirectory))
        {
            parentCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData);
            childCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData, parentCheckpoint);
            unrelatedCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData);

            // Act
            CheckpointInfo[] childIndex = (await store.RetrieveIndexAsync(sessionId, parentCheckpoint)).ToArray();

            // Assert
            Assert.Equal(childCheckpoint, Assert.Single(childIndex));
            Assert.DoesNotContain(parentCheckpoint, childIndex);
            Assert.DoesNotContain(unrelatedCheckpoint, childIndex);
        }

        using (FileSystemJsonCheckpointStore reopenedStore = new(tempDirectory))
        {
            CheckpointInfo[] childIndex = (await reopenedStore.RetrieveIndexAsync(sessionId, parentCheckpoint)).ToArray();

            Assert.Equal(childCheckpoint, Assert.Single(childIndex));
            Assert.DoesNotContain(parentCheckpoint, childIndex);
            Assert.DoesNotContain(unrelatedCheckpoint, childIndex);
        }
    }

    [Fact]
    public async Task RetrieveIndexAsync_ShouldKeepLegacyEntriesDiscoverableWithParentFilterAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        string sessionId = Guid.NewGuid().ToString("N");
        CheckpointInfo parentCheckpoint;
        CheckpointInfo childCheckpoint;
        string childFileName;

        using (FileSystemJsonCheckpointStore store = new(tempDirectory))
        {
            parentCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData);
            childCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData, parentCheckpoint);
            childFileName = store.GetFileNameForCheckpoint(sessionId, childCheckpoint);
        }

        string indexPath = Path.Combine(tempDirectory.FullName, "index.jsonl");
        string legacyEntry = JsonSerializer.Serialize(new CheckpointFileIndexEntry(childCheckpoint, childFileName));
        File.WriteAllText(indexPath, legacyEntry + Environment.NewLine);

        // Act
        using FileSystemJsonCheckpointStore reopenedStore = new(tempDirectory);
        CheckpointInfo[] childIndex = (await reopenedStore.RetrieveIndexAsync(sessionId, parentCheckpoint)).ToArray();

        // Assert
        Assert.Equal(childCheckpoint, Assert.Single(childIndex));
    }

    [Fact]
    public async Task RetrieveIndexAsync_ShouldKeepLegacyChildDiscoverableWithUnrelatedParentFilterAsync()
    {
        // Arrange
        using TempDirectory tempDirectory = new();
        string sessionId = Guid.NewGuid().ToString("N");
        CheckpointInfo parentCheckpoint;
        CheckpointInfo childCheckpoint;
        CheckpointInfo unrelatedCheckpoint;
        string childFileName;

        using (FileSystemJsonCheckpointStore store = new(tempDirectory))
        {
            parentCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData);
            childCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData, parentCheckpoint);
            unrelatedCheckpoint = await store.CreateCheckpointAsync(sessionId, TestData);
            childFileName = store.GetFileNameForCheckpoint(sessionId, childCheckpoint);
        }

        string indexPath = Path.Combine(tempDirectory.FullName, "index.jsonl");
        string legacyEntry = JsonSerializer.Serialize(new CheckpointFileIndexEntry(childCheckpoint, childFileName));
        File.WriteAllText(indexPath, legacyEntry + Environment.NewLine);

        // Act
        using FileSystemJsonCheckpointStore reopenedStore = new(tempDirectory);
        CheckpointInfo[] childIndex = (await reopenedStore.RetrieveIndexAsync(sessionId, unrelatedCheckpoint)).ToArray();

        // Assert
        Assert.Equal(childCheckpoint, Assert.Single(childIndex));
    }
}
