# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import base64
import copy
import json
import logging
import re
from collections.abc import Mapping, MutableMapping
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time
from enum import Enum
from functools import lru_cache
from typing import Any, ClassVar, Final, Protocol, TypeGuard, TypeVar, cast, runtime_checkable

from typing_extensions import Sentinel

logger = logging.getLogger("agent_framework")

ClassT = TypeVar("ClassT", bound="SerializationMixin")
ProtocolT = TypeVar("ProtocolT", bound="SerializationProtocol")
_JSON_SCALAR_TYPES = (str, int, float, bool, type(None))
_DIRECT_JSON_TYPES = (*_JSON_SCALAR_TYPES, list, dict)
_SKIP_SERIALIZATION: Final = Sentinel("SKIP_SERIALIZATION")

# Regex pattern for converting CamelCase to snake_case
_CAMEL_TO_SNAKE_PATTERN = re.compile(r"(?<!^)(?=[A-Z])")


@runtime_checkable
class SerializationProtocol(Protocol):
    """Protocol for objects that support serialization and deserialization.

    This protocol defines the interface that classes must implement to be compatible
    with the agent framework's serialization system. Any class implementing both
    ``to_dict()`` and ``from_dict()`` methods will automatically satisfy this protocol
    and can be used seamlessly with other serializable components.

    The protocol enables type safety and duck typing for serializable objects,
    ensuring consistent behavior across the framework.

    Examples:
        The framework's ``Message`` class demonstrates the protocol in action:

        .. code-block:: python

            from agent_framework import Message
            from agent_framework._serialization import SerializationProtocol


            # Message implements SerializationProtocol via SerializationMixin
            user_msg = Message(role="user", contents=["What's the weather like today?"])

            # Serialize to dictionary - automatic type identification and nested serialization
            msg_dict = user_msg.to_dict()
            # Result: {
            #     "type": "message",
            #     "role": "user",
            #     "contents": [
            #         {
            #             "type": "text",
            #             "text": "What's the weather like today?",
            #             "additional_properties": {},
            #         }
            #     ],
            #     "additional_properties": {},
            # }

            # Deserialize back to Message instance - automatic type reconstruction
            restored_msg = Message.from_dict(msg_dict)
            print(restored_msg.text)  # "What's the weather like today?"
            print(restored_msg.role)  # "user"

            # Verify protocol compliance (useful for type checking and validation)
            assert isinstance(user_msg, SerializationProtocol)
            assert isinstance(restored_msg, SerializationProtocol)

        The protocol is also implemented by simpler classes like ``Content``:

        .. code-block:: python

            from agent_framework import Content
            from agent_framework._serialization import SerializationProtocol

            # Create a text content item
            content = Content.from_text("The forecast is sunny.")

            # Seamless serialization with type preservation
            content_dict = content.to_dict()  # {"type": "text", "text": "The forecast is sunny.", ...}
            restored_content = Content.from_dict(content_dict)

            # Both satisfy the SerializationProtocol
            assert isinstance(content, SerializationProtocol)
            assert restored_content.text == "The forecast is sunny."

        The protocol ensures consistent serialization behavior across all framework components,
        enabling reliable data persistence, API communication, and object reconstruction
        throughout the agent framework ecosystem.
    """

    def to_dict(self, **kwargs: Any) -> dict[str, Any]:
        """Convert the instance to a dictionary.

        Keyword Args:
            kwargs: Additional keyword arguments for serialization.

        Returns:
            Dictionary representation of the instance.
        """
        ...

    @classmethod
    def from_dict(cls: type[ProtocolT], value: MutableMapping[str, Any], /, **kwargs: Any) -> ProtocolT:
        """Create an instance from a dictionary.

        Args:
            value: Dictionary containing the instance data (positional-only).

        Keyword Args:
            kwargs: Additional keyword arguments for deserialization.

        Returns:
            New instance of the class.
        """
        ...


def is_serializable(value: Any) -> bool:
    """Check if a value is JSON serializable.

    This function tests whether a value can be directly serialized to JSON
    without custom encoding. It checks for basic Python types that have
    direct JSON equivalents.

    Args:
        value: The value to check for JSON serializability.

    Returns:
        True if the value is one of the basic JSON-serializable types
        (str, int, float, bool, None, list, dict), False otherwise.

    Note:
        This function only checks for direct JSON compatibility. Complex objects
        that implement ``SerializationProtocol`` require conversion via ``to_dict()``
        before JSON serialization.
    """
    return isinstance(value, _DIRECT_JSON_TYPES)


@lru_cache(maxsize=128)
def _implements_serialization_protocol(value_type: type[Any]) -> bool:
    """Check structural serialization support once per concrete type."""
    return callable(getattr(value_type, "to_dict", None)) and callable(getattr(value_type, "from_dict", None))


def _is_serialization_protocol(value: Any) -> TypeGuard[SerializationProtocol]:
    """Check whether a value structurally supports framework serialization."""
    if _implements_serialization_protocol(cast(type[Any], type(value))):
        return True
    return callable(getattr(value, "to_dict", None)) and callable(getattr(value, "from_dict", None))


def _serialize_value(
    value: Any,
    *,
    exclude: set[str] | None,
    exclude_none: bool,
    attribute_name: str,
    active_container_ids: set[int] | None = None,
    stringify_dict_keys: bool = False,
) -> Any:
    """Recursively serialize a value while preserving skip semantics.

    Supports JSON-compatible scalars, serializable objects, mappings, and sequences
    including lists and tuples.
    """
    if active_container_ids is None:
        active_container_ids = set()
    if type(value) in _JSON_SCALAR_TYPES:
        return value
    if _is_serialization_protocol(value):
        serialized = value.to_dict(exclude=exclude, exclude_none=exclude_none)
        return _serialize_value(
            serialized,
            exclude=exclude,
            exclude_none=exclude_none,
            attribute_name=attribute_name,
            active_container_ids=active_container_ids,
        )
    if isinstance(value, (list, tuple)):
        value_as_sequence = cast(list[Any] | tuple[Any, ...], value)
        container_id = id(value_as_sequence)
        if container_id in active_container_ids:
            raise ValueError("Circular reference detected")
        active_container_ids.add(container_id)
        try:
            serialized_list: list[Any] = []
            for item in value_as_sequence:
                serialized = _serialize_value(
                    item,
                    exclude=exclude,
                    exclude_none=exclude_none,
                    attribute_name=attribute_name,
                    active_container_ids=active_container_ids,
                )
                if serialized is not _SKIP_SERIALIZATION:
                    serialized_list.append(serialized)
            return serialized_list
        finally:
            active_container_ids.remove(container_id)
    if isinstance(value, dict):
        value_as_dict = cast(dict[Any, Any], value)
        container_id = id(value_as_dict)
        if container_id in active_container_ids:
            raise ValueError("Circular reference detected")
        active_container_ids.add(container_id)
        try:
            serialized_dict: dict[Any, Any] = {}
            for raw_key, item in value_as_dict.items():
                dict_key = str(raw_key) if stringify_dict_keys else raw_key
                if isinstance(item, (datetime, date, time)):
                    serialized_dict[dict_key] = str(item)
                    continue
                serialized = _serialize_value(
                    item,
                    exclude=exclude,
                    exclude_none=exclude_none,
                    attribute_name=attribute_name,
                    active_container_ids=active_container_ids,
                )
                if serialized is not _SKIP_SERIALIZATION:
                    serialized_dict[dict_key] = serialized
            return serialized_dict
        finally:
            active_container_ids.remove(container_id)
    if is_serializable(value):
        return value
    logger.debug(f"Skipping non-serializable value in attribute '{attribute_name}' of type {type(value).__name__}")
    return _SKIP_SERIALIZATION


def _iter_instance_fields(instance: Any) -> dict[str, Any]:
    """Return attributes stored in ``__dict__`` or slots."""
    fields = dict(getattr(instance, "__dict__", {}))
    for cls in type(instance).__mro__:
        slots = cls.__dict__.get("__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)
        for field_name in slots:
            if field_name not in {"__dict__", "__weakref__"} and hasattr(instance, field_name):
                fields[field_name] = getattr(instance, field_name)
    return fields


def get_pickle_state(instance: Any, omitted_fields: set[str]) -> dict[str, Any]:
    """Build pickle state while omitting runtime-only fields."""
    state = _iter_instance_fields(instance)
    for field_name in omitted_fields:
        state.pop(field_name, None)
    return state


def restore_pickle_state(
    instance: Any,
    state: dict[str, Any] | tuple[dict[str, Any], dict[str, Any]],
    omitted_fields: set[str],
) -> None:
    """Restore dict- and slot-backed pickle state."""
    if isinstance(state, tuple):
        dict_state, slot_state = state
        state = {**dict_state, **slot_state}
    for field_name, value in state.items():
        object.__setattr__(instance, field_name, value)
    for field_name in omitted_fields:
        if field_name in _iter_instance_fields(instance) or hasattr(instance, "__dict__"):
            object.__setattr__(instance, field_name, None)


class SerializationMixin:
    """Mixin class providing comprehensive serialization and deserialization capabilities.

    .. note::
        SerializationMixin is in active development. The API may change in future versions
        as we continue to improve and extend its functionality.

    This mixin enables classes to automatically handle complex serialization scenarios
    including nested objects, dependency injection, and type conversion. It provides
    robust support for converting objects to/from dictionaries and JSON strings while
    maintaining object relationships and handling external dependencies.

    **Key Features:**

    - Automatic serialization of nested SerializationProtocol objects
    - Support for lists and dictionaries containing serializable objects
    - Dependency injection system for non-serializable external dependencies
    - Flexible exclusion of fields from serialization
    - Type-safe deserialization with automatic type conversion

    **Constructor Pattern for Nested Objects:**

    Classes using this mixin should handle ``MutableMapping`` inputs in their ``__init__`` method
    for any parameters that expect ``SerializationMixin`` or ``SerializationProtocol`` instances.
    This enables automatic conversion of dictionaries to proper object instances during deserialization.

    **Dependency Injection System:**

    The mixin supports injecting external dependencies (like database connections, API clients,
    or configuration objects) that shouldn't be serialized but are needed at runtime.
    Fields marked in ``INJECTABLE`` are excluded during serialization and can be provided
    during deserialization via the ``dependencies`` parameter.

    Examples:
        **Nested object serialization:**

        .. code-block:: python

            from agent_framework import Message
            from agent_framework._sessions import AgentSession


            # AgentSession uses SerializationMixin for state serialization
            session = AgentSession(session_id="test")

            # Serialization produces a clean dict representation
            session_dict = session.to_dict()

            # Reconstruction from dictionaries
            restored = AgentSession.from_dict(session_dict)

        **Framework tools with exclusion patterns:**

        .. code-block:: python

            from agent_framework import FunctionTool


            def get_weather(location: str) -> str:
                return f"Weather in {location}: 72°F"


            # FunctionTool lists "additional_properties" in DEFAULT_EXCLUDE and "func" in INJECTABLE
            weather_tool = FunctionTool(
                name="get_weather",
                description="Get weather information",
                func=get_weather,
                additional_properties={"version": "1.0"},
            )

            # Serialization keeps the tool definition but leaves out excluded and injectable fields
            tool_dict = weather_tool.to_dict()
            # Result: {
            #     "type": "function_tool",
            #     "name": "get_weather",
            #     "description": "Get weather information",
            #     "approval_mode": "never_require",
            #     "input_model": {...},
            #     ...
            #     # additional_properties and func excluded
            # }

        **Agent framework with injectable dependencies:**

        .. code-block:: python

            from agent_framework import BaseAgent


            class CustomAgent(BaseAgent):
                \"\"\"Custom agent extending BaseAgent with additional functionality.\"\"\"

                # Inherits DEFAULT_EXCLUDE = {"additional_properties"} from BaseAgent

                def __init__(self, **kwargs):
                    kwargs.setdefault("name", "custom-agent")
                    kwargs.setdefault("description", "A custom agent")
                    super().__init__(**kwargs)

                    # additional_properties stores runtime configuration but isn't serialized
                    self.additional_properties.update({
                        "runtime_context": {...},
                        "session_data": {...}
                    })


            agent = CustomAgent()

            # Serialization captures agent configuration but excludes runtime data
            agent_dict = agent.to_dict()
            # Result: {
            #     "type": "custom_agent",
            #     "id": "...",
            #     "name": "custom-agent",
            #     "description": "A custom agent",
            #     "context_providers": []
            #     # additional_properties excluded
            # }

            # Agent can be reconstructed with the same configuration
            restored_agent = CustomAgent.from_dict(agent_dict)

        This approach enables the agent framework to maintain clean separation between
        persistent configuration and transient runtime state, allowing agents and tools
        to be serialized for storage or transmission while preserving their functionality.
    """

    DEFAULT_EXCLUDE: ClassVar[set[str]] = set()
    INJECTABLE: ClassVar[set[str]] = set()
    _SHALLOW_COPY_FIELDS: ClassVar[set[str]] = {"raw_representation"}
    _PICKLE_OMIT_FIELDS: ClassVar[set[str]] = {"raw_representation"}

    def __copy__(self) -> SerializationMixin:
        """Create a shallow copy without invoking pickle state hooks."""
        cls = type(self)
        result = cls.__new__(cls)
        for field_name, value in _iter_instance_fields(self).items():
            object.__setattr__(result, field_name, value)
        return result

    def __deepcopy__(self, memo: dict[int, Any]) -> SerializationMixin:
        """Create a deep copy, preserving ``_SHALLOW_COPY_FIELDS`` by reference.

        Fields listed in ``_SHALLOW_COPY_FIELDS`` may contain LLM SDK objects
        (e.g., proto/gRPC responses) that are not safe to deep-copy.  They are
        kept as shallow references in the copy; all other attributes are
        deep-copied normally.
        """
        cls = type(self)
        result = cls.__new__(cls)
        memo[id(self)] = result
        for k, v in _iter_instance_fields(self).items():
            if k in cls._SHALLOW_COPY_FIELDS:
                object.__setattr__(result, k, v)
            else:
                object.__setattr__(result, k, copy.deepcopy(v, memo))
        return result

    def __getstate__(self) -> dict[str, Any]:
        """Return pickle state without runtime-only shallow-copy fields."""
        return get_pickle_state(self, self._PICKLE_OMIT_FIELDS)

    def __setstate__(self, state: dict[str, Any] | tuple[dict[str, Any], dict[str, Any]]) -> None:
        """Restore pickle state and reset runtime-only shallow-copy fields."""
        restore_pickle_state(self, state, self._PICKLE_OMIT_FIELDS)

    def to_dict(self, *, exclude: set[str] | None = None, exclude_none: bool = True) -> dict[str, Any]:
        """Convert the instance and any nested objects to a dictionary.

        This method performs deep serialization, automatically converting nested
        ``SerializationProtocol`` objects, lists, and dictionaries containing
        serializable objects. Non-serializable objects are skipped with debug logging.

        Fields marked in ``DEFAULT_EXCLUDE`` and ``INJECTABLE`` are automatically
        excluded from the output, as are any private attributes (starting with '_').

        Keyword Args:
            exclude: Additional field names to exclude from serialization beyond
                    the default exclusions (``DEFAULT_EXCLUDE`` and ``INJECTABLE``).
            exclude_none: Whether to exclude None values from the output. When True,
                         None values are omitted from the dictionary. Defaults to True.

        Returns:
            Dictionary representation of the instance including a 'type' field
            for type identification during deserialization (unless 'type' is excluded).
        """
        # Combine exclude sets
        combined_exclude = set(self.DEFAULT_EXCLUDE)
        if exclude:
            combined_exclude.update(exclude)
        combined_exclude.update(self.INJECTABLE)

        # Get all instance attributes
        result: dict[str, Any] = {} if "type" in combined_exclude else {"type": self._get_type_identifier()}
        for key, value in self.__dict__.items():
            if key not in combined_exclude and not key.startswith("_"):
                if exclude_none and value is None:
                    continue
                serialized = _serialize_value(
                    value,
                    exclude=exclude,
                    exclude_none=exclude_none,
                    attribute_name=key,
                    stringify_dict_keys=isinstance(value, dict),
                )
                if serialized is not _SKIP_SERIALIZATION:
                    result[key] = serialized

        return result

    def to_json(self, *, exclude: set[str] | None = None, exclude_none: bool = True, **kwargs: Any) -> str:
        """Convert the instance to a JSON string.

        This is a convenience method that calls ``to_dict()`` and then serializes
        the result using ``json.dumps()``. All the same serialization rules apply
        as in ``to_dict()``, including automatic exclusion of injectable dependencies
        and deep serialization of nested objects.

        Keyword Args:
            exclude: Additional field names to exclude from serialization.
            exclude_none: Whether to exclude None values from the output. Defaults to True.
            **kwargs: Additional keyword arguments passed through to ``json.dumps()``.
                     Common options include ``indent`` for pretty-printing and
                     ``ensure_ascii`` for Unicode handling.

        Returns:
            JSON string representation of the instance.
        """
        return json.dumps(self.to_dict(exclude=exclude, exclude_none=exclude_none), **kwargs)

    @classmethod
    def from_dict(
        cls: type[ClassT], value: MutableMapping[str, Any], /, *, dependencies: MutableMapping[str, Any] | None = None
    ) -> ClassT:
        """Create an instance from a dictionary with optional dependency injection.

        This method reconstructs an object from its dictionary representation, automatically
        handling type conversion and dependency injection. It supports three patterns of
        dependency injection to handle different scenarios where external dependencies
        need to be provided at deserialization time.

        Args:
            value: The dictionary containing the instance data (positional-only).
                   Must include a 'type' field matching the class type identifier.

        Keyword Args:
            dependencies: A nested dictionary mapping type identifiers to their injectable dependencies.
                The structure varies based on injection pattern:

                - **Simple injection**: ``{"<type>": {"<parameter>": value}}``
                - **Dict parameter injection**: ``{"<type>": {"<dict-parameter>": {"<key>": value}}}``
                - **Instance-specific injection**: ``{"<type>": {"<field>:<value>": {"<parameter>": value}}}``

        Returns:
            New instance of the class with injected dependencies.

        Raises:
            ValueError: If the 'type' field in the data doesn't match the class type identifier.

        Examples:
            **Simple Client Injection** - OpenAI client dependency injection:

            .. code-block:: python

                from agent_framework.openai import OpenAIChatClient
                from openai import AsyncOpenAI


                # OpenAI chat client requires an AsyncOpenAI client instance.
                # The client dependency is excluded from serialization.

                # Serialized data contains only the model configuration
                client_data = {
                    "type": "open_a_i_chat_client",
                    "model": "gpt-4o-mini",
                    # client is excluded from serialization
                }

                # Provide the OpenAI client during deserialization through the
                # constructor's ``async_client`` parameter
                openai_client = AsyncOpenAI(api_key="your-api-key")
                dependencies = {"open_a_i_chat_client": {"async_client": openai_client}}

                # The chat client is reconstructed with the OpenAI client injected
                client = OpenAIChatClient.from_dict(client_data, dependencies=dependencies)
                # Now ready to make API calls with the injected client

            **Function Injection for Tools** - FunctionTool runtime dependency:

            .. code-block:: python

                from agent_framework import FunctionTool
                from typing import Annotated


                # Define a function to be wrapped
                async def get_current_weather(location: Annotated[str, "The city name"]) -> str:
                    # In real implementation, this would call a weather API
                    return f"Current weather in {location}: 72°F and sunny"


                # FunctionTool has INJECTABLE = {"func"}
                function_data = {
                    "type": "function_tool",
                    "name": "get_weather",
                    "description": "Get current weather for a location",
                    # func is excluded from serialization
                }

                # Inject the actual function implementation during deserialization
                dependencies = {"function_tool": {"func": get_current_weather}}

                # Reconstruct the FunctionTool with the callable injected
                weather_func = FunctionTool.from_dict(function_data, dependencies=dependencies)
                # The function is now callable and ready for agent use

            **Instance-Specific Injection** - Different functions for different tools:

            .. code-block:: python

                from agent_framework import FunctionTool


                async def get_current_weather(location: str) -> str:
                    return f"Current weather in {location}: 72°F and sunny"


                async def get_forecast(location: str) -> str:
                    return f"Tomorrow in {location}: 68°F and cloudy"


                # "<field>:<value>" keys select the instance that receives each dependency
                dependencies = {
                    "function_tool": {
                        "name:get_weather": {"func": get_current_weather},
                        "name:get_forecast": {"func": get_forecast},
                    }
                }

                weather_tool = FunctionTool.from_dict(
                    {"type": "function_tool", "name": "get_weather", "description": "Current weather"},
                    dependencies=dependencies,
                )
                forecast_tool = FunctionTool.from_dict(
                    {"type": "function_tool", "name": "get_forecast", "description": "Weather forecast"},
                    dependencies=dependencies,
                )
                # Each tool is reconstructed with its own function

            This injection system allows the agent framework to maintain clean separation
            between serializable configuration and runtime dependencies like API clients,
            functions, and execution contexts that cannot or should not be persisted.
        """
        if dependencies is None:
            dependencies = {}

        # Resolve the expected identifier from the class, not the payload:
        # reading it from `value` makes the mismatch check tautological, so
        # any supplied 'type' would silently match itself.
        type_id = cls._get_type_identifier()

        if (supplied_type := value.get("type")) and supplied_type != type_id:
            raise ValueError(f"Type mismatch: expected '{type_id}', got '{supplied_type}'")

        # Create a copy of the value dict to work with, filtering out the 'type' key
        kwargs = {k: v for k, v in value.items() if k != "type"}

        # Process dependencies using dict-based structure
        type_deps = dependencies.get(type_id, {})
        for dep_key, dep_value in type_deps.items():
            # Check if this is an instance-specific dependency (field:name format)
            if ":" in dep_key:
                field, name = dep_key.split(":", 1)
                # Only apply if the instance matches
                if kwargs.get(field) == name and isinstance(dep_value, dict):
                    # Apply instance-specific dependencies
                    for raw_param_name, param_value in dep_value.items():  # pyright: ignore[reportUnknownVariableType]
                        param_name = str(raw_param_name)  # pyright: ignore[reportUnknownArgumentType]
                        if param_name not in cls.INJECTABLE:
                            logger.debug(
                                f"Dependency '{param_name}' for type '{type_id}' is not in INJECTABLE set. "
                                f"Available injectable parameters: {cls.INJECTABLE}"
                            )
                        # Handle nested dict parameters
                        if (
                            isinstance(param_value, dict)
                            and param_name in kwargs
                            and isinstance(kwargs[param_name], dict)
                        ):
                            kwargs[param_name] = {**kwargs[param_name], **param_value}
                        else:
                            kwargs[param_name] = param_value
            else:
                # Regular parameter dependency
                if dep_key not in cls.INJECTABLE:
                    logger.debug(
                        f"Dependency '{dep_key}' for type '{type_id}' is not in INJECTABLE set. "
                        f"Available injectable parameters: {cls.INJECTABLE}"
                    )
                # Handle dict parameters - merge if both are dicts
                if isinstance(dep_value, dict) and dep_key in kwargs and isinstance(kwargs[dep_key], dict):
                    kwargs[dep_key] = {**kwargs[dep_key], **dep_value}
                else:
                    kwargs[dep_key] = dep_value

        return cls(**kwargs)

    @classmethod
    def from_json(cls: type[ClassT], value: str, /, *, dependencies: MutableMapping[str, Any] | None = None) -> ClassT:
        """Create an instance from a JSON string.

        This is a convenience method that parses the JSON string using ``json.loads()``
        and then calls ``from_dict()`` to reconstruct the object. All dependency injection
        capabilities are available through the ``dependencies`` parameter.

        Args:
            value: The JSON string containing the instance data (positional-only).
                   Must be valid JSON that deserializes to a dictionary with a 'type' field.

        Keyword Args:
            dependencies: A nested dictionary mapping type identifiers to their injectable dependencies.
                         See :meth:`from_dict` for detailed structure and examples of the three
                         injection patterns (simple, dict parameter, and instance-specific).

        Returns:
            New instance of the class with any specified dependencies injected.

        Raises:
            json.JSONDecodeError: If the JSON string is malformed.
            ValueError: If the parsed data doesn't contain a valid 'type' field.
        """
        data = json.loads(value)
        return cls.from_dict(data, dependencies=dependencies)

    @classmethod
    def _get_type_identifier(cls, value: Mapping[str, Any] | None = None) -> str:
        """Get the type identifier for this class.

        The type identifier is used in serialized data to enable proper deserialization.
        It follows a priority order to determine the identifier:

        1. If ``value`` contains a 'type' field, return that value (for ``from_dict``)
        2. If the class has a ``type`` attribute, use that value (instance-level)
        3. If the class has a ``TYPE`` attribute, use that value (class-level constant)
        4. Otherwise, convert the class name to snake_case as fallback

        Args:
            value: Optional mapping containing serialized data that may have a 'type' field.

        Returns:
            Type identifier string used for serialization and dependency injection mapping.
        """
        # for from_dict
        if value and (type_ := value.get("type")) and isinstance(type_, str):
            return type_
        # for todict when defined per instance
        if (type_ := getattr(cls, "type", None)) and isinstance(type_, str):
            return type_
        # for both when defined on class.
        if (type_ := getattr(cls, "TYPE", None)) and isinstance(type_, str):
            return type_
        # Fallback and default
        # Convert class name to snake_case
        return _CAMEL_TO_SNAKE_PATTERN.sub("_", cls.__name__).lower()


def make_json_safe(obj: Any) -> Any:
    """Recursively convert an object to a JSON-serializable form.

    Handles dataclasses, Pydantic models, objects with ``to_dict``/``dict``/``__dict__``,
    enum members (as their values), datetimes, bytes (base64), lists, dicts, and primitives.
    Falls back to ``str()`` for any remaining non-serializable value so that ``json.dumps``
    never raises a ``TypeError``.

    Args:
        obj: Object to make JSON safe.

    Returns:
        A JSON-serializable version of the object.
    """
    if isinstance(obj, _JSON_SCALAR_TYPES):
        return obj
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, (bytes, bytearray)):
        return base64.b64encode(bytes(obj)).decode("ascii")
    if is_dataclass(obj) and not isinstance(obj, type):
        return make_json_safe(asdict(obj))
    if type(obj) is dict:
        return {str(key): make_json_safe(value) for key, value in obj.items()}  # type: ignore[misc]
    if type(obj) in (list, tuple):
        return [make_json_safe(item) for item in obj]  # type: ignore[misc]
    if callable(getattr(obj, "model_dump", None)):
        try:
            return make_json_safe(obj.model_dump())  # type: ignore[no-any-return]
        except TypeError:
            pass
    if callable(getattr(obj, "to_dict", None)):
        try:
            return make_json_safe(obj.to_dict())  # type: ignore[no-any-return]
        except TypeError:
            pass
    if callable(getattr(obj, "dict", None)):
        try:
            return make_json_safe(obj.dict())  # type: ignore[no-any-return]
        except TypeError:
            pass
    if isinstance(obj, Enum):
        # After the serializer hooks, so an enum that defines one keeps it. A plain Enum member
        # is not a scalar, and its ``__dict__`` points back at the enum class, so the generic
        # fallback below would recurse until RecursionError.
        return make_json_safe(obj.value)
    if isinstance(obj, dict):
        return {str(key): make_json_safe(value) for key, value in obj.items()}  # type: ignore[misc]
    if isinstance(obj, (list, tuple)):
        return [make_json_safe(item) for item in obj]  # type: ignore[misc]
    if hasattr(obj, "__dict__"):
        return {key: make_json_safe(value) for key, value in vars(obj).items()}
    return str(obj)
