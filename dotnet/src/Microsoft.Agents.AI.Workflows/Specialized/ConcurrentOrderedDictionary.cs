// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Linq;

namespace Microsoft.Agents.AI.Workflows.Specialized;

/// <summary>
/// Provides synchronized key-based access and insertion-ordered snapshots.
/// </summary>
internal sealed class ConcurrentOrderedDictionary<TKey, TValue>
    where TKey : notnull
{
    private readonly object _syncLock = new();
#if NET9_0_OR_GREATER
    private readonly OrderedDictionary<TKey, TValue> _items = new();
#else
    private readonly Dictionary<TKey, TValue> _items = new();
    private readonly List<TKey> _keys = [];
#endif

    /// <summary>
    /// Initializes an empty dictionary.
    /// </summary>
    public ConcurrentOrderedDictionary()
    {
    }

    /// <summary>
    /// Initializes a dictionary with entries in the supplied order.
    /// </summary>
    public ConcurrentOrderedDictionary(IEnumerable<KeyValuePair<TKey, TValue>> items)
    {
        foreach (KeyValuePair<TKey, TValue> item in items)
        {
            if (!this.TryAdd(item.Key, item.Value))
            {
                throw new ArgumentException("Duplicate keys are not supported.", nameof(items));
            }
        }
    }

    /// <summary>
    /// Gets whether the dictionary contains no entries.
    /// </summary>
    public bool IsEmpty
    {
        get
        {
            lock (this._syncLock)
            {
                return this._items.Count == 0;
            }
        }
    }

    /// <summary>
    /// Checks whether any value satisfies the predicate without creating a snapshot.
    /// </summary>
    public bool Any(Func<TValue, bool> predicate)
    {
        lock (this._syncLock)
        {
            foreach (TValue value in this._items.Values)
            {
                if (predicate(value))
                {
                    return true;
                }
            }

            return false;
        }
    }

    /// <summary>
    /// Removes all entries under the collection lock.
    /// </summary>
    public void Clear()
    {
        lock (this._syncLock)
        {
            this._items.Clear();
#if !NET9_0_OR_GREATER
            this._keys.Clear();
#endif
        }
    }

    /// <summary>
    /// Adds an entry at the end if the key is not already present.
    /// </summary>
    public bool TryAdd(TKey key, TValue value)
    {
        lock (this._syncLock)
        {
#if NET9_0_OR_GREATER
            return this._items.TryAdd(key, value);
#else
            if (this._items.ContainsKey(key))
            {
                return false;
            }

            this._items.Add(key, value);
            this._keys.Add(key);
            return true;
#endif
        }
    }

    /// <summary>
    /// Removes an entry without changing the relative order of the remaining entries.
    /// </summary>
    public bool TryRemove(TKey key, [MaybeNullWhen(false)] out TValue value)
    {
        lock (this._syncLock)
        {
#if NET9_0_OR_GREATER
            return this._items.Remove(key, out value);
#else
            if (!this._items.TryGetValue(key, out value))
            {
                return false;
            }

            this._items.Remove(key);
            this._keys.Remove(key);
            return true;
#endif
        }
    }

    /// <summary>
    /// Gets the value associated with a key.
    /// </summary>
    public bool TryGetValue(TKey key, [MaybeNullWhen(false)] out TValue value)
    {
        lock (this._syncLock)
        {
            return this._items.TryGetValue(key, out value);
        }
    }

    /// <summary>
    /// Updates a matching entry without changing its position.
    /// </summary>
    public bool TryUpdate(TKey key, TValue value, TValue comparisonValue)
    {
        lock (this._syncLock)
        {
            if (!this._items.TryGetValue(key, out TValue? current) ||
                !EqualityComparer<TValue>.Default.Equals(current, comparisonValue))
            {
                return false;
            }

            this._items[key] = value;
            return true;
        }
    }

    /// <summary>
    /// Atomically removes all entries in insertion order if every value satisfies the predicate.
    /// </summary>
    public bool TryDrain(Func<TValue, bool> predicate, out KeyValuePair<TKey, TValue>[] entries)
    {
        lock (this._syncLock)
        {
            if (this._items.Count == 0 || !this._items.Values.All(predicate))
            {
                entries = [];
                return false;
            }

            entries = this.ToArray();
            this.Clear();
            return true;
        }
    }

    /// <summary>
    /// Creates a snapshot of the entries in insertion order under the collection lock.
    /// </summary>
    public KeyValuePair<TKey, TValue>[] ToArray()
    {
        lock (this._syncLock)
        {
#if NET9_0_OR_GREATER
            return this._items.ToArray();
#else
            return this._keys.Select(key => new KeyValuePair<TKey, TValue>(key, this._items[key])).ToArray();
#endif
        }
    }
}
