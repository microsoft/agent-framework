// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Specialized;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class ConcurrentOrderedDictionaryTests
{
    [Fact]
    public void UpdatesAndReinsertionPreserveOrder()
    {
        // Arrange
        ConcurrentOrderedDictionary<string, int> dictionary = new();
        Assert.True(dictionary.TryAdd("first", 1));
        Assert.True(dictionary.TryAdd("second", 2));
        KeyValuePair<string, int>[] original = dictionary.ToArray();

        // Act
        Assert.False(dictionary.TryAdd("first", 3));
        Assert.False(dictionary.TryUpdate("first", 3, 0));
        Assert.True(dictionary.TryUpdate("first", 3, 1));
        Assert.Equal(["first", "second"], dictionary.ToArray().Select(item => item.Key));
        Assert.True(dictionary.TryRemove("first", out int removed));
        Assert.False(dictionary.TryRemove("first", out _));
        Assert.True(dictionary.TryAdd("first", 4));

        // Assert
        Assert.Equal(3, removed);
        Assert.Equal(["second", "first"], dictionary.ToArray().Select(item => item.Key));
        Assert.Equal([2, 4], dictionary.ToArray().Select(item => item.Value));
        Assert.Equal([1, 2], original.Select(item => item.Value));
    }

    [Fact]
    public void DrainWaitsForEveryEntryAndPreservesOrderAfterSerialization()
    {
        // Arrange
        ConcurrentOrderedDictionary<string, bool> dictionary = new();
        Assert.True(dictionary.TryAdd("first", false));
        Assert.True(dictionary.TryAdd("second", false));
        Assert.True(dictionary.TryUpdate("second", true, false));

        // Act
        Assert.False(dictionary.TryDrain(value => value, out var incomplete));
        string json = JsonSerializer.Serialize(dictionary.ToArray());
        KeyValuePair<string, bool>[]? snapshot = JsonSerializer.Deserialize<KeyValuePair<string, bool>[]>(json);
        Assert.NotNull(snapshot);
        ConcurrentOrderedDictionary<string, bool> restored = new(snapshot);
        Assert.True(restored.TryGetValue("second", out bool second));
        Assert.True(restored.TryUpdate("first", true, false));
        Assert.True(restored.TryDrain(value => value, out var completed));

        // Assert
        Assert.Empty(incomplete);
        Assert.True(second);
        Assert.Equal(["first", "second"], completed.Select(item => item.Key));
        Assert.True(restored.IsEmpty);
        Assert.False(restored.TryDrain(_ => true, out _));
        Assert.True(restored.TryAdd("third", true));
        Assert.Equal("third", Assert.Single(restored.ToArray()).Key);
    }

    [Fact]
    public void QueriesReflectUpdatesAndClearAllowsOrderedReuse()
    {
        // Arrange
        ConcurrentOrderedDictionary<string, int> dictionary = new();
        Assert.True(dictionary.TryAdd("first", 1));
        Assert.True(dictionary.TryAdd("second", 2));
        int visited = 0;

        // Act
        Assert.True(dictionary.Any(_ =>
        {
            visited++;
            return true;
        }));
        Assert.True(dictionary.TryUpdate("first", 3, 1));

        // Assert
        Assert.Equal(1, visited);
        Assert.False(dictionary.Any(value => value == 1));

        // Act
        dictionary.Clear();

        // Assert
        Assert.True(dictionary.IsEmpty);
        Assert.False(dictionary.Any(_ => true));
        Assert.True(dictionary.TryAdd("second", 4));
        Assert.True(dictionary.TryAdd("first", 5));
        Assert.Equal(["second", "first"], dictionary.ToArray().Select(item => item.Key));
        Assert.Equal([4, 5], dictionary.ToArray().Select(item => item.Value));
    }

    [Fact]
    public async Task ConcurrentWritesAndSnapshotsKeepKeysAndValuesAlignedAsync()
    {
        // Arrange
        const int WorkerCount = 4;
        const int EntriesPerWorker = 50;
        ConcurrentOrderedDictionary<int, int> dictionary = new();

        // Act
        await Task.WhenAll(Enumerable.Range(0, WorkerCount).Select(worker => Task.Run(() =>
        {
            for (int index = 0; index < EntriesPerWorker; index++)
            {
                int key = (worker * EntriesPerWorker) + index;
                Assert.True(dictionary.TryAdd(key, key));
                Assert.True(dictionary.TryUpdate(key, -key, key));
                Assert.True(dictionary.Any(value => value == -key));
                KeyValuePair<int, int>[] current = dictionary.ToArray();
                Assert.Equal(current.Length, current.Select(item => item.Key).Distinct().Count());
            }
        })));
        KeyValuePair<int, int>[] snapshot = dictionary.ToArray();
        await Task.WhenAll(snapshot.Select(item => Task.Run(() => Assert.True(dictionary.TryRemove(item.Key, out _)))));

        // Assert
        Assert.Equal(WorkerCount * EntriesPerWorker, snapshot.Length);
        Assert.All(snapshot, item => Assert.Equal(-item.Key, item.Value));
        for (int worker = 0; worker < WorkerCount; worker++)
        {
            int first = worker * EntriesPerWorker;
            Assert.Equal(
                Enumerable.Range(first, EntriesPerWorker),
                snapshot.Where(item => item.Key >= first && item.Key < first + EntriesPerWorker).Select(item => item.Key));
        }

        Assert.True(dictionary.IsEmpty);
    }
}
