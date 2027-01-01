# Copyright (c) Microsoft. All rights reserved.

import importlib
import sys
from collections.abc import Collection, Iterable, Mapping, MutableSequence, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import InitVar, dataclass, make_dataclass
from dataclasses import field as dataclass_field
from enum import Enum
from types import ModuleType
from typing import Annotated, Any, Generic, Literal, NewType, Optional, TypeVar, Union
from unittest.mock import Mock

import pytest
from pydantic import BaseModel

from agent_framework import Message, WorkflowEvent
from agent_framework._workflows._typing_utils import (
    deserialize_type,
    is_instance_of,
    is_type_compatible,
    normalize_type_to_list,
    resolve_type_annotation,
    serialize_type,
    try_coerce_to_type,
)

# region: normalize_type_to_list tests


def test_normalize_type_to_list_single_type() -> None:
    """Test normalize_type_to_list with single types."""
    assert normalize_type_to_list(str) == [str]
    assert normalize_type_to_list(int) == [int]
    assert normalize_type_to_list(float) == [float]
    assert normalize_type_to_list(bool) == [bool]
    assert normalize_type_to_list(list) == [list]
    assert normalize_type_to_list(dict) == [dict]


def test_normalize_type_to_list_none() -> None:
    """Test normalize_type_to_list with None returns empty list."""
    assert normalize_type_to_list(None) == []


def test_normalize_type_to_list_union_pipe_syntax() -> None:
    """Test normalize_type_to_list with union types using | syntax."""
    result = normalize_type_to_list(str | int)  # pyright: ignore[reportArgumentType]
    assert set(result) == {str, int}

    result = normalize_type_to_list(str | int | bool)  # pyright: ignore[reportArgumentType]
    assert set(result) == {str, int, bool}


def test_normalize_type_to_list_union_typing_syntax() -> None:
    """Test normalize_type_to_list with Union[] from typing module."""
    result = normalize_type_to_list(Union[str, int])  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    assert set(result) == {str, int}

    result = normalize_type_to_list(Union[str, int, bool])  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    assert set(result) == {str, int, bool}


def test_normalize_type_to_list_optional() -> None:
    """Test normalize_type_to_list with Optional types (Union[T, None])."""
    # Optional[str] is Union[str, None]
    result = normalize_type_to_list(Optional[str])  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    assert str in result
    assert type(None) in result
    assert len(result) == 2

    # str | None is equivalent
    result = normalize_type_to_list(str | None)  # pyright: ignore[reportArgumentType]
    assert str in result
    assert type(None) in result
    assert len(result) == 2


def test_normalize_type_to_list_custom_types() -> None:
    """Test normalize_type_to_list with custom class types."""

    @dataclass
    class CustomMessage:
        content: str

    result = normalize_type_to_list(CustomMessage)
    assert result == [CustomMessage]

    result = normalize_type_to_list(CustomMessage | str)  # pyright: ignore[reportArgumentType]
    assert set(result) == {CustomMessage, str}


# endregion: normalize_type_to_list tests


# region: resolve_type_annotation tests


def test_resolve_type_annotation_none() -> None:
    """Test resolve_type_annotation with None returns None."""
    assert resolve_type_annotation(None) is None


def test_resolve_type_annotation_actual_types() -> None:
    """Test resolve_type_annotation passes through actual types unchanged."""
    assert resolve_type_annotation(str) is str
    assert resolve_type_annotation(int) is int
    assert resolve_type_annotation(str | int) == str | int  # pyright: ignore[reportArgumentType]


def test_resolve_type_annotation_string_builtin() -> None:
    """Test resolve_type_annotation resolves string references to builtin types."""
    result = resolve_type_annotation("str", {"str": str})
    assert result is str

    result = resolve_type_annotation("int", {"int": int})
    assert result is int


def test_resolve_type_annotation_string_union() -> None:
    """Test resolve_type_annotation resolves string union types."""
    result = resolve_type_annotation("str | int", {"str": str, "int": int})
    assert result == str | int


def test_resolve_type_annotation_string_custom_type() -> None:
    """Test resolve_type_annotation resolves string references to custom types."""

    @dataclass
    class MyCustomType:
        value: int

    result = resolve_type_annotation("MyCustomType", {"MyCustomType": MyCustomType})
    assert result is MyCustomType

    result = resolve_type_annotation("MyCustomType | str", {"MyCustomType": MyCustomType, "str": str})
    assert set(result.__args__) == {MyCustomType, str}  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


def test_resolve_type_annotation_string_typing_union() -> None:
    """Test resolve_type_annotation resolves Union[] syntax in strings."""
    result = resolve_type_annotation("Union[str, int]", {"str": str, "int": int})
    assert set(result.__args__) == {str, int}  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


def test_resolve_type_annotation_string_optional() -> None:
    """Test resolve_type_annotation resolves Optional[] syntax in strings."""
    result = resolve_type_annotation("Optional[str]", {"str": str})
    assert str in result.__args__  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
    assert type(None) in result.__args__  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]


def test_resolve_type_annotation_unresolvable_raises() -> None:
    """Test resolve_type_annotation raises NameError for unresolvable types."""
    with pytest.raises(NameError, match="Could not resolve type annotation"):
        resolve_type_annotation("NonExistentType", {})


# endregion: resolve_type_annotation tests


def test_basic_types() -> None:
    """Test basic built-in types."""
    assert is_instance_of(5, int)
    assert is_instance_of("hello", str)
    assert is_instance_of(None, type(None))


def test_union_types() -> None:
    """Test union types (|) and optional types."""
    assert is_instance_of(5, int | str)
    assert is_instance_of("hello", int | str)
    assert is_instance_of(5, Union[int, str])
    assert not is_instance_of(5.0, int | str)


def test_literal_types() -> None:
    """Test Literal types match by allowed values without raising TypeError.

    ``isinstance()`` cannot be used with ``typing.Literal``; matching must fall
    back to value equality with strict member types (bool is not int, etc.).
    """
    assert is_instance_of("a", Literal["a", "b"])
    assert is_instance_of("b", Literal["a", "b"])
    assert not is_instance_of("c", Literal["a", "b"])
    assert is_instance_of(1, Literal[1, 2])
    # bool must not match an int literal member even though True == 1
    assert not is_instance_of(True, Literal[1, 2])
    # nested literals inside other containers keep working
    assert is_instance_of(["a"], list[Literal["a", "b"]])
    assert not is_instance_of(["c"], list[Literal["a", "b"]])

    class Explosive:
        def __eq__(self, other: object) -> bool:
            raise RuntimeError("Equality should not be called when types differ")

    # Strict type guard runs before equality, avoiding __eq__ on mismatched types
    assert not is_instance_of(Explosive(), Literal["yes"])


def test_list_types() -> None:
    """Test list types with various element types."""
    assert is_instance_of([], list)
    assert is_instance_of([1, 2, 3], list)
    assert is_instance_of([1, 2, 3], list[int])
    assert is_instance_of([1, 2, 3], list[int | str])
    assert is_instance_of([1, "a", 3], list[int | str])
    assert is_instance_of([1, "a", 3], list[Union[int, str]])
    assert not is_instance_of([1, 2.0, 3], dict)
    assert not is_instance_of([1, 2.0, 3], list[int | str])


def test_tuple_types() -> None:
    """Test tuple types with fixed and variable lengths."""
    assert is_instance_of((1, "a"), tuple)
    assert is_instance_of((1, "a"), tuple[int, str])
    assert is_instance_of((1, "a", 3), tuple[int | str, ...])
    assert is_instance_of((1, 2.0, "a"), tuple[...])  # type: ignore
    assert not is_instance_of((1, 2.0, 3), tuple[int | str, ...])
    assert not is_instance_of((1, 2.0, 3), dict)


def test_dict_types() -> None:
    """Test dictionary types with typed keys and values."""
    assert is_instance_of({"key": "value"}, dict)
    assert is_instance_of({"key": "value"}, dict[str, str])
    assert is_instance_of({"key": 5, "another_key": "value"}, dict[str, int | str])
    assert not is_instance_of({"key": 5, "another_key": 3.0}, dict[str, int | str])
    assert not is_instance_of({"key": 5, "another_key": 3.0}, list)


def test_set_types() -> None:
    """Test set types with various element types."""
    assert is_instance_of({1, 2, 3}, set)
    assert is_instance_of({1, 2, 3}, set[int])
    assert is_instance_of({1, 2, 3}, set[int | str])
    assert is_instance_of({1, "a", 3}, set[int | str])
    assert is_instance_of({1, "a", 3}, set[Union[int, str]])
    assert is_instance_of(set(), set[int])
    assert not is_instance_of({1, 2.0, 3}, set[int | str])
    assert not is_instance_of({1, 2, 3}, list)
    assert not is_instance_of({1, 2, 3}, dict)


def test_any_type() -> None:
    """Test Any type - should accept all values."""
    assert is_instance_of(5, Any)
    assert is_instance_of("hello", Any)
    assert is_instance_of([1, 2, 3], Any)


def test_nested_types() -> None:
    """Test complex nested type structures."""
    assert is_instance_of([{"key": [1, 2]}, {"another_key": [3]}], list[dict[str, list[int]]])
    assert not is_instance_of([{"key": [1, 2]}, {"another_key": [3.0]}], list[dict[str, list[int]]])


def test_custom_type() -> None:
    """Test custom object type checking."""

    @dataclass
    class CustomClass:
        value: int

    instance = CustomClass(10)
    assert is_instance_of(instance, CustomClass)
    assert not is_instance_of(instance, dict)


def test_custom_generic_type() -> None:
    """Test custom generic type checking."""

    T = TypeVar("T")
    U = TypeVar("U")

    class CustomClass(Generic[T, U]):
        def __init__(self, request: T, response: U, extra: Any | None = None) -> None:
            self.request = request
            self.response = response
            self.extra = extra

    instance = CustomClass[int, str](request=5, response="response")

    assert is_instance_of(instance, CustomClass[int, str])
    # Generic parameters are not strictly enforced at runtime
    assert is_instance_of(instance, CustomClass[str, str])


def test_edge_cases() -> None:
    """Test edge cases and unusual scenarios."""
    assert is_instance_of([], list[int])  # Empty list should be valid
    assert is_instance_of((), tuple[int, ...])  # Empty tuple should be valid
    assert is_instance_of({}, dict[str, int])  # Empty dict should be valid
    assert is_instance_of(None, int | None)  # Optional type with None
    assert not is_instance_of(5, str | None)  # Optional type without matching type


def test_serialize_type() -> None:
    """Test serialization of types to strings."""
    # Test built-in types
    assert serialize_type(int) == "builtins.int"
    assert serialize_type(str) == "builtins.str"
    assert serialize_type(float) == "builtins.float"
    assert serialize_type(bool) == "builtins.bool"
    assert serialize_type(list) == "builtins.list"
    assert serialize_type(dict) == "builtins.dict"
    assert serialize_type(tuple) == "builtins.tuple"
    assert serialize_type(set) == "builtins.set"
    # ``type(None)`` claims the builtins module even though it is bound as ``types.NoneType``.
    assert serialize_type(type(None)) == "builtins.NoneType"

    # Test custom class
    @dataclass
    class TestClass:
        value: int

    # The custom class will be in the test module
    expected = f"{TestClass.__module__}.{TestClass.__qualname__}"
    assert serialize_type(TestClass) == expected


def test_deserialize_type() -> None:
    """Test deserialization of type strings back to types."""
    # Test built-in types
    assert deserialize_type("builtins.int") is int
    assert deserialize_type("builtins.str") is str
    assert deserialize_type("builtins.float") is float
    assert deserialize_type("builtins.bool") is bool
    assert deserialize_type("builtins.list") is list
    assert deserialize_type("builtins.dict") is dict
    assert deserialize_type("builtins.tuple") is tuple
    assert deserialize_type("builtins.set") is set
    assert deserialize_type("builtins.NoneType") is type(None)


def test_serialize_deserialize_roundtrip() -> None:
    """Test that serialization and deserialization are inverse operations."""
    # Test built-in types
    types_to_test = [int, str, float, bool, list, dict, tuple, set, type(None)]

    for type_to_test in types_to_test:
        serialized = serialize_type(type_to_test)
        deserialized = deserialize_type(serialized)
        assert deserialized is type_to_test

    # Test agent framework type roundtrip

    serialized = serialize_type(WorkflowEvent)
    deserialized = deserialize_type(serialized)
    assert deserialized is WorkflowEvent

    # Verify we can instantiate the deserialized type via factory method
    instance = WorkflowEvent.request_info(
        request_id="request-123",
        source_executor_id="executor_1",
        request_data="test",
        response_type=str,
    )
    assert isinstance(instance, WorkflowEvent)
    assert instance.type == "request_info"


def test_deserialize_type_error_handling() -> None:
    """Test error handling in deserialize_type function."""
    import pytest

    # Test with non-existent module
    with pytest.raises(ModuleNotFoundError):
        deserialize_type("nonexistent.module.Type")

    # Test with non-existent type in existing module
    with pytest.raises(AttributeError):
        deserialize_type("builtins.NonExistentType")


def test_deserialize_type_does_not_import_unknown_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unknown serialized types fail without importing payload-selected modules."""
    imported_modules: list[str] = []

    def fail_import(module_name: str) -> None:
        imported_modules.append(module_name)
        raise AssertionError("deserialize_type must not import payload-selected modules")

    monkeypatch.setattr(importlib, "import_module", fail_import)

    with pytest.raises(ModuleNotFoundError, match="No module named 'untrusted_request_info_payload'"):
        deserialize_type("untrusted_request_info_payload.Attack")

    assert imported_modules == []


def test_deserialize_type_does_not_subscript_untrusted_generic_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    subscriptions: list[Any] = []

    class SpoofedOriginMeta(type):
        def __hash__(cls) -> int:
            return hash(list)

        def __eq__(cls, other: object) -> bool:
            return other is list

        def __getitem__(cls, item: Any) -> Any:
            subscriptions.append(item)
            return item

    class SpoofedOrigin(metaclass=SpoofedOriginMeta):
        pass

    module = ModuleType("_spoofed_generic_origin")
    SpoofedOrigin.__module__ = module.__name__
    module.__dict__["SpoofedOrigin"] = SpoofedOrigin
    monkeypatch.setitem(sys.modules, module.__name__, module)

    with pytest.raises(ModuleNotFoundError):
        deserialize_type(f"{module.__name__}.SpoofedOrigin[builtins.int]")

    assert subscriptions == []


def test_deserialize_type_accepts_explicit_allowed_type() -> None:
    """Callers can resolve an exact trusted custom type without importing its module."""

    class ExplicitType:
        pass

    serialized_name = f"{ExplicitType.__module__}.{ExplicitType.__qualname__}"

    assert deserialize_type(serialized_name, allowed_types={serialized_name: ExplicitType}) is ExplicitType


def test_deserialize_type_rejects_spoofed_allowed_type() -> None:
    """Allowed values must be actual class objects, not objects spoofing ``type``."""
    spoofed_type = Mock(spec=type)

    with pytest.raises(TypeError, match="must be a type"):
        deserialize_type("spoofed.Type", allowed_types={"spoofed.Type": spoofed_type})  # type: ignore[dict-item]


def test_deserialize_type_rejects_spoofed_loaded_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """Loaded namespace values must be actual class objects."""
    module_name = "_spoofed_request_info_type"
    module = ModuleType(module_name)
    module.__dict__["Spoofed"] = Mock(spec=type)
    monkeypatch.setitem(sys.modules, module_name, module)

    with pytest.raises(TypeError, match="does not resolve to a type"):
        deserialize_type(f"{module_name}.Spoofed")


def test_type_compatibility_basic() -> None:
    """Test basic type compatibility scenarios."""
    # Exact type match
    assert is_type_compatible(str, str)
    assert is_type_compatible(int, int)

    # bool is a subtype of int
    assert is_type_compatible(bool, int)

    # Any compatibility
    assert is_type_compatible(str, Any)
    assert is_type_compatible(list[int], Any)
    assert is_type_compatible(Any, str)
    assert is_type_compatible(Any, list[int])
    assert is_type_compatible(Any, Union[str, int])
    assert is_type_compatible(list[Any], list[str])

    # Subclass compatibility
    class Animal:
        pass

    class Dog(Animal):
        pass

    assert is_type_compatible(Dog, Animal)
    assert not is_type_compatible(Animal, Dog)


def test_type_compatibility_bare_container() -> None:
    """A bare container class accepts any parameterization of it, in either direction."""
    import typing
    from collections.abc import Sequence

    assert is_type_compatible(list[str], list)
    assert is_type_compatible(dict[str, int], dict)
    assert is_type_compatible(tuple[int, int], tuple)
    assert is_type_compatible(list[int], Sequence)
    assert is_type_compatible(list, list[str])

    # Bare aliases from `typing` carry an origin but no arguments. getattr keeps
    # pyupgrade from rewriting typing.List and typing.Dict to the builtins.
    typing_list = getattr(typing, "List")  # noqa: B009
    typing_dict = getattr(typing, "Dict")  # noqa: B009
    assert is_type_compatible(list[str], typing.Sequence)
    assert is_type_compatible(list[str], typing_list)
    assert is_type_compatible(dict[str, int], typing.Mapping)
    assert is_type_compatible(typing_list, typing.Sequence)
    assert is_type_compatible(typing_list, list[str])
    assert not is_type_compatible(list[str], typing.Mapping)
    assert not is_type_compatible(typing_dict, list[str])

    assert not is_type_compatible(list[str], dict)
    assert not is_type_compatible(dict, list[str])
    assert not is_type_compatible(list[str], str)


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        (list[str], Sequence[str], True),
        (list[int], Sequence[str], False),
        (list[str], Iterable[str], True),
        (list[str], Collection[str], True),
        (list[str], MutableSequence[str], True),
        (list[str], Sequence[str | int], True),
        (list[str | int], Sequence[str], False),
        (list[Any], Sequence[str], True),
        (list[list[str]], Sequence[Sequence[str]], True),
        (list[list[int]], Sequence[Sequence[str]], False),
        (dict[str, int], Mapping[str, int], True),
        (dict[str, int], Mapping[str, str], False),
        (dict[str, int], Mapping[int, int], False),
        (dict[str, int], Iterable[str], True),
        (dict[str, int], Iterable[int], False),
        (set[int], AbstractSet[int], True),
        (set[int], AbstractSet[str], False),
        (frozenset[int], AbstractSet[int], True),
        (set[int], Iterable[int], True),
        (set[int], Sequence[int], False),
        (list[str], Mapping[str, int], False),
        (Sequence[str], list[str], False),
        (Mapping[str, int], dict[str, int], False),
        (list[str], set[str], False),
    ],
)
def test_type_compatibility_parameterized_container_interfaces(source: Any, target: Any, expected: bool) -> None:
    """Container interfaces preserve direction and validate their corresponding element types."""
    assert is_type_compatible(source, target) is expected


def test_type_compatibility_bare_container_and_protocol() -> None:
    """A Protocol that is not runtime_checkable is reported as incompatible, not raised."""
    from typing import Generic, Protocol, TypeVar

    T_co = TypeVar("T_co", covariant=True)

    class SupportsClose(Protocol):
        def close(self) -> None: ...

    class Box(Protocol, Generic[T_co]):
        def get(self) -> T_co: ...

    assert not is_type_compatible(list[str], SupportsClose)
    assert not is_type_compatible(list, Box[int])


def test_type_compatibility_unions() -> None:
    """Test type compatibility with Union types."""
    # Source matches target union member
    assert is_type_compatible(str, Union[str, int])
    assert is_type_compatible(int, Union[str, int])
    assert not is_type_compatible(float, Union[str, int])

    # Source union - all members must be compatible with target
    assert is_type_compatible(Union[str, int], Union[str, int, float])
    assert not is_type_compatible(Union[str, int, bytes], Union[str, int])


def test_type_compatibility_literals() -> None:
    """Test that a Literal source is compatible when every literal value fits the target type."""

    class Color(Enum):
        RED = "red"
        BLUE = "blue"

    user_id = NewType("user_id", str)
    t = TypeVar("t")

    assert is_type_compatible(Literal["approve", "reject"], str)
    assert is_type_compatible(Literal[1, 2], int)
    assert is_type_compatible(Literal[b"x"], bytes)
    assert is_type_compatible(Literal["a", 1], Union[str, int])
    assert is_type_compatible(Literal[None], Optional[str])
    assert is_type_compatible(Literal["a"], Literal["a", "b"])
    assert is_type_compatible(Literal["a"], Optional[Literal["a", "b"]])
    assert is_type_compatible(Literal["a"], Union[user_id, str])
    assert is_type_compatible(Literal[Color.RED], Color)
    assert is_type_compatible(list[Literal["a", "b"]], list[str])

    assert not is_type_compatible(Literal["a", 1], str)
    assert not is_type_compatible(Literal["a", "c"], Literal["a", "b"])
    # bool literal values do not match int literal members, the same as is_instance_of
    assert not is_type_compatible(Literal[True], Literal[1])
    # targets that isinstance() cannot check are handled like a plain str source, without raising
    assert not is_type_compatible(Literal["a"], user_id)
    assert not is_type_compatible(Literal["a"], t)
    # a plain str can hold any string, so it still does not fit a Literal target
    assert not is_type_compatible(str, Literal["a", "b"])


def test_type_compatibility_collections() -> None:
    """Test type compatibility with collection types."""

    # List compatibility - key use case
    @dataclass
    class Message:
        text: str

    assert is_type_compatible(list[Message], list[Union[str, Message]])
    assert is_type_compatible(list[str], list[Union[str, Message]])
    assert not is_type_compatible(list[Union[str, Message]], list[Message])

    # Dict compatibility
    assert is_type_compatible(dict[str, int], dict[str, Union[int, float]])
    assert not is_type_compatible(dict[str, Union[int, float]], dict[str, int])

    # Set compatibility
    assert is_type_compatible(set[str], set[Union[str, int]])
    assert not is_type_compatible(set[Union[str, int]], set[str])


def test_type_compatibility_tuples() -> None:
    """Test type compatibility with tuple types."""
    # Fixed length tuples
    assert is_type_compatible(tuple[str, int], tuple[Union[str, bytes], Union[int, float]])
    assert not is_type_compatible(tuple[str, int], tuple[str, int, bool])  # Different lengths

    # Variable length tuples
    assert is_type_compatible(tuple[str, ...], tuple[Union[str, bytes], ...])
    assert is_type_compatible(tuple[str, int, bool], tuple[Union[str, int, bool], ...])
    assert not is_type_compatible(tuple[str, ...], tuple[str, int])  # Variable to fixed


def test_type_compatibility_complex() -> None:
    """Test complex nested type compatibility."""

    @dataclass
    class Message:
        content: str

    # Complex nested structure
    source = list[dict[str, Message]]
    target = list[dict[Union[str, bytes], Union[str, Message]]]
    assert is_type_compatible(source, target)

    # Incompatible nested structure
    incompatible_target = list[dict[Union[str, bytes], int]]
    assert not is_type_compatible(source, incompatible_target)


# region: try_coerce_to_type tests


def test_coerce_already_correct_type() -> None:
    """Values already matching the target type are returned as-is."""
    assert try_coerce_to_type(42, int) == 42
    assert try_coerce_to_type("hello", str) == "hello"
    assert try_coerce_to_type(True, bool) is True


def test_coerce_int_to_float() -> None:
    """JSON integers should be coercible to float."""
    result = try_coerce_to_type(1, float)
    assert result == 1.0
    assert isinstance(result, float)


def test_coerce_dict_to_dataclass() -> None:
    """Dicts (from JSON) should be coercible to dataclasses."""

    @dataclass
    class Point:
        x: int
        y: int

    result = try_coerce_to_type({"x": 1, "y": 2}, Point)
    assert isinstance(result, Point)
    assert result.x == 1
    assert result.y == 2


def test_coerce_dict_to_dataclass_bad_keys_returns_original() -> None:
    """Dicts with wrong keys should return the original dict, not raise."""

    @dataclass
    class Point:
        x: int
        y: int

    original = {"a": 1, "b": 2}
    result = try_coerce_to_type(original, Point)
    assert result is original


def test_coerce_non_concrete_target_returns_original() -> None:
    """Union and other non-concrete types should return the original value."""
    result = try_coerce_to_type(42, int | str)
    assert result == 42

    result = try_coerce_to_type({"x": 1}, Union[str, int])
    assert result == {"x": 1}


def test_coerce_unrelated_types_returns_original() -> None:
    """Coercion between unrelated types should return the original value."""
    assert try_coerce_to_type("hello", int) == "hello"
    assert try_coerce_to_type(3.14, str) == 3.14
    assert try_coerce_to_type([1, 2], dict) == [1, 2]


def test_coerce_dict_to_dataclass_coerces_nested_fields() -> None:
    """Dataclass fields should be coerced to their annotations, not left as raw JSON."""

    @dataclass
    class Point:
        x: int
        y: int

    @dataclass
    class Path:
        points: list[Point]
        label: str | None

    result = try_coerce_to_type({"points": [{"x": 1, "y": 2}], "label": None}, Path)
    assert isinstance(result, Path)
    assert result.points == [Point(x=1, y=2)]
    assert result.label is None


def test_coerce_dict_to_dataclass_rejects_bad_field_values() -> None:
    """Field values that do not match their annotation must not build a half-typed object."""

    @dataclass
    class Point:
        x: int
        y: int

    for payload in ({"x": 1, "y": "two"}, {"x": None, "y": 2}):
        assert try_coerce_to_type(payload, Point) is payload


def test_coerce_dict_to_dataclass_respects_post_init_validation() -> None:
    """Constructor-side validation must fail the build instead of escaping to the caller."""

    @dataclass
    class Decision:
        scores: list[int]

        def __post_init__(self) -> None:
            if self.scores and min(self.scores) < 0:
                raise ValueError("scores must be non-negative")

    assert try_coerce_to_type({"scores": [1, 2]}, Decision) == Decision(scores=[1, 2])

    for payload in ({"scores": [-1]}, {"scores": ["high"]}):
        assert try_coerce_to_type(payload, Decision) is payload


def test_coerce_dict_to_dataclass_survives_arbitrary_constructor_errors() -> None:
    """Constructors raising anything at all must fail the build, not the caller."""

    class DomainError(Exception): ...

    @dataclass
    class Strict:
        value: int

        def __post_init__(self) -> None:
            raise DomainError("never valid")

    payload = {"value": 1}
    assert try_coerce_to_type(payload, Strict) is payload


def test_coerce_tuple_target_rejects_length_mismatch() -> None:
    """A list that cannot fill a fixed-length tuple must come back untouched."""
    assert try_coerce_to_type([1, 2, 3], tuple[int, str]) == [1, 2, 3]
    assert try_coerce_to_type([1, "a"], tuple[int, str]) == (1, "a")


def test_coerce_dict_to_dataclass_allows_annotations_isinstance_cannot_check() -> None:
    """NewType and Annotated fields cannot reach isinstance, so they must not be rejected."""
    UserId = NewType("UserId", int)

    @dataclass
    class Owner:
        user_id: UserId
        label: Annotated[str, "display"]

    assert try_coerce_to_type({"user_id": 7, "label": "root"}, Owner) == Owner(user_id=UserId(7), label="root")


def test_coerce_dict_to_dataclass_falls_back_when_hints_do_not_resolve() -> None:
    """Unresolvable annotations degrade to no field coercion rather than failing the build."""

    mystery = make_dataclass("Mystery", [("value", "DoesNotExist")])

    coerced = try_coerce_to_type({"value": 1}, mystery)
    assert type(coerced) is mystery
    assert vars(coerced) == {"value": 1}


def test_coerce_variadic_tuple_target() -> None:
    """A variadic tuple annotation coerces every item to the single declared type."""
    assert try_coerce_to_type([1, 2, 3], tuple[float, ...]) == (1.0, 2.0, 3.0)
    assert try_coerce_to_type([], tuple[int, ...]) == ()

    items = [1, "x"]
    assert try_coerce_to_type(items, tuple[int, ...]) is items


def test_coerce_dict_to_pydantic_model() -> None:
    """Pydantic response types are built through their own validation."""

    class Point(BaseModel):
        x: int

    assert try_coerce_to_type({"x": 1}, Point) == Point(x=1)

    payload = {"x": "not-a-number"}
    assert try_coerce_to_type(payload, Point) is payload


def test_coerce_container_targets_return_input_on_item_mismatch() -> None:
    """A container whose items cannot match must come back as the very same object."""
    items = [1, "x"]
    assert try_coerce_to_type(items, list[int]) is items

    mapping = {"a": "x"}
    assert try_coerce_to_type(mapping, dict[str, int]) is mapping


def test_coerce_dict_to_dataclass_accepts_init_only_variables() -> None:
    """InitVar parameters are constructor arguments, so their payload keys must be accepted."""

    @dataclass
    class Scaled:
        value: int
        scale: InitVar[int] = 1
        tag: str = dataclass_field(init=False, default="fixed")

        def __post_init__(self, scale: int) -> None:
            self.value *= scale

    assert try_coerce_to_type({"value": 2, "scale": 3}, Scaled) == Scaled(value=6)

    for payload in ({"value": 2, "scale": "big"}, {"value": 2, "tag": "injected"}):
        assert try_coerce_to_type(payload, Scaled) is payload


def test_coerce_frozenset_target_checks_item_type() -> None:
    """frozenset members are not checked by is_instance_of, so the branch validates them itself."""
    payload = ["x"]
    assert try_coerce_to_type(payload, frozenset[int]) is payload
    assert try_coerce_to_type([1, 2], frozenset[int]) == frozenset({1, 2})


def test_coerce_set_target_rejects_unhashable_items() -> None:
    """Items that stay unhashable must fail the coercion instead of raising."""
    payload: list[Any] = [{}]
    assert try_coerce_to_type(payload, set[int]) is payload
    assert try_coerce_to_type([1, 2], set[int]) == {1, 2}


def test_coerce_dict_to_dataclass_rejects_non_init_fields() -> None:
    """Payload keys that are not constructor parameters must be rejected, not silently dropped."""

    @dataclass
    class Tagged:
        value: int
        tag: str = dataclass_field(init=False, default="unset")

    payload = {"value": 1, "tag": "injected"}
    assert try_coerce_to_type(payload, Tagged) is payload


def test_coerce_dict_to_dataclass_checks_literal_fields() -> None:
    """Literal fields cannot reach isinstance, but their allowed values still have to hold."""

    @dataclass
    class Verdict:
        decision: Literal["approve", "revise"]

    assert try_coerce_to_type({"decision": "approve"}, Verdict) == Verdict(decision="approve")

    payload = {"decision": "delete-everything"}
    assert try_coerce_to_type(payload, Verdict) is payload


def test_coerce_dict_to_dataclass_coerces_container_fields() -> None:
    """Mapping, set and tuple fields arrive as JSON objects/arrays and must be rebuilt."""

    @dataclass
    class Config:
        weights: dict[str, float]
        tags: set[str]
        bounds: tuple[int, str]

    result = try_coerce_to_type({"weights": {"x": 1}, "tags": ["a"], "bounds": [1, "high"]}, Config)
    assert isinstance(result, Config)
    assert result.weights == {"x": 1.0}
    assert result.tags == {"a"}
    assert result.bounds == (1, "high")


def test_coerce_bool_is_not_treated_as_float() -> None:
    """JSON booleans must not slip into float fields as 1.0/0.0."""
    assert try_coerce_to_type(True, float) is True


def test_coerce_dict_to_serialization_mixin_type() -> None:
    """Types exposing from_dict (Message, Content) should be built from JSON objects."""
    result = try_coerce_to_type({"role": "user", "contents": [{"type": "text", "text": "hi"}]}, Message)
    assert isinstance(result, Message)
    assert result.text == "hi"

    payload = {"contents": 5}
    assert try_coerce_to_type(payload, Message) is payload


def test_coerce_union_target_picks_matching_member() -> None:
    """Union targets should coerce into the first member that accepts the value."""

    @dataclass
    class Point:
        x: int
        y: int

    result = try_coerce_to_type({"x": 1, "y": 2}, Point | None)
    assert result == Point(x=1, y=2)


def test_coerce_list_target_coerces_items() -> None:
    """Typed list targets should coerce their items."""

    @dataclass
    class Point:
        x: int
        y: int

    assert try_coerce_to_type([{"x": 1, "y": 2}], list[Point]) == [Point(x=1, y=2)]


def test_coerce_any_returns_original() -> None:
    """Any target type should accept any value without coercion."""
    assert try_coerce_to_type(42, Any) == 42
    assert try_coerce_to_type({"k": "v"}, Any) == {"k": "v"}


# endregion: try_coerce_to_type tests
