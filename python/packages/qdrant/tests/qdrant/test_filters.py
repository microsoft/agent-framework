# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from agent_framework import Filter, FilterGroup, VectorStoreCollectionDefinition, VectorStoreField
from agent_framework._vector_filters import validate_filter
from qdrant_client import AsyncQdrantClient, models

from agent_framework_qdrant import QdrantCollection


@pytest.fixture
def collection(definition):
    client = AsyncMock(spec=AsyncQdrantClient)
    client.init_options = {}
    return QdrantCollection(dict, definition=definition, collection_name="test", async_client=client)


def test_group_and_negation_translation(collection):
    expression = FilterGroup(
        "not",
        [
            FilterGroup("or", [Filter("text", "eq", "x' OR true"), Filter("integer", "eq", 2**63 - 1)]),
        ],
    )
    native = collection._prepare_filter(expression)
    assert native is not None
    assert native.model_dump(exclude_none=True) == {
        "must": [
            {
                "must_not": [
                    {
                        "should": [
                            {"key": "body", "match": {"value": "x' OR true"}},
                            {"key": "integer", "match": {"value": 2**63 - 1}},
                        ]
                    }
                ]
            }
        ]
    }


@pytest.mark.parametrize("operator", ["starts_with", "ends_with", "contains_text", "qdrant.text", "redis.tag"])
def test_reject_literal_text_and_unknown_namespaces(collection, operator):
    expression = Filter("text", operator, "literal*_%'")
    validate_filter(expression, field_names=collection.definition.names)
    with pytest.raises(NotImplementedError, match="operator"):
        collection._prepare_filter(expression)


@pytest.mark.parametrize(
    "expression",
    [
        Filter("tags", "eq", ["one"]),
        Filter("tags", "ne", ["one"]),
        Filter("text", "contains", "one"),
        Filter("text", "gt", "a"),
        Filter("tags", "contains_any", [None]),
        Filter("embedding", "exists"),
        Filter("id", "gt", 3),
    ],
)
def test_reject_non_equivalent_operations(collection, expression):
    with pytest.raises(NotImplementedError):
        collection._prepare_filter(expression)


@pytest.mark.parametrize("value", [2**53, -(2**53), float("inf"), True, pytest.param(10**400, id="oversized-int")])
def test_reject_unsafe_numeric_range(collection, value):
    with pytest.raises((TypeError, ValueError)):
        collection._prepare_filter(Filter("integer", "gt", value))


def test_scalar_presence_and_null_do_not_depend_on_values_count(collection):
    # Qdrant 1.19.0 counts a missing key as zero values; 1.19.1 also matches is_null on arrays containing null.
    empty = {"is_empty": {"key": "body"}}
    null = {"must": [{"is_null": {"key": "body"}}, empty]}
    expected = {
        "exists": {"should": [{"must_not": [empty]}, null]},
        "is_null": null,
        "is_not_null": {"must_not": [empty]},
    }
    for operator, condition in expected.items():
        native = collection._prepare_filter(Filter("text", operator))
        assert native is not None
        assert native.model_dump(exclude_none=True) == {"must": [condition]}
    native = collection._prepare_filter(Filter("tags", "is_null"))
    assert native is not None
    assert native.model_dump(exclude_none=True) == {
        "must": [{"must": [{"is_null": {"key": "tags"}}, {"is_empty": {"key": "tags"}}]}]
    }


def test_dict_presence_and_null_do_not_depend_on_values_count():
    # A dict field cannot hold [], so it takes the same is_empty-based path as scalars on Qdrant 1.19+.
    client = AsyncMock(spec=AsyncQdrantClient)
    client.init_options = {}
    collection = QdrantCollection(
        dict,
        definition=VectorStoreCollectionDefinition([
            VectorStoreField("key", name="id", type_="int"),
            VectorStoreField("data", name="meta", type_="dict", storage_name="attributes"),
        ]),
        collection_name="test",
        async_client=client,
    )
    empty = {"is_empty": {"key": "attributes"}}
    null = {"must": [{"is_null": {"key": "attributes"}}, empty]}
    expected = {
        "exists": {"should": [{"must_not": [empty]}, null]},
        "is_null": null,
        "is_not_null": {"must_not": [empty]},
    }
    for operator, condition in expected.items():
        native = collection._prepare_filter(Filter("meta", operator))
        assert native is not None
        assert native.model_dump(exclude_none=True) == {"must": [condition]}
        assert "values_count" not in str(native.model_dump(exclude_none=True))


def _count_leaves(condition) -> int:
    if isinstance(condition, dict):
        if {"must", "should", "must_not"} & condition.keys():
            groups = (condition.get(key, []) for key in ("must", "should", "must_not"))
            return sum(_count_leaves(child) for group in groups for child in group)
        return 1
    return sum(_count_leaves(child) for child in condition)


def test_legacy_server_keeps_presence_and_null_compact(collection):
    # Before Qdrant 1.19.0, values_count still separates a missing key, so each predicate stays one condition.
    collection._legacy_presence = True
    presence = {"key": "body", "values_count": {"gte": 0}}
    expected = {
        "exists": presence,
        "is_null": {"is_null": {"key": "body"}},
        "is_not_null": {"must": [presence], "must_not": [{"is_null": {"key": "body"}}]},
    }
    for operator, condition in expected.items():
        native = collection._prepare_filter(Filter("text", operator))
        assert native is not None
        assert native.model_dump(exclude_none=True) == {"must": [condition]}


def test_legacy_server_presence_fits_filter_max_conditions(collection):
    # Qdrant 1.16.2 counts nested leaf conditions against filter_max_conditions.
    expression = FilterGroup("and", [Filter(name, "exists") for name in ("text", "number", "integer", "flag")])
    collection._legacy_presence = True
    legacy = collection._prepare_filter(expression)
    assert legacy is not None
    assert _count_leaves(legacy.model_dump(exclude_none=True)) == 4
    collection._legacy_presence = False
    modern = collection._prepare_filter(expression)
    assert modern is not None
    assert _count_leaves(modern.model_dump(exclude_none=True)) == 12


def _untyped_collection():
    client = AsyncMock(spec=AsyncQdrantClient)
    client.init_options = {}
    return QdrantCollection(
        dict,
        definition=VectorStoreCollectionDefinition([
            VectorStoreField("key", name="id", type_="int"),
            VectorStoreField("data", name="extra"),
        ]),
        collection_name="test",
        async_client=client,
    )


@pytest.mark.parametrize("operator", ["exists", "is_not_null"])
def test_untyped_presence_is_rejected_on_modern_servers(operator):
    # An untyped field may hold [], which Qdrant 1.19+ cannot tell apart from a missing key.
    collection = _untyped_collection()
    with pytest.raises(NotImplementedError, match="untyped field 'extra'"):
        collection._prepare_filter(Filter("extra", operator))
    collection._legacy_presence = True
    native = collection._prepare_filter(Filter("extra", operator))
    assert native is not None
    assert "values_count" in str(native.model_dump(exclude_none=True))


@pytest.mark.parametrize(
    ("version", "legacy"),
    [("1.16.2", True), ("1.18.9-dev", True), ("1.19.0", False), ("1.19.1", False), ("unknown", False)],
)
async def test_server_version_selects_translation_once(collection, version, legacy):
    collection.async_client.info.return_value = models.VersionInfo(title="qdrant", version=version)
    for _ in range(2):
        native = await collection._prepare_native_filter(Filter("text", "exists"))
        assert native is not None
    assert collection._legacy_presence is legacy
    collection.async_client.info.assert_awaited_once()


async def test_unreadable_server_version_uses_modern_translation(collection):
    collection.async_client.info.side_effect = ConnectionError("no version endpoint")
    native = await collection._prepare_native_filter(Filter("text", "exists"))
    assert native is not None
    assert collection._legacy_presence is False
    assert "values_count" not in str(native.model_dump(exclude_none=True))


async def test_unfiltered_requests_do_not_read_the_server_version(collection):
    assert await collection._prepare_native_filter(None) is None
    collection.async_client.info.assert_not_awaited()


def test_numeric_equality_preserves_bool_distinction(collection):
    native = collection._prepare_filter(Filter("integer", "eq", True))
    assert native is not None
    assert native.model_dump(exclude_none=True) == {"must": [{"has_id": []}]}
    native = collection._prepare_filter(Filter("integer", "eq", 1.0))
    assert native is not None
    assert native.model_dump(exclude_none=True) == {"must": [{"key": "integer", "match": {"value": 1}}]}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1, [1]),
        (1.0, [1]),
        (True, []),
        (False, []),
        (1.5, []),
        (-1, []),
        ("1", []),
        (2**53 + 1, [2**53 + 1]),
        (2**63, [2**63]),
        (float(2**63), [2**63]),
        (2**64 - 1, [2**64 - 1]),
        (float(2**64 - 1), []),
        (2**64, []),
        pytest.param(10**400, [], id="oversized-int"),
    ],
)
@pytest.mark.parametrize("operator", ["eq", "ne", "in", "not_in"])
def test_integer_key_filter_operand_semantics(collection, value, expected, operator):
    expression = Filter("id", operator, [value, True, None, "invalid"] if operator in {"in", "not_in"} else value)
    condition = collection._prepare_filter_condition(expression)
    expected_condition = {"has_id": expected}
    assert condition.model_dump(exclude_none=True) == (
        {"must_not": [expected_condition]} if operator in {"ne", "not_in"} else expected_condition
    )
