# Copyright (c) Microsoft. All rights reserved.

"""Checkpoint encoding using JSON structure with pickle+base64 for arbitrary data.

This hybrid approach provides:
- Human-readable JSON structure for debugging and inspection of primitives and collections
- Full Python object fidelity via pickle for data values (non-JSON-native types)
- Base64 encoding to embed binary pickle data in JSON strings

When ``allowed_types`` is supplied to :func:`decode_checkpoint_value`, a
``RestrictedUnpickler`` is used that limits which classes may be instantiated
during deserialization.  The default built-in safe set covers common Python
value types (primitives, datetime, uuid, ...), the ``agent_framework`` and
``agent_framework_orchestrations`` data types defined in those packages (runtime objects such as executors,
workflows, agents, tools and checkpoint storage are excluded), and all ``openai.types``
types.  Callers can extend the set by passing additional ``"module:qualname"``
strings.

Security Model
--------------
Checkpoint storage is treated as a **trusted data source**.  The serialization
format uses Python's ``pickle`` module which can execute arbitrary code during
deserialization.  The ``RestrictedUnpickler`` provides a defense-in-depth
allowlist that limits instantiable classes, but it is **not** a security
boundary — certain reconstruction helpers are required for legitimate object
reconstruction and application-defined types can provide custom pickle
behavior.

Developers **must** ensure that:

1. The checkpoint storage backend (file system, Cosmos DB, Azure Blob, Durable
   Functions storage) is access-controlled and not writable by untrusted
   parties.
2. Data flowing into ``decode_checkpoint_value`` originates exclusively from
   the application's own checkpoint storage — never from user-supplied HTTP
   requests, message payloads, or other untrusted sources.
3. The ``allowed_types`` parameter is specified whenever possible to restrict
   the set of reconstructible types to the minimum required by the application.
4. Never pass untrusted external input to ``decode_checkpoint_value``. If you
   must accept external JSON that might contain checkpoint markers, reject or
   sanitize the reserved marker keys first.

The allowlist is a mitigation that reduces attack surface but does not
eliminate the inherent risks of deserializing untrusted pickle data.  Treat
your checkpoint storage with the same access controls you would apply to
application secrets or database credentials.
"""

from __future__ import annotations

import base64
import copyreg
import io
import logging
import pickle  # nosec  # ruff:ignore[suspicious-pickle-import]
import zoneinfo
from collections.abc import Callable
from enum import Enum, EnumMeta
from typing import Any, ClassVar, cast

from ..exceptions import WorkflowCheckpointException

logger = logging.getLogger("agent_framework")

# Application-defined types registered for all restricted checkpoint decoders.
_REGISTERED_CHECKPOINT_TYPE_KEYS: set[str] = set()


def register_checkpoint_type(cls: type[Any]) -> None:
    """Register an application type for restricted checkpoint deserialization.

    Registration applies process-wide to all checkpoint storage backends that
    use :func:`decode_checkpoint_value` with a restricted allowlist, including
    instances created before this function is called.

    Args:
        cls: The application type to permit during checkpoint deserialization.

    Raises:
        TypeError: If ``cls`` is not a class.
    """
    if not isinstance(cls, type):
        raise TypeError("Checkpoint types must be classes.")
    _REGISTERED_CHECKPOINT_TYPE_KEYS.add(_type_to_key(cls))


# Marker to identify pickled values in serialized JSON
_PICKLE_MARKER = "__pickled__"
_TYPE_MARKER = "__type__"
_RESERVED_DICT_KEYS: frozenset[str] = frozenset({
    _PICKLE_MARKER,
    _TYPE_MARKER,
})

# Types that are natively JSON-serializable and don't need pickling
_JSON_NATIVE_TYPES = (str, int, float, bool, type(None))

# Module prefixes for framework-internal types that are always allowed
_FRAMEWORK_MODULE_PREFIXES = (
    "agent_framework.",
    "agent_framework_orchestrations.",
)

# Module prefix for OpenAI SDK types that are always allowed
_OPENAI_MODULE_PREFIX = "openai.types."

# Runtime objects (executors, workflows, agents, tools, checkpoint storage) are never checkpoint data, so they
# are not reconstructible through the automatic framework prefix. Matched against a class's MRO so subclasses
# are covered; types listed explicitly through ``allowed_types`` are unaffected.
_BLOCKED_RUNTIME_BASE_KEYS: frozenset[str] = frozenset({
    "agent_framework._workflows._executor:Executor",
    "agent_framework._workflows._workflow:Workflow",
    "agent_framework._workflows._workflow_builder:WorkflowBuilder",
    "agent_framework._workflows._checkpoint:CheckpointStorage",
    "agent_framework._workflows._checkpoint:InMemoryCheckpointStorage",
    "agent_framework._workflows._checkpoint:FileCheckpointStorage",
    "agent_framework._agents:BaseAgent",
    "agent_framework._tools:FunctionTool",
    "agent_framework._mcp:MCPTool",
    "agent_framework._workflows._functional:FunctionalWorkflow",
})

# Module-level helpers remain blocked even when their package prefix is otherwise auto-allowed.
_BLOCKED_FRAMEWORK_GLOBAL_KEYS: frozenset[str] = frozenset({
    "agent_framework._workflows._checkpoint_encoding:_RestrictedUnpickler",
    "agent_framework._workflows._checkpoint_encoding:_base64_to_unpickle",
    "agent_framework._workflows._checkpoint_encoding:decode_checkpoint_value",
    "agent_framework._workflows._checkpoint_encoding:encode_checkpoint_value",
    "agent_framework._workflows._checkpoint_encoding:ZoneInfo",
    "agent_framework._workflows._checkpoint_encoding:_ZONEINFO_TYPE",
    # Calling this factory returns the shared SKIP_PARSING singleton rather than a new instance.
    "agent_framework._tools:_SkipParsingSentinel",
})

# Built-in globals considered safe for checkpoint deserialization.
# Each entry is a ``module:qualname`` string matching the format produced by
# :func:`_type_to_key`.  These are the globals for which pickle's
# ``find_class`` will be called when unpickling common Python value types.
_BUILTIN_ALLOWED_TYPE_KEYS: frozenset[str] = frozenset({
    # builtins
    "builtins:object",
    "builtins:complex",
    "builtins:range",
    "builtins:slice",
    "builtins:int",
    "builtins:float",
    "builtins:str",
    "builtins:bytes",
    "builtins:bytearray",
    "builtins:bool",
    "builtins:set",
    "builtins:frozenset",
    "builtins:list",
    "builtins:dict",
    "builtins:tuple",
    # Generic aliases only store type expressions; nested globals remain subject to this allowlist.
    "types:GenericAlias",
    # Deliberately absent: "builtins:type". It is resolved separately (see
    # _RESTRICTED_TYPE_GLOBAL_KEYS below) to a call restricted to its introspective one-argument
    # form, because the three-argument form, type(name, bases, namespace), constructs a new class
    # whose __module__/__qualname__ are chosen by the pickle data itself.
    # getattr is used by pickle to reconstruct nested types. find_class
    # substitutes a restricted implementation during unpickling.
    "builtins:getattr",
    # copyreg helpers used by pickle for object reconstruction
    "copyreg:_reconstructor",
    # datetime
    "datetime:datetime",
    "datetime:date",
    "datetime:time",
    "datetime:timedelta",
    "datetime:timezone",
    # uuid
    "uuid:UUID",
    # decimal
    "decimal:Decimal",
    # collections
    "collections:OrderedDict",
    "collections:defaultdict",
    "collections:deque",
    "collections:Counter",
})

_GETATTR_GLOBAL_KEYS: frozenset[str] = frozenset({
    "builtins:getattr",
    # Protocol 2 pickles use Python 2's module name for the same global.
    "__builtin__:getattr",
})

_RESTRICTED_TYPE_GLOBAL_KEYS: frozenset[str] = frozenset({
    "builtins:type",
    # Protocol 2 pickles use Python 2's module name for the same global.
    "__builtin__:type",
})

_ZONEINFO_UNPICKLE_ATTRIBUTE = "_unpickle"
_ZONEINFO_TYPE = zoneinfo.ZoneInfo
_ZONEINFO_UNPICKLE_DESCRIPTOR = _ZONEINFO_TYPE.__dict__["_unpickle"]


def _restricted_type(*args: Any, **kwargs: Any) -> Any:
    """Restrict ``type`` to its introspective one-argument form over a non-class value.

    The three-argument form, ``type(name, bases, namespace)``, constructs a new class whose
    identity is chosen entirely by its arguments -- the same hazard the metaclass and
    unpopulated-enum checks below exist to prevent. Calling the one-argument form on a *value*
    only returns that value's existing class and cannot construct a new one, so restricting to
    that shape keeps checkpoints that hold ``type(None)``/etc. as data restorable. Calling it on a
    *class* is a second route to the same hazard: every ordinary class (``dict``, ``list``,
    ``int``, and any class without a custom metaclass) is itself an instance of ``type``, so
    ``type(dict)`` returns the bare ``type`` object -- the pickle stream could then reuse that
    returned value as the callable of a *second*, unchecked ``REDUCE`` (``find_class`` is never
    consulted for values already on the unpickling stack) to construct an arbitrary class after
    all. Rejecting a class argument closes that route; ``type(x)`` can only return a metaclass
    when ``x`` is itself a class, because only classes are instances of a metaclass.
    """
    if len(args) != 1 or kwargs:
        raise pickle.UnpicklingError(
            "Checkpoint deserialization blocked for 'builtins:type' called to construct a new "
            "class; only the single-argument introspective form is permitted."
        )
    value: object = args[0]
    if isinstance(value, type):
        raise pickle.UnpicklingError(
            "Checkpoint deserialization blocked for 'builtins:type' called on a class; this would "
            "return a metaclass that could be reused to construct an arbitrary class."
        )
    return type(value)


def _is_metaclass(resolved: type) -> bool:
    """Return True if instantiating ``resolved`` would itself construct a new class.

    A metaclass (``type`` or any subclass of it) is a class factory: calling it with
    ``(qualname, bases, namespace)`` creates a brand-new class whose identity is chosen by
    the caller. Checkpoint deserialization must never hand one back, regardless of which
    allowlisted name or prefix was used to reach it, or a pickle could construct a class
    that satisfies any downstream "is this an allowed type" check.
    """
    return issubclass(resolved, type)


def _is_unpopulated_enum(resolved: type) -> bool:
    """Return True if ``resolved`` is an Enum-family class with no members.

    ``EnumMeta.__call__`` dispatches a call with more than one positional argument to the Enum
    functional API, which constructs a brand-new Enum subclass -- the same class-construction
    hazard as calling ``type`` directly. Python refuses to subclass (functional-API or otherwise)
    an Enum that already has members, on every supported Python version, so a populated
    application or framework enum cannot be used this way; only a member-less class (the base
    ``Enum``/``IntEnum``/``Flag``/``IntFlag``/``StrEnum`` classes themselves, or an unusual custom
    subclass with no members) is a reachable class factory and needs to be rejected here.
    """
    return isinstance(resolved, EnumMeta) and len(resolved) == 0


def _is_defined_under_allowed_prefix(resolved: type) -> bool:
    """Return True if ``resolved`` is defined (not merely imported) in an auto-allowed package.

    Pickle names a class by its defining module, so a legitimate checkpoint never reaches a class through a
    re-export. Judging ``resolved.__module__`` rather than the module name in the pickle stream stops a stdlib
    or third-party class that a framework module happens to import from being admitted by the package prefix.
    """
    return resolved.__module__.startswith(_FRAMEWORK_MODULE_PREFIXES) or resolved.__module__.startswith(
        _OPENAI_MODULE_PREFIX
    )


def _is_blocked_runtime_type(resolved: type) -> bool:
    """Return True if ``resolved`` is, or derives from, a framework runtime class."""
    return any(_type_to_key(base) in _BLOCKED_RUNTIME_BASE_KEYS for base in resolved.__mro__)


# The pure-Python unpickler's opcode table and handlers are not part of the typed stdlib surface.
_PY_UNPICKLER: Any = pickle._Unpickler  # pyright: ignore[reportPrivateUsage]


class _RestrictedUnpickler(pickle._Unpickler):  # pyright: ignore[reportPrivateUsage]
    """Unpickler that restricts which classes may be instantiated.

    Only classes whose ``module:qualname`` key appears in the combined allow
    set (built-in safe types + framework types + OpenAI SDK types +
    caller-specified extras) are permitted.  All other classes raise
    :class:`pickle.UnpicklingError`.

    This subclasses the pure-Python unpickler because the C implementation exposes no hook for the
    ``BUILD`` opcode, which would otherwise let a pickle ``setattr`` on shared objects such as classes.
    """

    def __init__(self, data: bytes, allowed_types: frozenset[str]) -> None:
        super().__init__(io.BytesIO(data))
        self._allowed_types = allowed_types
        self._resolved_global_ids: set[int] = set()

    def _load_build(self) -> None:
        # BUILD falls back to setattr when the target has no __setstate__. Applied to a class, an enum
        # member or any other resolved global, that mutates an object shared by the whole process.
        stack: list[Any] = cast(Any, self).stack
        target = stack[-2]  # the state is on top; BUILD applies it to the object beneath
        if isinstance(target, (type, Enum)) or id(target) in self._resolved_global_ids:
            raise pickle.UnpicklingError(
                "Checkpoint deserialization blocked for state applied to a shared class or global object."
            )
        _PY_UNPICKLER.load_build(self)

    dispatch: ClassVar[dict[int, Callable[..., None]]] = {
        **_PY_UNPICKLER.dispatch,
        pickle.BUILD[0]: _load_build,
    }

    def _track_resolved_global(self, resolved: Any) -> Any:
        self._resolved_global_ids.add(id(resolved))
        return resolved

    def get_extension(self, code: int) -> None:
        # The base implementation reuses copyreg's process-wide extension cache, which would skip find_class
        # (and so the allowlist and global tracking) once any decoder had resolved the same code.
        inverted_registry: dict[int, tuple[str, str]] = cast(Any, copyreg)._inverted_registry
        key = inverted_registry.get(code)
        if not key:
            raise pickle.UnpicklingError(f"Checkpoint deserialization blocked for unregistered extension code {code}.")
        cast(Any, self).append(self.find_class(*key))

    def _is_allowed_type(self, resolved: type) -> bool:
        if _is_metaclass(resolved) or _is_unpopulated_enum(resolved):
            return False
        type_key = _type_to_key(resolved)
        return (
            type_key in _BUILTIN_ALLOWED_TYPE_KEYS
            or type_key in self._allowed_types
            or (_is_defined_under_allowed_prefix(resolved) and not _is_blocked_runtime_type(resolved))
        )

    def _restricted_getattr(self, obj: Any, name: str) -> Any:
        """Resolve an allowlisted nested type or named enum member."""
        if not isinstance(obj, type) or not isinstance(name, str):
            raise pickle.UnpicklingError("Checkpoint deserialization blocked for unsafe attribute traversal.")

        resolved = getattr(obj, name)
        if isinstance(resolved, type):
            if not self._is_allowed_type(resolved):
                type_key = _type_to_key(resolved)
                raise pickle.UnpicklingError(
                    f"Checkpoint deserialization blocked for nested type '{type_key}'. "
                    f"Include the nested type in 'allowed_types' before loading the checkpoint."
                )
            return resolved

        # ZoneInfo.__reduce__ uses this bound classmethod reconstruction hook.
        # Permit only this exact stdlib type and hook when ZoneInfo is explicitly allowlisted.
        if (
            obj is _ZONEINFO_TYPE
            and name == _ZONEINFO_UNPICKLE_ATTRIBUTE
            and self._is_allowed_type(obj)
            and getattr(resolved, "__self__", None) is _ZONEINFO_TYPE
            and getattr(resolved, "__name__", None) == _ZONEINFO_UNPICKLE_ATTRIBUTE
            and _ZONEINFO_TYPE.__dict__.get(_ZONEINFO_UNPICKLE_ATTRIBUTE) is _ZONEINFO_UNPICKLE_DESCRIPTOR
        ):
            return resolved

        # enum.pickle_by_enum_name reconstructs a member with getattr(EnumClass, member_name).
        if isinstance(obj, EnumMeta) and self._is_allowed_type(obj):
            members = obj.__members__
            if name in members and members[name] is resolved:
                return resolved

        raise pickle.UnpicklingError(
            f"Checkpoint deserialization blocked for non-type attribute '{obj.__module__}:{obj.__qualname__}.{name}'."
        )

    def find_class(self, module: str, name: str) -> Any:
        return self._track_resolved_global(self._resolve_global(module, name))

    def _resolve_global(self, module: str, name: str) -> Any:
        type_key = f"{module}:{name}"

        if type_key in _BLOCKED_FRAMEWORK_GLOBAL_KEYS:
            raise pickle.UnpicklingError(f"Checkpoint deserialization blocked for type '{type_key}'.")

        if type_key in _GETATTR_GLOBAL_KEYS:
            return self._restricted_getattr

        if type_key in _RESTRICTED_TYPE_GLOBAL_KEYS:
            return _restricted_type

        if type_key in _BUILTIN_ALLOWED_TYPE_KEYS:
            return super().find_class(module, name)  # nosec

        if type_key in self._allowed_types:
            resolved = super().find_class(module, name)  # nosec
            if not isinstance(resolved, type):
                raise pickle.UnpicklingError(f"Checkpoint deserialization blocked for non-type global '{type_key}'.")
            if _is_metaclass(resolved):
                # Explicitly listing a metaclass's own key (e.g. a custom allowed_checkpoint_types entry)
                # would otherwise still hand back a class factory; there is no legitimate reconstructible
                # application type that is itself a metaclass.
                raise pickle.UnpicklingError(f"Checkpoint deserialization blocked for metaclass '{type_key}'.")
            if _is_unpopulated_enum(resolved):
                raise pickle.UnpicklingError(
                    f"Checkpoint deserialization blocked for unpopulated Enum class '{type_key}'."
                )
            return resolved

        if module.startswith(_FRAMEWORK_MODULE_PREFIXES) or module.startswith(_OPENAI_MODULE_PREFIX):
            # Pickle dotted names traverse attributes on an allowed module; keep the prefix allowlist to concrete
            # top-level classes rather than helper callables reachable through module attributes.
            if "." in name:
                raise pickle.UnpicklingError(f"Checkpoint deserialization blocked for type '{type_key}'.")
            resolved = super().find_class(module, name)  # nosec
            if not isinstance(resolved, type):
                raise pickle.UnpicklingError(f"Checkpoint deserialization blocked for non-type global '{type_key}'.")
            if _is_metaclass(resolved):
                # A module can re-export a metaclass under an allowed prefix (for example `type` imported
                # as `from builtins import type as builtin_type`); judge the class itself, not just where
                # the name was found.
                raise pickle.UnpicklingError(f"Checkpoint deserialization blocked for metaclass '{type_key}'.")
            if _is_unpopulated_enum(resolved):
                # Likewise, a module can re-export a member-less Enum-family base class (for example
                # `from enum import Enum`); its functional API constructs a brand-new class the same
                # way calling a metaclass does.
                raise pickle.UnpicklingError(
                    f"Checkpoint deserialization blocked for unpopulated Enum class '{type_key}'."
                )
            if not _is_defined_under_allowed_prefix(resolved):
                # A framework module can import a stdlib or third-party class; the package prefix only
                # covers classes the framework itself defines.
                raise pickle.UnpicklingError(
                    f"Checkpoint deserialization blocked for class '{type_key}' defined outside the allowed packages."
                )
            if _is_blocked_runtime_type(resolved):
                raise pickle.UnpicklingError(
                    f"Checkpoint deserialization blocked for runtime class '{type_key}'. "
                    f"Runtime objects are not checkpoint data."
                )
            return resolved

        raise pickle.UnpicklingError(
            f"Checkpoint deserialization blocked for type '{type_key}'. "
            f"To allow this type, either include its 'module:qualname' key in the "
            f"'allowed_types' set passed to 'decode_checkpoint_value', or add it to "
            f"'allowed_checkpoint_types' on your checkpoint storage "
            f"(for example, 'FileCheckpointStorage.allowed_checkpoint_types')."
        )


def encode_checkpoint_value(value: Any) -> Any:
    """Encode a Python value for checkpoint storage.

    JSON-native types (str, int, float, bool, None) pass through unchanged.
    Collections (dict, list) are recursed with their values encoded.
    All other types (dataclasses, custom objects, datetime, etc.) are pickled
    and stored as base64-encoded strings.

    Args:
        value: Any Python value to encode.

    Returns:
        A JSON-serializable representation of the value.
    """
    return _encode(value)


def decode_checkpoint_value(value: Any, *, allowed_types: frozenset[str] | None = None) -> Any:
    """Decode a value from checkpoint storage.

    Reverses the encoding performed by encode_checkpoint_value.
    Pickled values (identified by _PICKLE_MARKER) are decoded and unpickled.

    Args:
        value: A JSON-deserialized value from checkpoint storage.
        allowed_types: If not ``None``, restrict pickle deserialization to the
            built-in safe set, framework types, and the types listed here.
            Each entry should use ``"module:qualname"`` format — that is, the
            dotted module path followed by a colon and the class
            ``__qualname__``.  For example, given a user-defined class::

                # my_app/models.py
                class MyState: ...

            the corresponding entry would be ``"my_app.models:MyState"``::

                decode_checkpoint_value(
                    data,
                    allowed_types=frozenset({"my_app.models:MyState"}),
                )

            When using :class:`FileCheckpointStorage`, pass the same strings
            via ``allowed_checkpoint_types``::

                storage = FileCheckpointStorage(
                    "/tmp/checkpoints",
                    allowed_checkpoint_types=["my_app.models:MyState"],
                )

            If ``None``, no restriction is applied (backward-compatible
            behavior).

    Returns:
        The original Python value.

    Raises:
        WorkflowCheckpointException: If the unpickled object's type doesn't match
            the recorded type, indicating corruption, if the base64/pickle
            data is malformed, or if a disallowed type is encountered during
            restricted deserialization.
    """
    if allowed_types is not None:
        allowed_types = allowed_types | _REGISTERED_CHECKPOINT_TYPE_KEYS
    return _decode(value, allowed_types=allowed_types)


def _encode(value: Any) -> Any:
    """Recursively encode a value for JSON storage."""
    # JSON-native types pass through
    if isinstance(value, _JSON_NATIVE_TYPES):
        return value

    # Recursively encode dict values (keys become strings). Only plain dicts
    # take the JSON path: subclasses such as ``defaultdict``, ``Counter``, and
    # ``OrderedDict`` carry behavior/type that a plain JSON object cannot
    # represent, so they are pickled to preserve object fidelity.
    if type(value) is dict:
        typed_dict = cast(dict[Any, Any], value)
        # Stringify each key once so reserved-key checks, collision detection, and
        # the encoded mapping all observe the same strings (stateful ``__str__``).
        stringified_items = [(str(k), v) for k, v in typed_dict.items()]
        if any(key in _RESERVED_DICT_KEYS for key, _ in stringified_items):
            return _encode_pickle(value)
        # Distinct Python keys can collapse after str(); pickle those mappings so
        # values are not silently overwritten (for example {1: "a", "1": "b"}).
        if len({key for key, _ in stringified_items}) != len(stringified_items):
            return _encode_pickle(value)
        encoded_dict: dict[str, Any] = {key: _encode(v) for key, v in stringified_items}
        return encoded_dict

    # Recursively encode list items (lists are JSON-native collections).
    # As with dicts, only plain lists take the JSON path so list subclasses
    # keep their type through a round trip.
    if type(value) is list:
        return [_encode(item) for item in value]  # type: ignore

    # Everything else (tuples, sets, dataclasses, custom objects, etc.): pickle and base64 encode
    return _encode_pickle(value)


def _decode(value: Any, *, allowed_types: frozenset[str] | None = None) -> Any:
    """Recursively decode a value from JSON storage."""
    # JSON-native types pass through
    if isinstance(value, _JSON_NATIVE_TYPES):
        return value

    # Handle encoded dicts
    if isinstance(value, dict):
        typed_dict = cast(dict[str, Any], value)
        # Pickled value: decode, unpickle, and verify type
        if _PICKLE_MARKER in typed_dict and _TYPE_MARKER in typed_dict:
            obj = _base64_to_unpickle(cast(str, typed_dict[_PICKLE_MARKER]), allowed_types=allowed_types)
            _verify_type(obj, cast(str, typed_dict.get(_TYPE_MARKER)))
            return obj

        # Regular dict: decode values recursively
        return {k: _decode(v, allowed_types=allowed_types) for k, v in typed_dict.items()}

    # Handle encoded lists
    if isinstance(value, list):
        return [_decode(item, allowed_types=allowed_types) for item in value]  # type: ignore

    return value


def _encode_pickle(value: Any) -> dict[str, str]:
    """Encode a value as a pickle envelope."""
    return {
        _PICKLE_MARKER: _pickle_to_base64(value),
        _TYPE_MARKER: _value_type_to_key(value),
    }


def _verify_type(obj: Any, expected_type_key: str) -> None:
    """Verify that an unpickled object matches its recorded type.

    This is a post-deserialization integrity check that detects accidental
    corruption or type mismatches. It does not prevent arbitrary code execution
    from malicious pickle payloads, since ``pickle.loads()`` has already
    executed by the time this function is called.

    Args:
        obj: The unpickled object.
        expected_type_key: The recorded type key (module:qualname format).

    Raises:
        WorkflowCheckpointException: If the types don't match.
    """
    actual_type_key = _type_to_key(type(obj))  # type: ignore
    if actual_type_key != expected_type_key:
        raise WorkflowCheckpointException(
            f"Type mismatch during checkpoint decoding: "
            f"expected '{expected_type_key}', got '{actual_type_key}'. "
            f"The checkpoint may be corrupted or tampered with."
        )


def _pickle_to_base64(value: Any) -> str:
    """Pickle a value and encode as base64 string."""
    pickled = pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
    return base64.b64encode(pickled).decode("ascii")


def _base64_to_unpickle(encoded: str, *, allowed_types: frozenset[str] | None = None) -> Any:
    """Decode base64 string and unpickle.

    Args:
        encoded: Base64-encoded pickle data.
        allowed_types: If not ``None``, use restricted unpickling that only
            permits built-in safe types, framework types, and the specified
            extra types.

    Raises:
        WorkflowCheckpointException: If the base64 data is corrupted, the pickle
            format is incompatible, or a disallowed type is encountered.
    """
    try:
        pickled = base64.b64decode(encoded.encode("ascii"), validate=True)
        if allowed_types is not None:
            return _RestrictedUnpickler(pickled, allowed_types).load()
        return pickle.loads(pickled)  # nosec  # ruff:ignore[suspicious-pickle-usage]
    except Exception as exc:
        raise WorkflowCheckpointException(f"Failed to decode pickled checkpoint data: {exc}") from exc


def _type_to_key(t: type[Any]) -> str:
    """Convert a type to a module:qualname string."""
    return f"{t.__module__}:{t.__qualname__}"


def _value_type_to_key(value: object) -> str:
    """Convert a value's type to a module:qualname string."""
    return _type_to_key(type(value))
