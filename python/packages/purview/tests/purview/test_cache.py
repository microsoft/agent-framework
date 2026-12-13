# Copyright (c) Microsoft. All rights reserved.

"""Tests for Purview cache provider."""

import asyncio
from unittest.mock import patch

from agent_framework_purview._cache import (
    InMemoryCacheProvider,
    create_protection_scopes_cache_key,
)
from agent_framework_purview._exceptions import PurviewPaymentRequiredError
from agent_framework_purview._models import PolicyLocation, ProtectionScopesRequest


class TestInMemoryCacheProvider:
    """Test InMemoryCacheProvider functionality."""

    async def test_cache_set_and_get(self) -> None:
        """Test basic set and get operations."""
        cache = InMemoryCacheProvider()

        await cache.set("key1", "value1")
        result = await cache.get("key1")

        assert result == "value1"

    async def test_cache_get_nonexistent_key(self) -> None:
        """Test get returns None for non-existent key."""
        cache = InMemoryCacheProvider()

        result = await cache.get("nonexistent")

        assert result is None

    async def test_cache_expiration(self) -> None:
        """Test that cached values expire after TTL."""
        cache = InMemoryCacheProvider(default_ttl_seconds=1)

        await cache.set("key1", "value1")
        result = await cache.get("key1")
        assert result == "value1"

        await asyncio.sleep(1.1)
        result = await cache.get("key1")
        assert result is None

    async def test_cache_custom_ttl(self) -> None:
        """Test that custom TTL overrides default."""
        cache = InMemoryCacheProvider(default_ttl_seconds=10)

        await cache.set("key1", "value1", ttl_seconds=1)
        result = await cache.get("key1")
        assert result == "value1"

        await asyncio.sleep(1.1)
        result = await cache.get("key1")
        assert result is None

    async def test_cache_update_existing_key(self) -> None:
        """Test updating an existing cache entry."""
        cache = InMemoryCacheProvider()

        await cache.set("key1", "value1")
        await cache.set("key1", "value2")
        result = await cache.get("key1")

        assert result == "value2"

    async def test_cache_remove(self) -> None:
        """Test removing a cache entry."""
        cache = InMemoryCacheProvider()

        await cache.set("key1", "value1")
        await cache.remove("key1")
        result = await cache.get("key1")

        assert result is None

    async def test_cache_remove_nonexistent_key(self) -> None:
        """Test removing non-existent key does not raise error."""
        cache = InMemoryCacheProvider()

        await cache.remove("nonexistent")

    async def test_cache_size_limit_eviction(self) -> None:
        """Test that cache evicts old entries when size limit is reached."""
        cache = InMemoryCacheProvider(max_size_bytes=200)

        await cache.set("key1", "a" * 50)
        await cache.set("key2", "b" * 50)
        await cache.set("key3", "c" * 50)

        await cache.set("key4", "d" * 100)

        result1 = await cache.get("key1")
        assert result1 is None

    async def test_cache_oversized_entry_preserves_other_entries(self) -> None:
        """Skip a value exceeding the total capacity while retaining cached peers."""
        cache = InMemoryCacheProvider(max_size_bytes=20)
        await cache.set("existing", "value")

        await cache.set("oversized", "x" * 20)

        assert await cache.get("oversized") is None
        assert await cache.get("existing") == "value"
        assert cache._current_size_bytes == 7

    async def test_cache_oversized_replacement_invalidates_previous_value(self) -> None:
        """Remove the superseded value when its replacement exceeds capacity."""
        cache = InMemoryCacheProvider(max_size_bytes=20)
        await cache.set("updated", "old", ttl_seconds=10)
        await cache.set("other", "peer", ttl_seconds=20)

        await cache.set("updated", "x" * 20)

        assert await cache.get("updated") is None
        assert await cache.get("other") == "peer"
        assert cache._current_size_bytes == 6

        await cache.set("next", "n" * 12)
        assert await cache.get("next") == "n" * 12
        assert await cache.get("other") == "peer"
        assert cache._current_size_bytes == 20

    async def test_oversized_writes_compact_stale_expirations(self) -> None:
        """Keep expiry tracking bounded while a long-lived value stays cached."""
        cache = InMemoryCacheProvider(max_size_bytes=20)
        await cache.set("peer", "live")

        for _ in range(100):
            await cache.set("expired", "old", ttl_seconds=-1)
            assert await cache.get("expired") is None
            await cache.set("updated", "old")
            await cache.set("updated", "x" * 20)

        assert len(cache._expiry_heap) <= 2
        assert await cache.get("peer") == "live"
        assert cache._current_size_bytes == 6

        await cache.set("full", "x" * 18)
        assert await cache.get("peer") is None
        assert await cache.get("full") == "x" * 18
        assert cache._current_size_bytes == 20

    async def test_expiry_tracking_after_eviction_and_oversized_writes(self) -> None:
        """Clean up stale records after bulk eviction and expire unread values on rejected writes."""
        cache = InMemoryCacheProvider(max_size_bytes=20)
        await cache.set("peer", "old", ttl_seconds=10)
        for key in ("a", "b"):
            await cache.set(key, "old", ttl_seconds=60)
        for key in ("a", "b"):
            await cache.set(key, "new", ttl_seconds=10)

        await cache.set("full", "x" * 18, ttl_seconds=-1)
        assert len(cache._expiry_heap) <= 2
        await cache.set("oversized", "x" * 20)
        assert not cache._expiry_heap
        assert cache._current_size_bytes == 0

    async def test_payment_errors_expire_independently_of_responses(self) -> None:
        """A tenant error keeps its TTL and leaves the response budget available."""
        cache = InMemoryCacheProvider(max_size_bytes=6)
        with patch("agent_framework_purview._cache.time.time", return_value=100) as clock:
            await cache.set("peer", "live")
            await cache.set("tenant", PurviewPaymentRequiredError("Payment required"), ttl_seconds=5)
            error = await cache.get("tenant")
            assert isinstance(error, PurviewPaymentRequiredError)
            assert str(error) == "Payment required"
            assert await cache.get("tenant") is not error
            clock.return_value = 106
            assert await cache.get("tenant") is None
            assert await cache.get("peer") == "live"

    async def test_payment_error_limit_and_removal(self) -> None:
        """Bound both the tenant count and retained message length."""
        cache = InMemoryCacheProvider(max_size_bytes=1)
        for i in range(129):
            await cache.set(str(i), PurviewPaymentRequiredError("x" * 2048))

        assert await cache.get("0") is None
        error = await cache.get("128")
        assert isinstance(error, PurviewPaymentRequiredError)
        assert len(str(error)) == 1024
        await cache.remove("128")
        assert await cache.get("128") is None

    async def test_cache_entry_filling_capacity_is_cached(self) -> None:
        """Allow a value whose estimated size exactly matches the capacity."""
        cache = InMemoryCacheProvider(max_size_bytes=20)
        await cache.set("existing", "value")

        await cache.set("full", "x" * 18)

        assert await cache.get("full") == "x" * 18
        assert await cache.get("existing") is None
        assert cache._current_size_bytes == 20

    async def test_estimate_size_with_pydantic_model(self) -> None:
        """Test size estimation with Pydantic models."""
        cache = InMemoryCacheProvider()

        location = PolicyLocation(**{"@odata.type": "microsoft.graph.policyLocationApplication", "value": "app-id"})
        request = ProtectionScopesRequest(user_id="user1", tenant_id="tenant1", locations=[location])

        await cache.set("key1", request)
        result = await cache.get("key1")

        assert result == request

    async def test_estimate_size_fallback(self) -> None:
        """Test size estimation fallback for non-serializable objects."""
        cache = InMemoryCacheProvider()

        class CustomObject:
            pass

        obj = CustomObject()
        await cache.set("key1", obj)
        result = await cache.get("key1")

        assert result == obj

    async def test_estimate_size_conservative_fallback_when_all_size_methods_fail(self, monkeypatch) -> None:
        """Test that the cache returns a conservative size estimate when all strategies fail."""
        cache = InMemoryCacheProvider()

        class BadString:
            def __str__(self) -> str:
                raise RuntimeError("boom")

        def raise_getsizeof(_: object) -> int:
            raise RuntimeError("no sizeof")

        monkeypatch.setattr("agent_framework_purview._cache.sys.getsizeof", raise_getsizeof)

        # Arrange/Act
        size = cache._estimate_size(BadString())

        # Assert
        assert size == 1024

    async def test_cache_multiple_updates(self) -> None:
        """Test that updating a key multiple times maintains correct size tracking."""
        cache = InMemoryCacheProvider(max_size_bytes=1000)

        await cache.set("key1", "a" * 100)
        initial_size = cache._current_size_bytes

        await cache.set("key1", "b" * 200)

        assert cache._current_size_bytes != initial_size

    async def test_eviction_with_stale_heap_entries(self) -> None:
        """Test that eviction correctly handles stale heap entries."""
        cache = InMemoryCacheProvider(max_size_bytes=500)

        await cache.set("key1", "a" * 100, ttl_seconds=10)
        await cache.set("key2", "b" * 100, ttl_seconds=10)
        await cache.set("key1", "c" * 100, ttl_seconds=20)

        await cache.set("key3", "d" * 300)

        result = await cache.get("key1")
        assert result is not None

    async def test_growing_entry_at_capacity_maintains_size_and_evicts_other_entry(self) -> None:
        """Test that updating an entry to a larger size at capacity correctly tracks size and evicts."""
        cache = InMemoryCacheProvider(max_size_bytes=20)

        with patch("agent_framework_purview._cache.time.time", return_value=1000.0):
            # JSON string quotes add 2 bytes to string length.
            await cache.set("older", "a" * 6, ttl_seconds=10)  # 8 bytes
            await cache.set("newer", "b" * 6, ttl_seconds=20)  # 8 bytes
            assert cache._current_size_bytes == 16

            # Replace 'older' with 16-byte value. Total needed = 16.
            # 'older' was 8 bytes. If 'older' was not removed from cache before eviction,
            # eviction pops 'older' from heap and subtracts its size again.
            await cache.set("older", "c" * 14, ttl_seconds=30)  # 16 bytes

            assert await cache.get("newer") is None
            assert await cache.get("older") == "c" * 14
            assert cache._current_size_bytes == 16
            assert sum(entry[2] for entry in cache._cache.values()) == 16

            await cache.remove("older")
            assert cache._current_size_bytes == 0


class TestCreateProtectionScopesCacheKey:
    """Test cache key generation for ProtectionScopesRequest."""

    def test_cache_key_deterministic(self) -> None:
        """Test that same request generates same cache key."""
        location = PolicyLocation(**{"@odata.type": "microsoft.graph.policyLocationApplication", "value": "app-id"})
        request1 = ProtectionScopesRequest(user_id="user1", tenant_id="tenant1", locations=[location])
        request2 = ProtectionScopesRequest(user_id="user1", tenant_id="tenant1", locations=[location])

        key1 = create_protection_scopes_cache_key(request1)
        key2 = create_protection_scopes_cache_key(request2)

        assert key1 == key2

    def test_cache_key_different_for_different_requests(self) -> None:
        """Test that different requests generate different cache keys."""
        location1 = PolicyLocation(**{"@odata.type": "microsoft.graph.policyLocationApplication", "value": "app-id1"})
        location2 = PolicyLocation(**{"@odata.type": "microsoft.graph.policyLocationApplication", "value": "app-id2"})
        request1 = ProtectionScopesRequest(user_id="user1", tenant_id="tenant1", locations=[location1])
        request2 = ProtectionScopesRequest(user_id="user1", tenant_id="tenant1", locations=[location2])

        key1 = create_protection_scopes_cache_key(request1)
        key2 = create_protection_scopes_cache_key(request2)

        assert key1 != key2

    def test_cache_key_excludes_correlation_id(self) -> None:
        """Test that correlation_id is excluded from cache key."""
        location = PolicyLocation(**{"@odata.type": "microsoft.graph.policyLocationApplication", "value": "app-id"})
        request1 = ProtectionScopesRequest(
            user_id="user1", tenant_id="tenant1", locations=[location], correlation_id="corr1"
        )
        request2 = ProtectionScopesRequest(
            user_id="user1", tenant_id="tenant1", locations=[location], correlation_id="corr2"
        )

        key1 = create_protection_scopes_cache_key(request1)
        key2 = create_protection_scopes_cache_key(request2)

        assert key1 == key2

    def test_cache_key_format(self) -> None:
        """Test that cache key has expected format."""
        location = PolicyLocation(**{"@odata.type": "microsoft.graph.policyLocationApplication", "value": "app-id"})
        request = ProtectionScopesRequest(user_id="user1", tenant_id="tenant1", locations=[location])

        key = create_protection_scopes_cache_key(request)

        assert key.startswith("purview:protection_scopes:")
        assert len(key) > len("purview:protection_scopes:")
