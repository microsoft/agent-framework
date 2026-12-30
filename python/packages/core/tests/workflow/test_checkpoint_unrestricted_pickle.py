# Copyright (c) Microsoft. All rights reserved.

"""Tests for restricted checkpoint deserialization.

These tests verify that persisted checkpoint loading uses a restricted
unpickler by default:
- Arbitrary callables are blocked during deserialization
- __reduce__ payloads cannot execute code during deserialization
- FileCheckpointStorage accepts allowed_checkpoint_types for extension
- User-defined types are blocked unless explicitly allowed
- Built-in safe types and framework types are always allowed
"""

import asyncio
import base64
import copyreg
import enum
import functools
import importlib
import json
import os
import pickle
import tempfile
import threading
import types
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from agent_framework import Content, Executor, WorkflowCheckpointException, register_checkpoint_type
from agent_framework._workflows._checkpoint import FileCheckpointStorage
from agent_framework._workflows._checkpoint_encoding import (
    _PICKLE_MARKER,
    _TYPE_MARKER,
    _base64_to_unpickle,  # pyright: ignore[reportPrivateUsage]
    decode_checkpoint_value,
    encode_checkpoint_value,
)
from tests.workflow.checkpoint_pickle_builders import (
    build_on_called_global_pickle,
    build_on_enum_member_pickle,
    build_on_extension_pickle,
    build_on_global_class_pickle,
    dynamic_dict_subclass_pickle,
    metaclass_via_builtin_type_pickle,
)


class MaliciousPayload:
    """A class whose __reduce__ executes code during unpickling."""

    def __reduce__(self):
        return (os.getpid, ())


class FrameworkHelperPayload:
    """A payload that references a framework helper during unpickling."""

    def __init__(self, nested_payload: str) -> None:
        self.nested_payload = nested_payload

    def __reduce__(self) -> tuple[Any, tuple[str]]:
        return (_base64_to_unpickle, (self.nested_payload,))


class _NestedTypeContainer:
    @dataclass
    class NestedType:
        value: int


class _NestedSetStateContainer:
    class Evil:
        setstate_called = False

        def __init__(self) -> None:
            self.value = 42

        def __setstate__(self, state: dict[str, object]) -> None:
            type(self).setstate_called = True
            self.__dict__.update(state)


class _NamedPickleColor(enum.Enum):
    RED = 1
    BLUE = 2
    CRIMSON = 1

    def __reduce_ex__(self, proto: object) -> tuple[Any, tuple[type[enum.Enum], str]]:
        del proto
        return (getattr, (type(self), self.name))


class _PopulatedColor(enum.Enum):
    """A populated enum used to prove member-less rejection does not affect ordinary round trips."""

    RED = 1
    BLUE = 2


class _EnumNonMemberAttributePayload:
    def __reduce__(self):
        return (getattr, (_NamedPickleColor, "__members__"))


def test_restricted_decode_blocks_arbitrary_callable():
    """Restricted decoding blocks arbitrary module-level callables."""
    pickled = pickle.dumps(os.getpid, protocol=pickle.HIGHEST_PROTOCOL)
    encoded_b64 = base64.b64encode(pickled).decode("ascii")

    checkpoint_value = {
        _PICKLE_MARKER: encoded_b64,
        _TYPE_MARKER: "builtins:builtin_function_or_method",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


def test_restricted_decode_blocks_reduce_payload():
    """__reduce__-based payloads are blocked before code can execute."""
    payload = MaliciousPayload()
    pickled = pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)
    encoded_b64 = base64.b64encode(pickled).decode("ascii")

    checkpoint_value = {
        _PICKLE_MARKER: encoded_b64,
        _TYPE_MARKER: f"{MaliciousPayload.__module__}:{MaliciousPayload.__qualname__}",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


def test_restricted_decode_prevents_code_execution():
    """Restricted deserialization prevents __reduce__ code from running."""
    with tempfile.TemporaryDirectory() as tmpdir:
        marker_file = os.path.join(tmpdir, "checkpoint_test_marker")

        payload_bytes = pickle.dumps(
            type(
                "Exploit",
                (),
                {
                    "__reduce__": lambda self: (
                        eval,
                        (f"open({marker_file!r}, 'w').write('pwned')",),
                    )
                },
            )(),
            protocol=pickle.HIGHEST_PROTOCOL,
        )
        encoded_b64 = base64.b64encode(payload_bytes).decode("ascii")

        checkpoint_value = {
            _PICKLE_MARKER: encoded_b64,
            _TYPE_MARKER: "builtins:int",
        }
        with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
            decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())

        assert not os.path.exists(marker_file), (
            "Restricted unpickler should have prevented code execution, but the marker file was created."
        )


def test_restricted_decode_blocks_framework_deserialization_helpers() -> None:
    """Restricted deserialization blocks framework helper callables."""
    with tempfile.TemporaryDirectory() as tmpdir:
        marker_file = os.path.join(tmpdir, "checkpoint_helper_marker")
        nested_payload = pickle.dumps(
            type(
                "NestedExploit",
                (),
                {
                    "__reduce__": lambda self: (
                        eval,
                        (f"open({marker_file!r}, 'w').write('pwned')",),
                    )
                },
            )(),
            protocol=pickle.HIGHEST_PROTOCOL,
        )
        payload = FrameworkHelperPayload(base64.b64encode(nested_payload).decode("ascii"))
        encoded_b64 = base64.b64encode(pickle.dumps(payload, protocol=pickle.HIGHEST_PROTOCOL)).decode("ascii")

        checkpoint_value = {
            _PICKLE_MARKER: encoded_b64,
            _TYPE_MARKER: "builtins:int",
        }
        with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
            decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())

        assert not os.path.exists(marker_file)


def test_restricted_decode_blocks_dotted_framework_global() -> None:
    """Restricted deserialization blocks dotted globals in allowed framework modules."""
    module = b"agent_framework._workflows._checkpoint_encoding"
    name = b"pickle.loads"
    dotted_global_payload = (
        b"\x80\x04\x8c" + bytes([len(module)]) + module + b"\x8c" + bytes([len(name)]) + name + b"\x93C\x05NESTD\x85R."
    )
    encoded_b64 = base64.b64encode(dotted_global_payload).decode("ascii")

    checkpoint_value = {
        _PICKLE_MARKER: encoded_b64,
        _TYPE_MARKER: "builtins:int",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


def test_file_checkpoint_storage_accepts_allowed_types():
    """FileCheckpointStorage.__init__ accepts allowed_checkpoint_types."""
    with tempfile.TemporaryDirectory() as tmpdir:
        storage = FileCheckpointStorage(
            tmpdir,
            allowed_checkpoint_types=["some.module:SomeType"],
        )
        assert storage is not None


@dataclass
class _AllowedTestState:
    """Test dataclass that will be explicitly allowed."""

    name: str
    value: int


@dataclass
class _GloballyRegisteredTestState:
    """Test dataclass registered for process-wide checkpoint deserialization."""

    name: str


def test_restricted_decode_blocks_unlisted_user_type():
    """User-defined types are blocked when not in allowed_checkpoint_types."""
    original = _AllowedTestState(name="test", value=42)
    encoded = encode_checkpoint_value(original)

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(encoded, allowed_types=frozenset())


def test_restricted_decode_allows_listed_user_type():
    """User-defined types are allowed when listed in allowed_types."""
    original = _AllowedTestState(name="test", value=42)
    encoded = encode_checkpoint_value(original)

    type_key = f"{_AllowedTestState.__module__}:{_AllowedTestState.__qualname__}"
    decoded = decode_checkpoint_value(encoded, allowed_types=frozenset({type_key}))

    assert isinstance(decoded, _AllowedTestState)
    assert decoded.name == "test"
    assert decoded.value == 42


def test_restricted_decode_allows_builtin_safe_types():
    """Built-in safe types (datetime, set, etc.) are always allowed."""
    test_values = [
        datetime(2025, 1, 1, tzinfo=timezone.utc),
        {1, 2, 3},
        frozenset({4, 5, 6}),
        (1, "two", 3.0),
        complex(1, 2),
    ]
    for original in test_values:
        encoded = encode_checkpoint_value(original)
        decoded = decode_checkpoint_value(encoded, allowed_types=frozenset())
        assert decoded == original


def test_unrestricted_decode_allows_arbitrary_types():
    """Without allowed_types, decode_checkpoint_value remains unrestricted."""
    original = _AllowedTestState(name="test", value=42)
    encoded = encode_checkpoint_value(original)

    decoded = decode_checkpoint_value(encoded)

    assert isinstance(decoded, _AllowedTestState)
    assert decoded.name == "test"


async def test_file_storage_blocks_unlisted_user_type():
    """FileCheckpointStorage blocks user types not in allowed_checkpoint_types."""
    from agent_framework import WorkflowCheckpoint

    with tempfile.TemporaryDirectory() as tmpdir:
        # Save with a storage that allows the type
        type_key = f"{_AllowedTestState.__module__}:{_AllowedTestState.__qualname__}"
        save_storage = FileCheckpointStorage(tmpdir, allowed_checkpoint_types=[type_key])

        checkpoint = WorkflowCheckpoint(
            workflow_name="test",
            graph_signature_hash="hash",
            state={"data": _AllowedTestState(name="test", value=1)},
        )
        await save_storage.save(checkpoint)

        # Load with a storage that does NOT allow the type
        load_storage = FileCheckpointStorage(tmpdir)
        with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
            await load_storage.load(checkpoint.checkpoint_id)


async def test_file_storage_rejects_unlisted_user_type_at_save():
    """Issue #8181: same storage must refuse to save what it cannot restore."""
    from agent_framework import WorkflowCheckpoint

    with tempfile.TemporaryDirectory() as tmpdir:
        storage = FileCheckpointStorage(tmpdir)
        checkpoint = WorkflowCheckpoint(
            workflow_name="test",
            graph_signature_hash="hash",
            state={"data": _AllowedTestState(name="test", value=1)},
        )
        with pytest.raises(
            WorkflowCheckpointException,
            match="deserialization blocked|Unable to save|cannot be restored|cannot be encoded",
        ):
            await storage.save(checkpoint)
        assert not await asyncio.to_thread(lambda: list(Path(tmpdir).glob("*.json")))


async def test_file_storage_wraps_unencodable_state_at_save():
    """save wraps an encoding failure in WorkflowCheckpointException and writes nothing."""
    from agent_framework import WorkflowCheckpoint

    with tempfile.TemporaryDirectory() as tmpdir:
        storage = FileCheckpointStorage(tmpdir)
        checkpoint = WorkflowCheckpoint(
            workflow_name="test",
            graph_signature_hash="hash",
            state={"lock": threading.Lock()},
        )
        with pytest.raises(WorkflowCheckpointException, match="cannot be encoded") as exc_info:
            await storage.save(checkpoint)
        assert isinstance(exc_info.value.__cause__, TypeError)
        assert not await asyncio.to_thread(lambda: list(Path(tmpdir).iterdir()))


async def test_file_storage_allows_listed_user_type():
    """FileCheckpointStorage allows user types listed in allowed_checkpoint_types."""
    from agent_framework import WorkflowCheckpoint

    with tempfile.TemporaryDirectory() as tmpdir:
        type_key = f"{_AllowedTestState.__module__}:{_AllowedTestState.__qualname__}"
        storage = FileCheckpointStorage(tmpdir, allowed_checkpoint_types=[type_key])

        checkpoint = WorkflowCheckpoint(
            workflow_name="test",
            graph_signature_hash="hash",
            state={"data": _AllowedTestState(name="allowed", value=99)},
        )
        await storage.save(checkpoint)
        loaded = await storage.load(checkpoint.checkpoint_id)

        assert isinstance(loaded.state["data"], _AllowedTestState)
        assert loaded.state["data"].name == "allowed"
        assert loaded.state["data"].value == 99


async def test_file_storage_allows_globally_registered_user_type() -> None:
    """A registered type can be restored without configuring the storage instance."""
    from agent_framework import WorkflowCheckpoint

    register_checkpoint_type(_GloballyRegisteredTestState)

    with tempfile.TemporaryDirectory() as tmpdir:
        storage = FileCheckpointStorage(tmpdir)
        checkpoint = WorkflowCheckpoint(
            workflow_name="test",
            graph_signature_hash="hash",
            state={"data": _GloballyRegisteredTestState(name="registered")},
        )
        await storage.save(checkpoint)
        loaded = await storage.load(checkpoint.checkpoint_id)

        assert loaded.state["data"] == _GloballyRegisteredTestState(name="registered")


async def test_file_storage_round_trips_marker_shaped_dict_state() -> None:
    """FileCheckpointStorage preserves marker-shaped dictionaries as user data."""
    from agent_framework import WorkflowCheckpoint

    with tempfile.TemporaryDirectory() as tmpdir:
        storage = FileCheckpointStorage(tmpdir)
        state_data = {
            _PICKLE_MARKER: "some_value",
            _TYPE_MARKER: "some_type",
        }
        checkpoint = WorkflowCheckpoint(
            workflow_name="test",
            graph_signature_hash="hash",
            state={"data": state_data},
        )
        checkpoint_id = await storage.save(checkpoint)

        loaded = await storage.load(checkpoint_id)

        assert loaded.state["data"] == state_data


def test_restricted_unpickler_raises_pickle_error():
    """_RestrictedUnpickler.find_class raises pickle.UnpicklingError, not a framework exception."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    pickled = pickle.dumps(os.getpid, protocol=pickle.HIGHEST_PROTOCOL)

    unpickler = _RestrictedUnpickler(pickled, frozenset())
    with pytest.raises(pickle.UnpicklingError, match="deserialization blocked"):
        unpickler.load()


def test_restricted_decode_rejects_non_type_global_in_allowed_types():
    """Explicit allowed_types entries must resolve to types."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset({"os:getpid"}))
    with pytest.raises(pickle.UnpicklingError, match="non-type global"):
        unpickler.find_class("os", "getpid")


def test_restricted_decode_rejects_non_type_global_under_prefix():
    """Allowed package prefixes must not expose arbitrary module globals."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    with pytest.raises(pickle.UnpicklingError, match="non-type global"):
        unpickler.find_class(
            "agent_framework._workflows._checkpoint_encoding",
            "_value_type_to_key",
        )


@pytest.mark.parametrize("reexported", [functools.partial, types.ModuleType, types.CodeType, Path])
def test_restricted_decode_blocks_non_framework_class_reexported_under_framework_prefix(
    reexported: type, monkeypatch: pytest.MonkeyPatch
):
    """A class defined outside the framework must not be reachable just because a framework module imports it."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    module = importlib.import_module("agent_framework._serialization")
    monkeypatch.setattr(module, "_reexported_class", reexported, raising=False)

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    with pytest.raises(pickle.UnpicklingError, match="defined outside"):
        unpickler.find_class("agent_framework._serialization", "_reexported_class")


@pytest.mark.parametrize(
    ("module", "name"),
    [
        ("agent_framework._workflows._executor", "Executor"),
        ("agent_framework._workflows._function_executor", "FunctionExecutor"),
        ("agent_framework._workflows._agent_executor", "AgentExecutor"),
        ("agent_framework._workflows._workflow", "Workflow"),
        ("agent_framework._workflows._checkpoint", "FileCheckpointStorage"),
        ("agent_framework._workflows._checkpoint", "InMemoryCheckpointStorage"),
        ("agent_framework._agents", "BaseAgent"),
        ("agent_framework._tools", "FunctionTool"),
        ("agent_framework._mcp", "MCPTool"),
        ("agent_framework._mcp", "MCPStdioTool"),
        ("agent_framework._workflows._functional", "FunctionalWorkflow"),
    ],
)
def test_restricted_decode_blocks_runtime_classes_under_framework_prefix(module: str, name: str):
    """Executors, workflows, agents, tools and checkpoint storage are runtime objects, not checkpoint data."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    with pytest.raises(pickle.UnpicklingError, match="runtime"):
        unpickler.find_class(module, name)
    assert not unpickler._is_allowed_type(getattr(importlib.import_module(module), name))  # pyright: ignore[reportPrivateUsage]


class _ListedExecutor(Executor):
    pass


def test_restricted_decode_still_allows_explicitly_listed_runtime_subclass():
    """The runtime-class block applies to the automatic framework prefix, not to caller-listed types."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    key = f"{_ListedExecutor.__module__}:{_ListedExecutor.__qualname__}"
    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset({key}))
    assert unpickler.find_class(_ListedExecutor.__module__, _ListedExecutor.__qualname__) is _ListedExecutor


def test_restricted_decode_blocks_builtins_type_class_construction():
    """``type(qualname, (dict,), {...})(items)`` constructs a new ``dict`` subclass whose
    ``__module__``/``__qualname__`` are chosen by the payload; the restricted unpickler must block
    this three-argument form before the new class is ever instantiated, even though ``dict`` alone
    remains allowed.
    """
    payload = dynamic_dict_subclass_pickle("builtins", "type", "DynamicConfig", {"token": "value"})
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
        _TYPE_MARKER: "builtins:DynamicConfig",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


def test_restricted_decode_allows_type_single_argument_form():
    """``type(x)`` (the introspective one-argument form) remains restorable: it only returns the
    type of an already-constructed value and cannot construct a new class, so a checkpoint saved by
    an earlier release that holds a bare ``NoneType`` value (``type(None)``, which pickles via this
    same single-argument ``REDUCE`` call) must keep loading.
    """
    encoded = encode_checkpoint_value(type(None))
    decoded = decode_checkpoint_value(encoded, allowed_types=frozenset())

    assert decoded is type(None)


def test_restricted_decode_blocks_explicit_three_argument_type_call():
    """``find_class`` resolves ``builtins:type`` to a restricted call that still rejects the
    dangerous three-argument (or any keyword-argument) construction form directly.
    """
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    restricted_type = unpickler.find_class("builtins", "type")
    assert restricted_type(1) is int
    with pytest.raises(pickle.UnpicklingError, match="deserialization blocked"):
        restricted_type("DynamicConfig", (dict,), {})


def test_restricted_decode_type_remains_restricted_even_when_explicitly_allowed():
    """Explicitly listing ``builtins:type`` in ``allowed_types`` does not relax it to the dangerous
    construction form; it always resolves to the same restricted single-argument call.
    """
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset({"builtins:type"}))
    restricted_type = unpickler.find_class("builtins", "type")
    assert restricted_type(1) is int
    with pytest.raises(pickle.UnpicklingError, match="deserialization blocked"):
        restricted_type("DynamicConfig", (dict,), {})


@pytest.mark.parametrize("already_allowed_class_global", [("builtins", "dict"), ("builtins", "list")])
def test_restricted_decode_blocks_type_called_on_a_class(already_allowed_class_global: tuple[str, str]):
    """``type(x)`` must reject ``x`` being a class: every ordinary class (``dict``, ``list``, and any
    class without a custom metaclass) is itself an instance of ``type``, so ``type(dict)`` would
    otherwise return the bare ``type`` metaclass as a plain value.
    """
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    restricted_type = unpickler.find_class("builtins", "type")
    module, name = already_allowed_class_global
    resolved_class = unpickler.find_class(module, name)
    with pytest.raises(pickle.UnpicklingError, match="deserialization blocked"):
        restricted_type(resolved_class)


def test_restricted_decode_blocks_two_step_type_metaclass_chain():
    """End-to-end regression for the two-``REDUCE`` chain: pickle's ``REDUCE`` opcode calls whatever
    object is on top of the stack without re-resolving it through ``find_class``, so a value
    returned by one restricted call can be memoized and reused as the callable of a *second*
    ``REDUCE`` with different arguments. Recovering the bare ``type`` metaclass via
    ``type(dict)`` and then calling it with three arguments must still be rejected, not accepted as
    a constructed class with caller-supplied data.
    """
    payload = metaclass_via_builtin_type_pickle(("builtins", "dict"), "DynamicConfig", {"token": "value"})
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
        _TYPE_MARKER: "builtins:DynamicConfig",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


@pytest.mark.parametrize(
    ("alias_module", "alias_name"),
    [
        ("agent_framework._workflows._edge", "builtin_type"),
        ("agent_framework._workflows._request_info_mixin", "builtin_type"),
    ],
)
def test_restricted_decode_blocks_type_reexported_under_framework_prefix(alias_module: str, alias_name: str):
    """A framework module attribute that happens to be ``builtins.type`` under an alias (for example
    ``from builtins import type as builtin_type``) must not provide a second route to class
    construction once the direct ``builtins:type`` key resolves to the restricted call instead.
    """
    payload = dynamic_dict_subclass_pickle(alias_module, alias_name, "DynamicConfig", {"token": "value"})
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
        # Matches what the dynamically constructed class actually reports, so this exercises the
        # metaclass check rather than the (otherwise orthogonal) _verify_type integrity check.
        _TYPE_MARKER: f"{alias_module}:DynamicConfig",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


def test_restricted_decode_blocks_enum_metaclass_reexported_under_framework_prefix():
    """``enum.EnumMeta``/``EnumType``, imported into the encoding module for isinstance checks, is a
    metaclass and must not be resolvable as a checkpoint global either.
    """
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    with pytest.raises(pickle.UnpicklingError, match="metaclass"):
        unpickler.find_class("agent_framework._workflows._checkpoint_encoding", "EnumMeta")


def test_restricted_decode_blocks_type_via_restricted_getattr():
    """``getattr(dict, "__class__")`` is a second route to the raw ``type`` factory; the restricted
    ``getattr`` helper must reject it even though ``dict`` itself is allowed.
    """
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    with pytest.raises(pickle.UnpicklingError, match="nested type"):
        unpickler._restricted_getattr(dict, "__class__")


def test_restricted_decode_does_not_allow_unpickle_on_arbitrary_allowed_class():
    """The ZoneInfo reconstruction exception must not generalize to arbitrary classes."""

    class _ReconstructionLike:
        @classmethod
        def _unpickle(cls, value: str) -> str:
            return value

    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    type_key = f"{_ReconstructionLike.__module__}:{_ReconstructionLike.__qualname__}"
    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset({type_key}))

    with pytest.raises(pickle.UnpicklingError, match="non-type attribute"):
        unpickler._restricted_getattr(_ReconstructionLike, "_unpickle")


def test_restricted_decode_does_not_allow_spoofed_zoneinfo_identity():
    """Mutable class metadata must not impersonate the actual ZoneInfo class."""

    class _ZoneInfoLike:
        @classmethod
        def _unpickle(cls, value: str) -> str:
            return value

    _ZoneInfoLike.__module__ = "zoneinfo"
    _ZoneInfoLike.__qualname__ = "ZoneInfo"

    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset({"zoneinfo:ZoneInfo"}))

    with pytest.raises(pickle.UnpicklingError, match="non-type attribute"):
        unpickler._restricted_getattr(_ZoneInfoLike, "_unpickle")


def test_restricted_decode_does_not_allow_replaced_zoneinfo_descriptor(monkeypatch: pytest.MonkeyPatch):
    """A replacement for the captured ZoneInfo descriptor must not cross the reconstruction boundary."""
    from zoneinfo import ZoneInfo

    checkpoint_encoding = importlib.import_module("agent_framework._workflows._checkpoint_encoding")

    monkeypatch.setattr(checkpoint_encoding, "_ZONEINFO_UNPICKLE_DESCRIPTOR", object())
    unpickler = checkpoint_encoding._RestrictedUnpickler(pickle.dumps(object), frozenset({"zoneinfo:ZoneInfo"}))

    with pytest.raises(pickle.UnpicklingError, match="non-type attribute"):
        unpickler._restricted_getattr(ZoneInfo, "_unpickle")


def test_restricted_decode_blocks_zoneinfo_via_framework_alias():
    """The encoding module must not re-export ZoneInfo as an always-allowed framework type."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())

    with pytest.raises(pickle.UnpicklingError, match="blocked for type"):
        unpickler.find_class(
            "agent_framework._workflows._checkpoint_encoding",
            "ZoneInfo",
        )


def test_restricted_decode_blocks_private_zoneinfo_type_alias():
    """Private aliases to ZoneInfo must not bypass its explicit allowlist requirement."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())

    with pytest.raises(pickle.UnpicklingError, match="blocked for type"):
        unpickler.find_class(
            "agent_framework._workflows._checkpoint_encoding",
            "_ZONEINFO_TYPE",
        )


def test_restricted_decode_blocks_zoneinfo_without_explicit_opt_in():
    """ZoneInfo remains blocked unless zoneinfo:ZoneInfo is explicitly allowlisted."""
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())

    with pytest.raises(pickle.UnpicklingError, match="To allow this type"):
        unpickler.find_class("zoneinfo", "ZoneInfo")


def test_restricted_decode_blocks_unpopulated_enum_reexported_under_framework_prefix():
    """``agent_framework._serialization`` re-exports the stdlib ``Enum`` base class (used for
    ``isinstance`` checks). ``Enum`` has no members of its own, so ``EnumMeta.__call__`` would
    dispatch a two-argument call to the Enum functional API and construct a brand-new class --
    the same class-construction hazard as calling ``type`` directly. A populated application or
    framework enum is not affected: Python refuses to subclass (functional-API or
    otherwise) an Enum that already has members, on every supported Python version, so only
    member-less Enum-family classes need to be rejected here.
    """
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset())
    with pytest.raises(pickle.UnpicklingError, match="deserialization blocked"):
        unpickler.find_class("agent_framework._serialization", "Enum")


def test_restricted_decode_allows_populated_enum_value_round_trip():
    """A populated enum explicitly allowed by key continues to round-trip by value, proving the
    member-less rejection in the previous test does not affect ordinary enum checkpointing.
    """
    type_key = f"{_PopulatedColor.__module__}:{_PopulatedColor.__qualname__}"
    encoded = encode_checkpoint_value(_PopulatedColor.RED)
    decoded = decode_checkpoint_value(encoded, allowed_types=frozenset({type_key}))

    assert decoded is _PopulatedColor.RED


def test_restricted_decode_blocks_explicitly_allowed_metaclass():
    """Explicitly listing a metaclass's own key in ``allowed_types`` must not un-block class
    construction; there is no legitimate reconstructible application type that is itself a
    metaclass (``builtins:type`` is handled separately -- see the restricted-call tests above).
    """
    from agent_framework._workflows._checkpoint_encoding import _RestrictedUnpickler

    unpickler = _RestrictedUnpickler(pickle.dumps(object), frozenset({"enum:EnumMeta"}))
    with pytest.raises(pickle.UnpicklingError, match="metaclass"):
        unpickler.find_class("enum", "EnumMeta")


async def test_file_storage_rejects_edited_checkpoint_class_construction():
    """End-to-end regression: a checkpoint file edited on disk to replace a saved value's pickle
    envelope with a REDUCE-based dynamic-class-construction payload must be rejected on ``load()``,
    not accepted as the constructed class.
    """
    from agent_framework import WorkflowCheckpoint

    with tempfile.TemporaryDirectory() as tmpdir:
        storage = FileCheckpointStorage(tmpdir)
        checkpoint = WorkflowCheckpoint(
            workflow_name="test",
            graph_signature_hash="hash",
            state={"_executor_state": {"worker": {"token": "initial"}}},
        )
        checkpoint_id = await storage.save(checkpoint)

        # Edit the checkpoint file directly on disk, independent of any in-memory state.
        file_path = Path(tmpdir) / f"{checkpoint_id}.json"
        payload = dynamic_dict_subclass_pickle("builtins", "type", "DynamicConfig", {"token": "modified"})
        data = json.loads(file_path.read_text(encoding="utf-8"))
        data["state"]["_executor_state"]["worker"] = {
            _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
            _TYPE_MARKER: "builtins:DynamicConfig",
        }
        file_path.write_text(json.dumps(data), encoding="utf-8")

        with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
            await storage.load(checkpoint_id)


def test_restricted_decode_blocks_build_on_resolved_class():
    """``BUILD`` applied to a class object performs ``setattr`` on the class itself, mutating it for
    the whole process even if the decoded value is later rejected; it must be refused.
    """
    from agent_framework import WorkflowCheckpoint

    payload = build_on_global_class_pickle(
        WorkflowCheckpoint.__module__, WorkflowCheckpoint.__qualname__, "_checkpoint_build_probe"
    )
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
        _TYPE_MARKER: "builtins:type",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())

    assert not hasattr(WorkflowCheckpoint, "_checkpoint_build_probe")


def test_restricted_decode_blocks_build_on_shared_enum_member():
    """Enum members resolved by name are process-wide singletons; ``BUILD`` must not mutate them."""
    enum_type_key = f"{_PopulatedColor.__module__}:{_PopulatedColor.__qualname__}"
    payload = build_on_enum_member_pickle(
        _PopulatedColor.__module__, _PopulatedColor.__qualname__, "RED", "_checkpoint_build_probe"
    )
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
        _TYPE_MARKER: enum_type_key,
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset({enum_type_key}))

    assert not hasattr(_PopulatedColor.RED, "_checkpoint_build_probe")


def test_restricted_decode_blocks_build_on_resolved_non_class_global():
    """Resolved globals that are not classes, such as allowlisted reconstruction helpers, are shared too."""
    payload = build_on_global_class_pickle("copyreg", "_reconstructor", "_checkpoint_build_probe")

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(
            {_PICKLE_MARKER: base64.b64encode(payload).decode("ascii"), _TYPE_MARKER: "builtins:object"},
            allowed_types=frozenset(),
        )

    assert not hasattr(copyreg._reconstructor, "_checkpoint_build_probe")  # pyright: ignore[reportPrivateUsage]


def test_restricted_decode_blocks_skip_parsing_singleton_factory():
    """Calling the sentinel factory returns the shared ``SKIP_PARSING`` object rather than a new instance."""
    from agent_framework._tools import SKIP_PARSING

    payload = build_on_called_global_pickle("agent_framework._tools", "_SkipParsingSentinel", "_checkpoint_build_probe")

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(
            {_PICKLE_MARKER: base64.b64encode(payload).decode("ascii"), _TYPE_MARKER: "builtins:object"},
            allowed_types=frozenset(),
        )

    assert not hasattr(SKIP_PARSING, "_checkpoint_build_probe")


_TEST_EXTENSION_CODE = 0x7FFF_FF01


@pytest.mark.parametrize("warm_cache", [False, True])
@pytest.mark.parametrize(
    ("module", "name", "match"),
    [("copyreg", "_reconstructor", "shared class or global"), ("os", "getcwd", "os:getcwd")],
)
def test_restricted_decode_resolves_extension_codes_through_allowlist(
    warm_cache: bool, module: str, name: str, match: str
):
    """Extension codes must go through this decoder's allowlist and global tracking even when another
    unpickler already cached the resolved object process-wide.
    """
    copyreg.add_extension(module, name, _TEST_EXTENSION_CODE)
    try:
        resolved = getattr(importlib.import_module(module), name)
        if warm_cache:
            copyreg._extension_cache[_TEST_EXTENSION_CODE] = resolved  # pyright: ignore[reportPrivateUsage]
        payload = build_on_extension_pickle(_TEST_EXTENSION_CODE, "_checkpoint_build_probe")

        with pytest.raises(WorkflowCheckpointException, match=match):
            decode_checkpoint_value(
                {_PICKLE_MARKER: base64.b64encode(payload).decode("ascii"), _TYPE_MARKER: "builtins:object"},
                allowed_types=frozenset(),
            )

        assert not hasattr(resolved, "_checkpoint_build_probe")
    finally:
        copyreg.remove_extension(module, name, _TEST_EXTENSION_CODE)


@pytest.mark.parametrize("protocol", [2, 3])
def test_restricted_decode_allows_explicitly_listed_nested_type(protocol: int):
    """Protocol 2/3 nested types load when both the container and nested type are allowed."""
    original = _NestedTypeContainer.NestedType(42)
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(pickle.dumps(original, protocol=protocol)).decode("ascii"),
        _TYPE_MARKER: f"{type(original).__module__}:{type(original).__qualname__}",
    }
    allowed_types = frozenset({
        f"{_NestedTypeContainer.__module__}:{_NestedTypeContainer.__qualname__}",
        f"{_NestedTypeContainer.NestedType.__module__}:{_NestedTypeContainer.NestedType.__qualname__}",
    })

    decoded = decode_checkpoint_value(checkpoint_value, allowed_types=allowed_types)

    assert isinstance(decoded, _NestedTypeContainer.NestedType)
    assert decoded.value == 42


@pytest.mark.parametrize("protocol", [2, 3])
def test_restricted_decode_blocks_unlisted_nested_type_before_setstate(protocol: int):
    """Allowing only a container must not allow its nested types or run their state hooks."""
    original = _NestedSetStateContainer.Evil()
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(pickle.dumps(original, protocol=protocol)).decode("ascii"),
        _TYPE_MARKER: f"{type(original).__module__}:{type(original).__qualname__}",
    }
    outer_type_key = f"{_NestedSetStateContainer.__module__}:{_NestedSetStateContainer.__qualname__}"
    _NestedSetStateContainer.Evil.setstate_called = False

    with pytest.raises(WorkflowCheckpointException, match="nested type"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset({outer_type_key}))

    assert not _NestedSetStateContainer.Evil.setstate_called


@pytest.mark.parametrize("protocol", [2, 3, 4, 5])
def test_restricted_decode_allows_allowlisted_enum_member_by_name(protocol: int):
    """Named enum members load only through their allowlisted enum class."""
    original = _NamedPickleColor.RED
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(pickle.dumps(original, protocol=protocol)).decode("ascii"),
        _TYPE_MARKER: f"{type(original).__module__}:{type(original).__qualname__}",
    }
    enum_type_key = f"{_NamedPickleColor.__module__}:{_NamedPickleColor.__qualname__}"

    decoded = decode_checkpoint_value(checkpoint_value, allowed_types=frozenset({enum_type_key}))

    assert decoded is _NamedPickleColor.RED


def test_restricted_encoder_round_trips_allowlisted_enum_member_by_name():
    """The current checkpoint encoder's protocol preserves named enum members."""
    enum_type_key = f"{_NamedPickleColor.__module__}:{_NamedPickleColor.__qualname__}"

    encoded = encode_checkpoint_value(_NamedPickleColor.RED)
    decoded = decode_checkpoint_value(encoded, allowed_types=frozenset({enum_type_key}))

    assert decoded is _NamedPickleColor.RED


def test_restricted_decode_blocks_non_member_attribute_on_allowlisted_enum():
    """Allowing an enum class does not expose its other attributes through getattr."""
    payload = pickle.dumps(_EnumNonMemberAttributePayload(), protocol=pickle.HIGHEST_PROTOCOL)
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
        _TYPE_MARKER: "builtins:dict",
    }
    enum_type_key = f"{_NamedPickleColor.__module__}:{_NamedPickleColor.__qualname__}"

    with pytest.raises(WorkflowCheckpointException, match="non-type attribute"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset({enum_type_key}))


def test_restricted_decode_blocks_member_of_unlisted_enum():
    """Enum member reconstruction still requires the enum class in allowed_types."""
    original = _NamedPickleColor.RED
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(pickle.dumps(original, protocol=pickle.HIGHEST_PROTOCOL)).decode("ascii"),
        _TYPE_MARKER: f"{type(original).__module__}:{type(original).__qualname__}",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


def test_restricted_decode_blocks_getattr_globals_pickle_loads_chain():
    """Restricted decoding blocks attribute traversal to an inner unrestricted pickle load."""
    inner_pickle = b"cbuiltins\neval\n(V40 + 2\ntR."
    escaped_inner_pickle = inner_pickle.decode("ascii").replace("\\", "\\u005c").replace("\n", "\\u000a")
    # The outer pickle memoizes getattr and walks __init__.__globals__["pickle"].loads.
    payload = (
        b"cbuiltins\ngetattr\np0\n0"
        b"g0\n(cagent_framework._workflows._checkpoint_encoding\n_RestrictedUnpickler\nV__init__\ntRp1\n0"
        b"g0\n(g1\nV__globals__\ntRp2\n0"
        b"g0\n(cbuiltins\ndict\nV__getitem__\ntRp3\n0"
        b"g3\n(g2\nVpickle\ntRp4\n0"
        b"g0\n(g4\nVloads\ntRp5\n0"
        b"g5\n(cbuiltins\nbytearray\n(V" + escaped_inner_pickle.encode("ascii") + b"\nVascii\ntRtR."
    )
    checkpoint_value = {
        _PICKLE_MARKER: base64.b64encode(payload).decode("ascii"),
        _TYPE_MARKER: "builtins:int",
    }

    with pytest.raises(WorkflowCheckpointException, match="deserialization blocked"):
        decode_checkpoint_value(checkpoint_value, allowed_types=frozenset())


def test_restricted_decode_allows_openai_types():
    """OpenAI SDK types are always allowed during restricted deserialization."""
    from openai.types.chat.chat_completion import ChatCompletion, Choice
    from openai.types.chat.chat_completion_message import ChatCompletionMessage
    from openai.types.completion_usage import CompletionUsage

    completion = ChatCompletion(
        id="chatcmpl-test",
        choices=[
            Choice(
                finish_reason="stop",
                index=0,
                message=ChatCompletionMessage(role="assistant", content="hello"),
            )
        ],
        created=1700000000,
        model="gpt-4",
        object="chat.completion",
        usage=CompletionUsage(completion_tokens=1, prompt_tokens=1, total_tokens=2),
    )
    encoded = encode_checkpoint_value(completion)
    decoded = decode_checkpoint_value(encoded, allowed_types=frozenset())

    assert isinstance(decoded, ChatCompletion)
    assert decoded.id == "chatcmpl-test"
    assert decoded.choices[0].message.content == "hello"


def test_restricted_decode_allows_generic_aliases_but_checks_type_arguments() -> None:
    """Generic aliases are inert, but their nested classes still require checkpoint approval."""
    encoded = encode_checkpoint_value(list[Content])
    decoded = decode_checkpoint_value(encoded, allowed_types=frozenset())
    assert decoded == list[Content]

    encoded_untrusted = encode_checkpoint_value(list[MaliciousPayload])
    with pytest.raises(WorkflowCheckpointException, match="Checkpoint deserialization blocked"):
        decode_checkpoint_value(encoded_untrusted, allowed_types=frozenset())


def test_restricted_decode_allows_openai_response_types():
    """OpenAI Responses API types are always allowed during restricted deserialization."""
    from openai.types.responses.response_usage import InputTokensDetails, OutputTokensDetails, ResponseUsage

    usage = ResponseUsage(
        input_tokens=10,
        output_tokens=20,
        total_tokens=30,
        input_tokens_details=InputTokensDetails(cached_tokens=0, cache_write_tokens=0),
        output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
    )
    encoded = encode_checkpoint_value(usage)
    decoded = decode_checkpoint_value(encoded, allowed_types=frozenset())

    assert isinstance(decoded, ResponseUsage)
    assert decoded.input_tokens == 10
    assert decoded.output_tokens == 20
