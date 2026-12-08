# Copyright (c) Microsoft. All rights reserved.

"""Agent Skills provider, models, and discovery utilities.

Defines the core data model classes for the agent skills system:

- **Skills:** :class:`Skill` (abstract base), :class:`InlineSkill` (code-defined),
  :class:`ClassSkill` (class-based), and :class:`FileSkill` (filesystem-backed).
- **Resources:** :class:`SkillResource` (abstract base), :class:`InlineSkillResource`
  (static content or callable).
- **Scripts:** :class:`SkillScript` (abstract base), :class:`InlineSkillScript`
  (in-process callable), and :class:`FileSkillScript` (file-path-backed).
- **Sources:** :class:`SkillsSource` (abstract base for custom skill origins).
- **Runner:** :class:`SkillScriptRunner` (protocol for executing file-based scripts).
- **Provider:** :class:`SkillsProvider` which implements the
  progressive-disclosure pattern from the
  `Agent Skills specification <https://agentskills.io/>`_:

1. **Advertise** — skill names and descriptions are injected into the system prompt.
2. **Load** — the full SKILL.md body is returned via the ``load_skill`` tool.
3. **Read resources** — supplementary content is returned on demand via
   the ``read_skill_resource`` tool.

Skills can come from different sources:

- **File-based** — discovered by scanning configured directories for ``SKILL.md`` files.
  Represented as :class:`FileSkill` instances.
- **Code-defined** — created as :class:`InlineSkill` instances in Python code,
  with optional callable resources attached via the ``@skill.resource`` decorator.
- **Class-based** — created by subclassing :class:`ClassSkill` to define
  self-contained, reusable skill types with ``create_resource()`` and
  ``create_script()`` factory methods.
- **Custom sources** — any :class:`SkillsSource` implementation that provides
  skills from arbitrary origins (REST APIs, databases, etc.).

Multiple sources can be composed using :class:`AggregatingSkillsSource`,
:class:`FilteringSkillsSource`, :class:`DeduplicatingSkillsSource`, and
:class:`CachingSkillsSource`.

**Security:** file-based skill metadata is XML-escaped before prompt injection, and
file-based resource reads are guarded against path traversal and symlink escape.
Only use skills from trusted sources.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import io
import json
import logging
import math
import os
import re
import secrets
import time
import weakref
import zipfile
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from functools import lru_cache, partial
from html import escape as xml_escape
from itertools import takewhile
from pathlib import Path, PurePosixPath
from types import UnionType
from typing import (
    IO,
    TYPE_CHECKING,
    Any,
    ClassVar,
    Final,
    Protocol,
    TypeAlias,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
    get_type_hints,
    runtime_checkable,
)
from urllib.parse import quote, unquote, urlsplit

import yaml
from typing_extensions import Sentinel
from yaml.events import (
    AliasEvent,
    DocumentEndEvent,
    DocumentStartEvent,
    Event,
    MappingEndEvent,
    MappingStartEvent,
    ScalarEvent,
    SequenceEndEvent,
    SequenceStartEvent,
    StreamEndEvent,
    StreamStartEvent,
)
from yaml.nodes import MappingNode, Node, ScalarNode

from ._feature_stage import ExperimentalFeature, experimental
from ._filesystem import _is_link_or_reparse_point  # pyright: ignore[reportPrivateUsage]
from ._mcp import (
    _DEFAULT_MCP_DISCOVERY_MAX_ITEMS,  # pyright: ignore[reportPrivateUsage]
    _DEFAULT_MCP_DISCOVERY_MAX_PAGES,  # pyright: ignore[reportPrivateUsage]
    _as_mcp_connection,  # pyright: ignore[reportPrivateUsage]
    _log_mcp_exception,  # pyright: ignore[reportPrivateUsage]
    _MCPConnection,  # pyright: ignore[reportPrivateUsage]
)
from ._middleware import FunctionInvocationContext
from ._sessions import ContextProvider
from ._telemetry import FeatureIndex, mark_feature_used
from ._tools import (
    _FRESH_APPROVAL_BINDING_KEY,  # pyright: ignore[reportPrivateUsage]
    _FUNCTION_RESULT_CARRIER_CONTEXT_KEY,  # pyright: ignore[reportPrivateUsage]
    ApprovalMode,
    FunctionTool,
    _ApprovalTargetChanged,  # pyright: ignore[reportPrivateUsage]
    _FunctionResultAdapter,  # pyright: ignore[reportPrivateUsage]
    _FunctionResultCarrier,  # pyright: ignore[reportPrivateUsage]
    _set_approval_binder,  # pyright: ignore[reportPrivateUsage]
    _verify_approval_binding,  # pyright: ignore[reportPrivateUsage]
)
from ._types import SKILL_CONTEXT_NAME_KEY

if TYPE_CHECKING:
    from mcp import Client, ClientSession
    from mcp.shared.skills import Skill as MCPListedSkill
    from mcp.shared.skills import SkillResource as MCPListedSkillResource
    from mcp.types import ReadResourceResult

    from ._agents import SupportsAgentRun
    from ._sessions import AgentSession, SessionContext
    from ._types import Content

logger = logging.getLogger(__name__)

# Distinguish an omitted keyword from an explicit application ``context=None``.
_UNSET_CONTEXT: Any = Sentinel("_UNSET_CONTEXT")

# region Models


SkillScriptArgumentParser: TypeAlias = Callable[[dict[str, Any] | list[str] | str | None], dict[str, Any] | None]
"""Callable that converts raw script arguments before an inline script runs.

The parser receives the raw ``args`` value supplied by the agent/LLM (a
``dict`` of named arguments, a ``list[str]`` of positional arguments, a
``str`` for backends that send arguments as an unparsed JSON string, or
``None``) and returns the named keyword arguments to pass to the inline
script callable: a ``dict`` (or ``None`` for no arguments).  Inline scripts
bind arguments by keyword name, so the parser must normalize whatever shape
it receives into a ``dict`` or ``None``.

When no parser is configured, inline scripts use the raw value unchanged.
This hook lets callers plug in their own argument conversion logic to support
backends (for example, vLLM and some OpenAI-compatible servers) that encode
tool-call arguments as a JSON string instead of a JSON object.
"""


class SkillResource(ABC):
    """Abstract base class for supplementary content attached to a skill.

    A resource provides data that an agent can retrieve on demand.
    Concrete implementations handle either static/callable content
    or file-backed content read from disk.

    Attributes:
        name: Resource identifier.
        description: Optional human-readable summary, or ``None``.
    """

    def __init__(
        self,
        *,
        name: str,
        description: str | None = None,
    ) -> None:
        """Initialize a SkillResource.

        Args:
            name: Identifier for this resource (e.g. ``"reference"``, ``"get-schema"``).
            description: Optional human-readable summary shown when advertising the resource.
        """
        if not name or not name.strip():
            raise ValueError("Resource name cannot be empty.")

        self.name = name
        self.description = description

    @abstractmethod
    async def read(self, **kwargs: Any) -> Any:
        """Read the resource content.

        Args:
            **kwargs: Runtime keyword arguments forwarded to resource
                functions that accept ``**kwargs``.

        Returns:
            The resource content (any type).
        """


class InlineSkillResource(SkillResource):
    """A code-defined skill resource backed by static content or a callable.

    Holds either a static ``content`` string or a ``function`` that produces
    content dynamically (sync or async).  Exactly one must be provided.

    Attributes:
        name: Resource identifier.
        description: Optional human-readable summary, or ``None``.
        content: Static content string, or ``None`` if backed by a callable.
        function: Callable that returns content, or ``None`` if backed by static content.

    Examples:
        Static resource:

        .. code-block:: python

            InlineSkillResource(name="reference", content="Static docs here...")

        Callable resource:

        .. code-block:: python

            InlineSkillResource(name="schema", function=get_schema_func)
    """

    def __init__(
        self,
        *,
        name: str,
        description: str | None = None,
        content: str | None = None,
        function: Callable[..., Any] | None = None,
    ) -> None:
        """Initialize an InlineSkillResource.

        Args:
            name: Identifier for this resource (e.g. ``"reference"``, ``"get-schema"``).
            description: Optional human-readable summary shown when advertising the resource.
            content: Static content string.  Mutually exclusive with *function*.
            function: Callable (sync or async) that returns content on demand.
                May return any type; the value is passed through as-is.
                Mutually exclusive with *content*.
        """
        super().__init__(name=name, description=description)

        if content is None and function is None:
            raise ValueError(f"Resource '{name}' must have either content or function.")
        if content is not None and function is not None:
            raise ValueError(f"Resource '{name}' must have either content or function, not both.")

        self.content = content
        self.function = function

        # Precompute whether the function accepts **kwargs to avoid
        # repeated inspect.signature() calls on every invocation.
        self._accepts_kwargs: bool = False
        if function is not None:
            sig = inspect.signature(function)
            self._accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    async def read(self, **kwargs: Any) -> Any:
        """Read the resource content.

        Returns static ``content`` directly.  For callable resources,
        invokes the function (awaiting if async) and returns the result.

        Args:
            **kwargs: Runtime keyword arguments forwarded to resource
                functions that accept ``**kwargs``.

        Returns:
            The resource content (any type).
        """
        if self.content is not None:
            return self.content

        func = cast(Callable[..., Any], self.function)
        result = func(**kwargs) if self._accepts_kwargs else func()
        if inspect.isawaitable(result):
            return await result
        return result


@dataclass(frozen=True)
class _SkillPathScope:
    """The path trust boundary of a discovered file-backed skill.

    Pairs the host-configured discovery root with the skill directory found at or
    beneath it. The root is retained so that a file can be revalidated immediately
    before use against every directory from the root down to the file, rather than
    only the segments below the skill directory. Without the root, a skill directory
    (or a directory between it and the root) that was swapped for a link after
    discovery would never be inspected.

    The configured root itself is never inspected: the host chose it explicitly, so it
    defines the trust boundary rather than sitting inside it, and it is allowed to be a link.

    Containment is enforced here rather than at use time so that a mismatched pair fails
    at construction, and so that every later check can rely on the invariant.

    Attributes:
        trusted_root: Absolute path of the host-configured discovery root.
        skill_dir: Absolute path of the skill directory, at or beneath ``trusted_root``.

    Raises:
        ValueError: If ``skill_dir`` does not reside at or beneath ``trusted_root``.
    """

    trusted_root: str
    skill_dir: str

    def __post_init__(self) -> None:
        within_root = FileSkillsSource._is_path_within_directory(  # pyright: ignore[reportPrivateUsage]
            os.path.normpath(self.skill_dir),
            os.path.normpath(self.trusted_root),
        )
        if not within_root:
            raise ValueError(
                f"skill_dir '{self.skill_dir}' must reside at or beneath trusted_root '{self.trusted_root}'."
            )


class _FileSkillResource(SkillResource):
    """A file-path-backed skill resource that reads content from disk.

    Stores a pre-resolved absolute file path and reads content directly,
    consistent with the sibling :class:`FileSkillScript`.

    Attributes:
        name: Resource identifier (relative path within the skill directory).
        description: Optional human-readable summary, or ``None``.
        full_path: Absolute path to the resource file.
    """

    def __init__(
        self,
        *,
        name: str,
        full_path: str,
        description: str | None = None,
        scope: _SkillPathScope | None = None,
    ) -> None:
        """Initialize a _FileSkillResource.

        Args:
            name: Relative path of the resource within the skill directory.
            full_path: Absolute path to the resource file.
            description: Optional human-readable summary.
            scope: Trusted path scope used to revalidate discovered resources before reading.

        Raises:
            ValueError: If ``full_path`` is empty.
        """
        super().__init__(name=name, description=description)

        if not full_path or not full_path.strip():
            raise ValueError("full_path cannot be empty.")

        self.full_path = full_path
        self._scope = scope

    async def read(self, **kwargs: Any) -> Any:
        """Read the resource content from disk.

        Args:
            **kwargs: Unused.

        Returns:
            The UTF-8 text content of the resource file.

        Raises:
            ValueError: If the resource file does not exist.
        """
        return await asyncio.to_thread(self._read_validated_resource)

    def _read_validated_resource(self) -> str:
        validated_path = self.full_path
        if self._scope is not None:
            validated_path = FileSkillsSource._validate_file_path_for_use(  # pyright: ignore[reportPrivateUsage]
                self._scope,
                self.full_path,
                self.name,
                "Resource",
            )
        elif not Path(self.full_path).is_file():
            raise ValueError(f"Resource file '{self.name}' not found at '{self.full_path}'.")

        logger.info("Reading resource '%s' from '%s'", self.name, self.full_path)
        return Path(validated_path).read_text(encoding="utf-8")


class SkillScript(ABC):
    """Abstract base class for executable scripts attached to a skill.

    A script represents executable code that an agent can run.  Concrete
    implementations handle either code-defined scripts backed by a callable
    or file-path-backed scripts requiring an external runner.

    Attributes:
        name: Script identifier.
        description: Optional human-readable summary, or ``None``.
    """

    def __init__(
        self,
        *,
        name: str,
        description: str | None = None,
    ) -> None:
        """Initialize a SkillScript.

        Args:
            name: Identifier for this script (e.g. ``"analyze"``, ``"process.py"``).
            description: Optional human-readable summary.
        """
        if not name or not name.strip():
            raise ValueError("Script name cannot be empty.")

        self.name = name
        self.description = description

    @property
    def parameters_schema(self) -> dict[str, Any] | None:
        """JSON Schema describing the script's parameters, or ``None``."""
        return None

    @abstractmethod
    async def run(self, skill: Skill, args: dict[str, Any] | list[str] | None = None, **kwargs: Any) -> Any:
        """Run this script.

        Implementations can receive the enclosing ``run_skill_script`` invocation
        by declaring a keyword-bindable ``FunctionInvocationContext`` parameter
        after ``skill`` and ``args``. Without that annotation, host runtime
        values are passed as individual keyword arguments. The invocation's
        ``kwargs`` contain host values; its ``arguments`` contain the outer
        tool-call arguments, not just the script arguments.

        Args:
            skill: The skill that owns this script.
            args: Optional arguments for the script, provided by the
                agent/LLM.  May be a ``dict`` (named keyword arguments
                for inline scripts) or a ``list[str]`` (positional CLI
                arguments for file-based scripts).
            **kwargs: Runtime keyword arguments forwarded only to script
                functions that accept ``**kwargs``.

        Returns:
            The script execution result.
        """


def _find_context_parameter(
    function: Callable[..., Any], signature: inspect.Signature, *, script_name: str
) -> str | None:
    """Return the name of the callable's ``FunctionInvocationContext`` parameter, if any.

    Raises:
        ValueError: If multiple context parameters are declared, or the context
            parameter cannot be passed by keyword.
    """
    try:
        type_hints = get_type_hints(function, include_extras=True)
    except (AttributeError, NameError, TypeError):
        logger.debug("Could not resolve annotations for script '%s'; using signature annotations.", script_name)
        type_hints = {}

    context_params: list[inspect.Parameter] = []
    for param in signature.parameters.values():
        annotation = type_hints.get(param.name, param.annotation)

        # Only unwrap unions such as ``FunctionInvocationContext | None``, not containers like ``list[...]``.
        candidates = get_args(annotation) if get_origin(annotation) in (Union, UnionType) else (annotation,)

        # Recognize context types and simple forward references.
        if any(
            candidate is FunctionInvocationContext or candidate == "FunctionInvocationContext"
            for candidate in candidates
        ):
            context_params.append(param)

    # Callbacks without a context parameter keep their existing behavior.
    if not context_params:
        return None

    # Only one parameter can receive the invocation context.
    if len(context_params) > 1:
        raise ValueError(f"Script '{script_name}' defines multiple FunctionInvocationContext parameters.")

    param = context_params[0]

    # Context injection binds by keyword, not by position.
    if param.kind not in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
        raise ValueError(f"Context parameter '{param.name}' on script '{script_name}' must accept a keyword.")

    return param.name


def _find_run_context_parameter(script_type: type[SkillScript]) -> str | None:
    """Find an opted-in context parameter on a script's ``run`` method."""
    try:
        signature = inspect.signature(script_type.run)
    except (TypeError, ValueError):
        logger.debug("Could not inspect run for script '%s'; calling without context.", script_type.__name__)
        return None

    context_name = _find_context_parameter(script_type.run, signature, script_name=script_type.__name__)
    if context_name is not None:
        # Reject context parameters that replace skill or args.
        try:
            signature.bind(None, None, None, **{context_name: None})
        except TypeError as exc:
            raise ValueError(
                f"Context parameter '{context_name}' on script '{script_type.__name__}' "
                f"must support run(skill, args, {context_name}=...) without replacing skill or args."
            ) from exc
    return context_name


class InlineSkillScript(SkillScript):
    """A code-defined skill script backed by a callable.

    The callable is invoked directly in-process when the script is run.
    Parameters schema is lazily generated from the callable's signature.

    Declare a ``FunctionInvocationContext`` parameter on the callable to receive
    the enclosing tool invocation from :class:`SkillsProvider`. That parameter is
    hidden from the schema, and runtime values are available only through
    ``ctx.kwargs``; ordinary parameters and ``**kwargs`` receive only model
    arguments.

    Attributes:
        name: Script identifier.
        description: Optional human-readable summary, or ``None``.
        function: Callable that implements the script.

    Examples:
        Receiving runtime context separately from model arguments:

        .. code-block:: python

            from agent_framework import FunctionInvocationContext


            def analyze(query: str, *, ctx: FunctionInvocationContext) -> str:
                tenant_id = ctx.kwargs["tenant_id"]
                return f"Analyzing {query} for {tenant_id}"


            InlineSkillScript(name="analyze", function=analyze)
    """

    def __init__(
        self,
        *,
        name: str,
        description: str | None = None,
        function: Callable[..., Any],
        argument_parser: SkillScriptArgumentParser | None = None,
    ) -> None:
        """Initialize an InlineSkillScript.

        Args:
            name: Identifier for this script (e.g. ``"analyze"``).
            description: Optional human-readable summary.
            function: Callable (sync or async) that implements the script.
                Declare one keyword-bindable ``FunctionInvocationContext``
                parameter to receive runtime context.
            argument_parser: Optional callable that converts the raw
                ``args`` value into the named arguments passed to
                ``function`` before the script runs.  When ``None`` (the
                default), the raw value is used unchanged, which expects a
                ``dict`` (or ``None``).  Supply a parser to support
                backends that send arguments in a non-conforming shape (for
                example, vLLM-style JSON strings).

        Raises:
            ValueError: If multiple context parameters are declared, or a
                context parameter cannot be passed by keyword.
        """
        super().__init__(name=name, description=description)

        self.function = function
        self.argument_parser = argument_parser
        self._parameters_schema: dict[str, Any] | None = None
        self._parameters_schema_resolved: bool = False

        # Precompute signature facts to avoid inspecting the function on every invocation.
        sig = inspect.signature(function)
        self._accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        self._context_parameter_name = _find_context_parameter(function, sig, script_name=name)

    @property
    def parameters_schema(self) -> dict[str, Any] | None:
        """JSON Schema describing the script's parameters.

        Lazily generated from the callable's signature on first access.
        Returns ``None`` for functions with no introspectable parameters.
        """
        if not self._parameters_schema_resolved:
            tool = FunctionTool(name=self.function.__name__, func=self.function)
            schema = tool.parameters()
            self._parameters_schema = schema if schema and schema.get("properties") else None
            self._parameters_schema_resolved = True
        return self._parameters_schema

    async def run(
        self,
        skill: Skill,
        args: dict[str, Any] | list[str] | str | None = None,
        *,
        context: FunctionInvocationContext | None = _UNSET_CONTEXT,
        **kwargs: Any,
    ) -> Any:
        """Run the script by invoking the callable in-process.

        When an ``argument_parser`` is configured, it is applied to
        ``args`` first to convert it into the named arguments for the
        callable.  Otherwise ``args`` is used unchanged.

        Args:
            skill: The skill that owns this script.
            args: Optional keyword arguments for the script, provided by the
                agent/LLM.  May be a raw ``str`` when an
                ``argument_parser`` is configured to convert it.  After
                any configured ``argument_parser`` runs, the result must
                be a ``dict`` or ``None``; a ``list`` raises
                :class:`TypeError` because inline scripts bind arguments by
                keyword name.
            context: The enclosing invocation when supplied by the provider.
                Other values are forwarded to the callback unchanged.
            **kwargs: Runtime keyword arguments forwarded only to script
                functions that accept ``**kwargs``.

        Returns:
            The script execution result.

        Raises:
            TypeError: If ``args`` (after parsing) is a ``str`` or a
                ``list``.  A leftover ``str`` means no ``argument_parser``
                converted it; a ``list`` is array-style and only supported
                for file-based scripts.
            ValueError: If model arguments supply the injected context parameter.
        """
        call_args = self._parse_arguments(args) or {}

        # Unannotated overrides may forward application "context" values, even invocation objects.
        invocation = (
            context
            if isinstance(context, FunctionInvocationContext) and _find_run_context_parameter(type(self)) is not None
            else None
        )

        runtime_kwargs: Mapping[str, Any] = {}
        if invocation is None:
            # Preserve explicit application "context" values as data.
            if context is not _UNSET_CONTEXT:
                kwargs = {"context": context, **kwargs}
        elif self._context_parameter_name is None:
            # Callback without context: pass host values as separate keywords.
            runtime_kwargs = invocation.kwargs
        elif self._context_parameter_name in call_args:
            # Reject model arguments that impersonate runtime context.
            raise ValueError(
                f"Argument '{self._context_parameter_name}' for inline script '{self.name}' "
                "is reserved for runtime context injection."
            )
        else:
            # Opted-in callback: inject without changing model arguments.
            call_args = {**call_args, self._context_parameter_name: invocation}

        # Keep separate keyword expansions so duplicate model and host names still fail.
        if self._accepts_kwargs:
            result = self.function(**call_args, **runtime_kwargs, **kwargs)
        else:
            result = self.function(**call_args)

        # Support both synchronous and asynchronous callbacks.
        if inspect.isawaitable(result):
            return await result

        return result

    def _parse_arguments(self, args: dict[str, Any] | list[str] | str | None) -> dict[str, Any] | None:
        if self.argument_parser is not None:
            args = self.argument_parser(args)
        if isinstance(args, str):
            raise TypeError(
                f"Inline script '{self.name}' received string arguments that were not "
                f"converted to a dict. Configure an 'argument_parser' to convert "
                f"string-encoded arguments into named keyword arguments."
            )
        if isinstance(args, list):
            raise TypeError(
                f"Inline script '{self.name}' requires keyword arguments (dict), "
                f"but received a list. Array-style arguments are only supported "
                f"for file-based scripts."
            )
        return args


class FileSkillScript(SkillScript):
    """A file-path-backed skill script requiring an external runner.

    Represents a script file on disk that is delegated to a configured
    :class:`SkillScriptRunner` for execution.

    Runners can declare a defaulted ``FunctionInvocationContext`` parameter
    in addition to ``skill``, ``script``, and ``args``. :class:`SkillsProvider`
    injects the enclosing invocation into that parameter without changing
    script arguments or forwarding host values to subprocesses.

    Attributes:
        name: Script identifier.
        description: Optional human-readable summary, or ``None``.
        full_path: Absolute path to the script file.

    Examples:
        .. code-block:: python

            FileSkillScript(name="process.py", full_path="/skills/my-skill/scripts/process.py")
    """

    def __init__(
        self,
        *,
        name: str,
        description: str | None = None,
        full_path: str,
        runner: SkillScriptRunner | None = None,
        skill_dir: str | None = None,
        trusted_root: str | None = None,
    ) -> None:
        """Initialize a FileSkillScript.

        Args:
            name: Identifier for this script (e.g. ``"process.py"``).
            description: Optional human-readable summary.
            full_path: Absolute path to the script file.
            runner: Strategy for running file-based scripts.  Required for
                execution; an error is raised from :meth:`run` if not provided.
                See :class:`SkillScriptRunner` for optional context injection.
            skill_dir: Trusted skill directory used to revalidate the script before execution.
            trusted_root: Configured discovery root used to include the skill directory and
                intermediate directories in revalidation. Requires ``skill_dir``. When omitted,
                revalidation starts at ``skill_dir`` for backward compatibility.

        Raises:
            ValueError: If ``full_path`` is empty or not an absolute path, if
                ``trusted_root`` is provided without ``skill_dir``, or if ``skill_dir``
                does not reside at or beneath ``trusted_root``, or if the runner's
                context parameter is not optional and keyword-bindable or replaces
                one of its three existing arguments.
        """
        super().__init__(name=name, description=description)

        if not full_path or not full_path.strip():
            raise ValueError("full_path cannot be empty.")
        if not os.path.isabs(full_path):
            raise ValueError(f"full_path must be an absolute path, got: '{full_path}'")
        if trusted_root is not None and skill_dir is None:
            raise ValueError("trusted_root requires skill_dir.")

        self.full_path = full_path
        self._runner = runner
        self._scope = (
            _SkillPathScope(
                trusted_root=trusted_root if trusted_root is not None else skill_dir,
                skill_dir=skill_dir,
            )
            if skill_dir is not None
            else None
        )
        self._context_parameter_name = (
            self._find_runner_context_parameter(runner, script_name=name) if runner is not None else None
        )

    @property
    def parameters_schema(self) -> dict[str, Any] | None:
        """JSON Schema advertising that file scripts accept a string array.

        Returns a fixed schema ``{"type": "array", "items": {"type": "string"}}``
        so that the LLM knows to pass positional CLI arguments as a JSON array
        of strings.
        """
        return {"type": "array", "items": {"type": "string"}}

    async def run(
        self,
        skill: Skill,
        args: dict[str, Any] | list[str] | None = None,
        *,
        context: FunctionInvocationContext | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run the script by delegating to the configured runner.

        Args:
            skill: The skill that owns this script.  Must be a
                :class:`FileSkill`.
            args: Optional arguments for the script.
            context: Optional enclosing tool invocation, passed to context-aware runners.
            **kwargs: Additional runtime keyword arguments (unused).

        Returns:
            The script execution result.

        Raises:
            TypeError: If ``skill`` is not a :class:`FileSkill`.
            ValueError: If no runner was provided or the discovered file is no longer valid.
        """
        # Require a file-backed skill for runner execution.
        if not isinstance(skill, FileSkill):
            raise TypeError(
                f"File-based script '{self.name}' requires a FileSkill but received '{type(skill).__name__}'."
            )

        # File scripts need a runner to execute them, e.g. a subprocess runner.
        if self._runner is None:
            raise ValueError(f"Script '{self.name}' requires a runner. Provide a script_runner for file-based scripts.")

        # Recheck discovered paths: e.g. scripts/run.py may have been replaced by a symlink.
        if self._scope is not None:
            await asyncio.to_thread(
                FileSkillsSource._validate_file_path_for_use,  # pyright: ignore[reportPrivateUsage]
                self._scope,
                self.full_path,
                self.name,
                "Script",
            )

        # The protocol declares only three arguments; the runner's context slot was validated at construction.
        runner = cast(Callable[..., Any], self._runner)

        # Unannotated overrides may forward application "context" values, even invocation objects.
        runner_kwargs: dict[str, FunctionInvocationContext] = {}
        if (
            self._context_parameter_name is not None
            and isinstance(context, FunctionInvocationContext)
            and _find_run_context_parameter(type(self)) is not None
        ):
            runner_kwargs[self._context_parameter_name] = context

        # E.g. runner(skill, self, ["input.txt"], ctx=context); host values stay in context.kwargs.
        result = runner(skill, self, args, **runner_kwargs)

        # Support both synchronous and asynchronous runners.
        if inspect.isawaitable(result):
            return await result

        return result

    @staticmethod
    def _find_runner_context_parameter(runner: SkillScriptRunner, *, script_name: str) -> str | None:
        """Find a context parameter without changing the runner's three-argument contract."""
        try:
            signature = inspect.signature(runner)
        except (TypeError, ValueError):
            logger.debug("Could not inspect runner for script '%s'; calling without context.", script_name)
            return None

        function: Callable[..., Any] = runner
        while isinstance(function, partial):
            function = function.func

        # Callable objects declare parameter annotations on __call__.
        if not inspect.isroutine(function):
            function = function.__call__

        context_name = _find_context_parameter(function, signature, script_name=script_name)

        # Keep context injection opt-in for existing runners.
        if context_name is None:
            return None

        parameter = signature.parameters[context_name]
        positional_names = [
            name
            for name, param in signature.parameters.items()
            if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]

        # Preserve the runner's positional skill, script, and args parameters.
        if context_name in positional_names[:3]:
            raise ValueError(
                f"Runner context parameter '{context_name}' for script '{script_name}' "
                "must not replace the skill, script, or args parameters."
            )

        # Runners must remain callable without an injected context.
        if parameter.default is inspect.Parameter.empty:
            raise ValueError(
                f"Runner context parameter '{context_name}' for script '{script_name}' must have a default value."
            )

        return context_name


class Skill(ABC):
    """Abstract base class for all agent skills.

    A skill represents a domain-specific capability with instructions,
    resources, and scripts.  Concrete implementations include
    :class:`FileSkill` (filesystem-backed), :class:`InlineSkill`
    (code-defined), and :class:`ClassSkill` (class-based).

    Skill spec metadata (name, description, license, compatibility,
    allowed_tools, metadata) is exposed via the :attr:`frontmatter`
    property, which returns a :class:`SkillFrontmatter` instance.
    """

    @property
    @abstractmethod
    def frontmatter(self) -> SkillFrontmatter:
        """The L1 discovery metadata for this skill.

        Contains the name, description, and other spec fields as defined by
        the `Agent Skills specification <https://agentskills.io/specification>`_.
        """
        ...

    @abstractmethod
    async def get_content(self) -> str:
        """Get the full skill content.

        For file-based skills this is the raw SKILL.md file content,
        optionally augmented with a synthesized scripts block when scripts
        are present.  For code-defined skills this is a synthesized XML
        document containing name, description, and body (instructions,
        resources, scripts).

        Returns:
            The full skill content string.
        """
        ...

    async def get_resource(self, name: str) -> SkillResource | None:
        """Get a resource owned by this skill by name.

        Args:
            name: The resource name (e.g. an identifier or a relative path
                referenced inside the skill content).

        Returns:
            The :class:`SkillResource`, or ``None`` when no resource with the
            given name exists.
        """
        return None

    async def get_script(self, name: str) -> SkillScript | None:
        """Get a script owned by this skill by name.

        Args:
            name: The script name.

        Returns:
            The :class:`SkillScript`, or ``None`` when no script with the
            given name exists.
        """
        return None


class SkillFrontmatter:
    """L1 discovery metadata for a :class:`Skill`.

    Encapsulates all `Agent Skills specification <https://agentskills.io/specification>`_
    frontmatter fields in a single object. All fields are mutable plain
    attributes; callers may freely reassign them after construction.

    The constructor validates ``name``, ``description``, and ``compatibility``
    against specification rules and raises :class:`ValueError` on invalid
    input. Assignments made after construction are **not** re-validated;
    callers are expected to honor the spec.

    Attributes:
        name: Skill name (lowercase letters, numbers, hyphens only).
        description: Human-readable description of the skill.
        license: Optional license name or reference.
        compatibility: Optional compatibility information (≤500 characters).
        allowed_tools: Optional space-delimited pre-approved tool names.
        metadata: Optional arbitrary key-value pairs (shallow-copied on
            construction to avoid caller-owned dict aliasing). Keys are case-sensitive.
            When parsed from a SKILL.md file, invalid entries are skipped with warnings,
            and exact duplicate keys retain the first valid value with warnings.
    """

    def __init__(
        self,
        *,
        name: str,
        description: str,
        license: str | None = None,
        compatibility: str | None = None,
        allowed_tools: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        """Initialize a SkillFrontmatter.

        Args:
            name: Skill name (lowercase letters, numbers, hyphens only;
                max 64 characters; no leading/trailing/consecutive hyphens).
            description: Human-readable description of the skill
                (≤1024 characters).
            license: Optional license name or reference.
            compatibility: Optional compatibility information
                (≤500 characters).
            allowed_tools: Optional space-delimited pre-approved tool names.
            metadata: Optional arbitrary key-value pairs.

        Raises:
            ValueError: If the name, description, or compatibility is invalid.
        """
        _validate_skill_name(name)
        _validate_skill_description(name, description)
        _validate_compatibility(compatibility)

        self.name = name
        self.description = description
        self.compatibility = compatibility
        self.license = license
        self.allowed_tools = allowed_tools
        # Shallow-copy to avoid aliasing with caller-owned dict.
        self.metadata: dict[str, str] | None = dict(metadata) if metadata is not None else None


def _validate_skill_name(name: str) -> None:
    """Validate a skill name against specification rules.

    Args:
        name: The skill name to validate.

    Raises:
        ValueError: If the name is empty, too long, or does not match
            the required pattern.
    """
    if not name or not name.strip():
        raise ValueError("Skill name cannot be empty.")
    if len(name) > MAX_NAME_LENGTH or not VALID_NAME_RE.match(name):
        raise ValueError(
            f"Invalid skill name '{name}': Must be {MAX_NAME_LENGTH} characters or fewer, "
            "using only lowercase letters, numbers, and hyphens, and must not start or end with a hyphen "
            "or contain consecutive hyphens."
        )


def _validate_skill_description(name: str, description: str) -> None:
    """Validate a skill description against specification rules.

    Args:
        name: The skill name (used in error messages).
        description: The description to validate.

    Raises:
        ValueError: If the description is empty or too long.
    """
    if not description or not description.strip():
        raise ValueError("Skill description cannot be empty.")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(
            f"Skill '{name}' has an invalid description: Must be {MAX_DESCRIPTION_LENGTH} characters or fewer."
        )


def _validate_compatibility(compatibility: str | None) -> None:
    """Validate an optional compatibility value against specification rules.

    Args:
        compatibility: The optional compatibility value to validate.

    Raises:
        ValueError: If the value exceeds the maximum allowed length.
    """
    if compatibility is not None and len(compatibility) > MAX_COMPATIBILITY_LENGTH:
        raise ValueError(f"Skill compatibility must be {MAX_COMPATIBILITY_LENGTH} characters or fewer.")


def _build_skill_content(
    name: str,
    description: str,
    instructions: str,
    resources: Sequence[SkillResource] | None = None,
    scripts: Sequence[SkillScript] | None = None,
) -> str:
    """Build XML-structured content for code-defined and class-based skills.

    Produces an XML document containing name, description, instructions, and
    ``<available_resources>`` / ``<available_scripts>`` blocks.  The two blocks
    are always emitted: when a category has no entries, a self-closing element
    (e.g. ``<available_scripts />``) is emitted so the model knows none are
    available and does not hallucinate their names.  Used by both
    :class:`InlineSkill` and :class:`ClassSkill` to generate their ``content``
    property.

    Args:
        name: The skill name.
        description: The skill description.
        instructions: The raw instructions text.
        resources: Optional resources associated with the skill.
        scripts: Optional scripts associated with the skill.

    Returns:
        An XML-structured content string.
    """
    result = (
        f"<name>{xml_escape(name)}</name>\n"
        f"<description>{xml_escape(description)}</description>\n"
        "\n"
        "<instructions>\n"
        f"{instructions}\n"
        "</instructions>"
    )

    result += f"\n\n{_build_available_resources_block(resources)}"
    result += f"\n\n{_build_available_scripts_block(scripts)}"

    return result


def _create_resource_element(resource: SkillResource) -> str:
    """Create a self-closing ``<resource …/>`` XML element from a :class:`SkillResource`.

    Args:
        resource: The resource to create the element from.

    Returns:
        A single indented XML element string with ``name`` and optional
        ``description`` attributes.
    """
    attrs = f'name="{xml_escape(resource.name, quote=True)}"'
    if resource.description:
        attrs += f' description="{xml_escape(resource.description, quote=True)}"'
    return f"  <resource {attrs}/>"


def _build_available_resources_block(resources: Sequence[SkillResource] | None) -> str:
    """Build an ``<available_resources>`` XML block for the given resources.

    Each resource is emitted as a ``<resource name="…"/>`` element (with an
    optional ``description`` attribute).  When there are no resources, a
    self-closing ``<available_resources />`` element is returned so the model
    knows none are available and does not hallucinate resource names.

    Args:
        resources: The resources to include in the block, if any.

    Returns:
        The ``<available_resources>`` XML block, or ``<available_resources />``
        when *resources* is empty or ``None``.
    """
    if not resources:
        return "<available_resources />"
    resource_lines = "\n".join(_create_resource_element(r) for r in resources)
    return f"<available_resources>\n{resource_lines}\n</available_resources>"


def _build_available_scripts_block(scripts: Sequence[SkillScript] | None) -> str:
    """Build an ``<available_scripts>`` XML block for the given scripts.

    Each script is emitted as a ``<script name="…">`` element; when the script
    has a parameter schema it is wrapped in a nested ``<parameters_schema>``
    element, otherwise a self-closing ``<script …/>`` element is used.  When
    there are no scripts, a self-closing ``<available_scripts />`` element is
    returned so the model knows none are available and does not hallucinate
    script names.

    Args:
        scripts: The scripts to include in the block, if any.

    Returns:
        The ``<available_scripts>`` XML block, or ``<available_scripts />``
        when *scripts* is empty or ``None``.
    """
    if not scripts:
        return "<available_scripts />"
    script_lines = "\n".join(_create_script_element(s) for s in scripts)
    return f"<available_scripts>\n{script_lines}\n</available_scripts>"


class InlineSkill(Skill):
    """A skill defined entirely in code with resources and scripts.

    All resources and scripts should be configured before the skill is
    registered with a :class:`SkillsProvider`.

    Examples:
        .. code-block:: python

            skill = InlineSkill(
                frontmatter=SkillFrontmatter(
                    name="db-skill",
                    description="Database operations",
                ),
                instructions="Use this skill for DB tasks.",
            )


            @skill.resource
            def get_schema() -> str:
                return "CREATE TABLE ..."
    """

    def __init__(
        self,
        *,
        frontmatter: SkillFrontmatter,
        instructions: str,
        resources: Sequence[SkillResource] | None = None,
        scripts: Sequence[SkillScript] | None = None,
        argument_parser: SkillScriptArgumentParser | None = None,
    ) -> None:
        """Initialize an InlineSkill.

        Args:
            frontmatter: Skill specification metadata (name, description,
                and optional spec fields). Construct a :class:`SkillFrontmatter`
                with the desired fields.
            instructions: The skill instructions text.
            resources: Pre-built resources to attach to this skill.
            scripts: Pre-built scripts to attach to this skill.
            argument_parser: Optional default :data:`SkillScriptArgumentParser`
                applied to scripts registered via the :meth:`script` decorator.
                Pre-built ``scripts`` keep their own parser. When ``None``
                (the default), scripts use the raw argument value unchanged.
        """
        self._frontmatter = frontmatter

        self.instructions = instructions
        self._argument_parser = argument_parser
        self._resources: list[SkillResource] = list(resources) if resources is not None else []
        self._scripts: list[SkillScript] = list(scripts) if scripts is not None else []
        self._cached_content: str | None = None

    @property
    def frontmatter(self) -> SkillFrontmatter:
        """The L1 discovery metadata for this skill."""
        return self._frontmatter

    async def get_content(self) -> str:
        """Synthesized XML content with name, description, instructions, resources, and scripts.

        The ``<available_resources>`` and ``<available_scripts>`` blocks are
        always emitted; an empty category is rendered as a self-closing element
        (e.g. ``<available_scripts />``) so the model knows none are available.

        The result is cached after the first access.  Adding resources or
        scripts after the first access will not be reflected.

        Returns:
            The synthesized XML content string.
        """
        if self._cached_content is not None:
            return self._cached_content

        self._cached_content = _build_skill_content(
            self._frontmatter.name,
            self._frontmatter.description,
            self.instructions,
            self._resources,
            self._scripts,
        )
        return self._cached_content

    async def get_resource(self, name: str) -> SkillResource | None:
        """Get a resource by name.

        Args:
            name: The resource name to look up (case-insensitive).

        Returns:
            The :class:`SkillResource`, or ``None`` when no resource with the
            given name exists.
        """
        name_lower = name.lower()
        return next((r for r in self._resources if r.name.lower() == name_lower), None)

    async def get_script(self, name: str) -> SkillScript | None:
        """Get a script by name.

        Args:
            name: The script name to look up (case-insensitive).

        Returns:
            The :class:`SkillScript`, or ``None`` when no script with the
            given name exists.
        """
        name_lower = name.lower()
        return next((s for s in self._scripts if s.name.lower() == name_lower), None)

    def resource(
        self,
        func: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> Any:
        """Decorator that registers a callable as a resource on this skill.

        Supports bare usage (``@skill.resource``) and parameterized usage
        (``@skill.resource(name="custom", description="...")``).  The
        decorated function is returned unchanged; a new
        :class:`SkillResource` is appended to :attr:`resources`.

        Args:
            func: The function being decorated.  Populated automatically when
                the decorator is applied without parentheses.

        Keyword Args:
            name: Resource name override.  Defaults to ``func.__name__``.
            description: Resource description override.  Defaults to ``None``.

        Returns:
            The original function unchanged, or a secondary decorator when
            called with keyword arguments.

        Examples:
            Bare decorator:

            .. code-block:: python

                @skill.resource
                def get_schema() -> Any:
                    return "schema..."

            With arguments:

            .. code-block:: python

                @skill.resource(name="custom-name", description="Custom desc")
                async def get_data() -> Any:
                    return "data..."
        """

        def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
            resource_name = name or f.__name__
            resource_description = description
            self._resources.append(
                InlineSkillResource(
                    name=resource_name,
                    description=resource_description,
                    function=f,
                )
            )
            return f

        if func is None:
            return decorator
        return decorator(func)

    def script(
        self,
        func: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> Any:
        """Decorator that registers a callable as a script on this skill.

        Supports bare usage (``@skill.script``) and parameterized usage
        (``@skill.script(name="custom", description="...")``).  The
        decorated function is returned unchanged; a new
        :class:`SkillScript` is appended to :attr:`scripts`.

        Args:
            func: The function being decorated.  Populated automatically when
                the decorator is applied without parentheses.

        Keyword Args:
            name: Script name override.  Defaults to ``func.__name__``.
            description: Script description override.  Defaults to ``None``.

        Returns:
            The original function unchanged, or a secondary decorator when
            called with keyword arguments.

        Examples:
            Bare decorator:

            .. code-block:: python

                @skill.script
                def analyze_data(query: str) -> str:
                    \"\"\"Run data analysis.\"\"\"
                    return run_analysis(query)

            With arguments:

            .. code-block:: python

                @skill.script(name="fetch", description="Fetch remote data")
                async def fetch_data(url: str) -> str:
                    return await http_get(url)
        """

        def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
            script_name = name or f.__name__
            script_description = description
            self._scripts.append(
                InlineSkillScript(
                    name=script_name,
                    description=script_description,
                    function=f,
                    argument_parser=self._argument_parser,
                )
            )
            return f

        if func is None:
            return decorator
        return decorator(func)


def _make_method_name(method_name: str) -> str:
    """Convert a Python method name to a skill resource/script name.

    Replaces underscores with hyphens to match the skill naming convention.

    Args:
        method_name: The Python method name (e.g. ``"conversion_table"``).

    Returns:
        The converted name (e.g. ``"conversion-table"``).
    """
    return method_name.replace("_", "-").strip("-")


def _validate_member_name(name: str, kind: str) -> None:
    """Validate a resource or script name at decoration time.

    Args:
        name: The name to validate.
        kind: ``"resource"`` or ``"script"`` — used in error messages.

    Raises:
        ValueError: If the name is empty, too long, or contains invalid characters.
    """
    if not name or not name.strip():
        raise ValueError(f"@ClassSkill.{kind} name cannot be empty.")
    if len(name) > MAX_NAME_LENGTH or not VALID_NAME_RE.match(name):
        raise ValueError(
            f"Invalid @ClassSkill.{kind} name '{name}': Must be {MAX_NAME_LENGTH} characters or fewer, "
            "using only lowercase letters, numbers, and hyphens, and must not start or end with a hyphen "
            "or contain consecutive hyphens."
        )


def _discover_marked_members(cls: type, marker_attr: str) -> list[tuple[str, dict[str, Any]]]:
    """Scan a class for methods or properties stamped with a marker attribute.

    Checks both regular callable attributes (via ``dir``) and ``property``
    descriptors (via ``cls.__dict__``) whose ``fget`` carries the marker.

    Args:
        cls: The class to scan.
        marker_attr: The marker attribute name to look for (e.g.
            ``"_skill_resource_marker"``).

    Returns:
        A list of ``(member_name, marker_dict)`` tuples.
    """
    results: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()

    # Walk the MRO so that property-resources defined on a parent class
    # are also discovered.  ``cls.__dict__`` only sees the leaf class.
    for klass in cls.__mro__:
        for attr_name, attr_value in klass.__dict__.items():
            if attr_name in seen:
                continue
            if (
                isinstance(attr_value, property)
                and attr_value.fget is not None
                and hasattr(attr_value.fget, marker_attr)
            ):
                results.append((attr_name, getattr(attr_value.fget, marker_attr)))
                seen.add(attr_name)

    # Check regular callable attributes.
    for attr_name in dir(cls):
        if attr_name in seen:
            continue
        try:
            attr = getattr(cls, attr_name, None)
        except Exception:
            # Some descriptors (e.g. abstract properties) may raise on access.
            logger.warning("Skipping '%s' during skill discovery: descriptor raised on access", attr_name)
            attr = None
        if attr is not None and callable(attr) and hasattr(attr, marker_attr):
            results.append((attr_name, getattr(attr, marker_attr)))
    return results


class ClassSkill(Skill, ABC):
    """Abstract base class for defining skills as reusable Python classes.

    Inherit from this class to create a self-contained skill definition.
    Override :attr:`instructions` to provide the skill body.

    Resources and scripts can be defined in two ways:

    - **Decorator-based (recommended):** Mark methods with
      :meth:`ClassSkill.resource` and :meth:`ClassSkill.script` decorators
      for automatic discovery.
    - **Explicit override:** Override the :attr:`resources` and
      :attr:`scripts` properties, constructing :class:`InlineSkillResource`
      and :class:`InlineSkillScript` instances directly.

    Class-based skills can be distributed via shared libraries or PyPI
    packages, making them easy to reuse across projects.

    Examples:
        Decorator-based (recommended):

        .. code-block:: python

            class UnitConverterSkill(ClassSkill):
                def __init__(self) -> None:
                    super().__init__(
                        frontmatter=SkillFrontmatter(
                            name="unit-converter",
                            description="Convert between common units.",
                        ),
                    )

                @property
                def instructions(self) -> str:
                    return "Use this skill to convert units..."

                @ClassSkill.resource(name="table")
                def conversion_table(self) -> str:
                    return "| From | To | Factor |..."

                @ClassSkill.script(name="convert")
                def convert(self, value: float, factor: float) -> str:
                    return json.dumps({"result": round(value * factor, 4)})

        Explicit override:

        .. code-block:: python

            class UnitConverterSkill(ClassSkill):
                def __init__(self) -> None:
                    super().__init__(
                        frontmatter=SkillFrontmatter(
                            name="unit-converter",
                            description="Convert between common units.",
                        ),
                    )

                @property
                def instructions(self) -> str:
                    return "Use this skill to convert units..."

                @property
                def resources(self) -> list[SkillResource]:
                    return [
                        InlineSkillResource(name="table", content="| From | To | Factor |..."),
                    ]

                @property
                def scripts(self) -> list[SkillScript]:
                    return [InlineSkillScript(name="convert", function=convert_fn)]
    """

    def __init__(
        self,
        *,
        frontmatter: SkillFrontmatter,
        argument_parser: SkillScriptArgumentParser | None = None,
    ) -> None:
        """Initialize a ClassSkill.

        Args:
            frontmatter: Skill specification metadata (name, description,
                and optional spec fields). Construct a :class:`SkillFrontmatter`
                with the desired fields.
            argument_parser: Optional default :data:`SkillScriptArgumentParser`
                applied to scripts discovered from :meth:`ClassSkill.script`-decorated
                methods. When ``None`` (the default), discovered scripts use the
                raw argument value unchanged.
        """
        self._frontmatter = frontmatter
        self._argument_parser = argument_parser
        self._cached_content: str | None = None
        self._cached_resources: list[SkillResource] | None = None
        self._cached_scripts: list[SkillScript] | None = None

    @property
    def frontmatter(self) -> SkillFrontmatter:
        """The L1 discovery metadata for this skill."""
        return self._frontmatter

    @staticmethod
    def resource(
        func: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> Any:
        """Decorator that marks a method or property as a skill resource for auto-discovery.

        When applied to a method or property on a :class:`ClassSkill` subclass,
        it is automatically discovered and registered as an
        :class:`InlineSkillResource`.  Methods are invoked each time the
        resource is read.  Properties are evaluated via their getter.

        Can be applied to a method directly, or stacked with ``@property``
        (place ``@property`` first, ``@ClassSkill.resource`` second).

        Supports bare usage (``@ClassSkill.resource``) and parameterized usage
        (``@ClassSkill.resource(name="custom", description="...")``).

        Args:
            func: The function being decorated.  Populated automatically when
                the decorator is applied without parentheses.

        Keyword Args:
            name: Resource name override.  Defaults to the method name with
                underscores replaced by hyphens.
            description: Resource description.  Defaults to ``None``.

        Examples:
            On a method:

            .. code-block:: python

                @ClassSkill.resource(name="conversion-table")
                def get_table(self) -> str:
                    return "..."

            On a property:

            .. code-block:: python

                @property
                @ClassSkill.resource
                def conversion_table(self) -> str:
                    return "..."
        """

        def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
            if isinstance(f, (property, classmethod, staticmethod)):
                raise TypeError(
                    "@ClassSkill.resource must be applied before @property, @classmethod, or @staticmethod. "
                    "Place @property first, then @ClassSkill.resource."
                )
            if name is not None:
                _validate_member_name(name, "resource")
            f._skill_resource_marker = {  # type: ignore[attr-defined]
                "name": name,
                "description": description,
            }
            return f

        if func is None:
            return decorator
        return decorator(func)

    @staticmethod
    def script(
        func: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> Any:
        """Decorator that marks a method as a skill script for auto-discovery.

        When applied to a method on a :class:`ClassSkill` subclass, the method is
        automatically discovered and registered as an :class:`InlineSkillScript`.
        The method's parameters (excluding ``self`` and any injected
        ``FunctionInvocationContext`` parameter) are used to generate a JSON
        schema, and the method is invoked in-process when the script is run.
        Declare a ``FunctionInvocationContext`` parameter as described by
        :class:`InlineSkillScript` to receive host context separately.

        Supports bare usage (``@ClassSkill.script``) and parameterized usage
        (``@ClassSkill.script(name="custom", description="...")``).

        Args:
            func: The function being decorated.  Populated automatically when
                the decorator is applied without parentheses.

        Keyword Args:
            name: Script name override.  Defaults to the method name with
                underscores replaced by hyphens.
            description: Script description.  Defaults to ``None``.

        Examples:
            .. code-block:: python

                @ClassSkill.script(name="convert")
                def convert(self, value: float, factor: float) -> str:
                    return json.dumps({"result": round(value * factor, 4)})
        """

        def decorator(f: Callable[..., Any]) -> Callable[..., Any]:
            if isinstance(f, (property, classmethod, staticmethod)):
                raise TypeError("@ClassSkill.script must be applied before @property, @classmethod, or @staticmethod.")
            if name is not None:
                _validate_member_name(name, "script")
            f._skill_script_marker = {  # type: ignore[attr-defined]
                "name": name,
                "description": description,
            }
            return f

        if func is None:
            return decorator
        return decorator(func)

    @property
    @abstractmethod
    def instructions(self) -> str:
        """The raw instructions text for this skill.

        Subclasses must override this property to provide the skill body.
        """
        ...

    @property
    def resources(self) -> list[SkillResource]:
        """Resources discovered from :meth:`ClassSkill.resource`-decorated methods.

        On first access, scans the class for methods marked with the
        :meth:`ClassSkill.resource` decorator and instantiates
        :class:`InlineSkillResource` instances from them.
        The result is cached after the first access.

        Override this property to provide resources explicitly instead of
        using decorator-based discovery.
        """
        if self._cached_resources is not None:
            return list(self._cached_resources)

        resources: list[SkillResource] = []
        seen_names: set[str] = set()

        for attr_name, attr in _discover_marked_members(type(self), "_skill_resource_marker"):
            marker: dict[str, Any] = attr
            resource_name = marker.get("name") or _make_method_name(attr_name)
            if resource_name in seen_names:
                raise ValueError(
                    f"Skill '{self._frontmatter.name}' already has a resource named '{resource_name}'. "
                    "Ensure each @ClassSkill.resource has a unique name."
                )
            seen_names.add(resource_name)

            # Use inspect.getattr_static to check the descriptor type without
            # triggering it, and walk the MRO so inherited properties are found.
            static_attr = inspect.getattr_static(self, attr_name, None)
            is_property = isinstance(static_attr, property)
            resource_description = marker.get("description")

            if is_property:
                # Property — use a lambda that reads the property value each time.
                # We capture attr_name to avoid late-binding issues.
                # Do NOT call getattr here to avoid triggering the getter during discovery.
                resource_func = (lambda name: lambda: getattr(self, name))(attr_name)
                resources.append(
                    InlineSkillResource(
                        name=resource_name,
                        function=resource_func,
                        description=resource_description,
                    )
                )
            else:
                # Regular method — use the bound method directly.
                bound_method = getattr(self, attr_name)
                resources.append(
                    InlineSkillResource(
                        name=resource_name,
                        function=bound_method,
                        description=resource_description,
                    )
                )

        self._cached_resources = resources
        return list(self._cached_resources)

    @property
    def scripts(self) -> list[SkillScript]:
        """Scripts discovered from :meth:`ClassSkill.script`-decorated methods.

        On first access, scans the class for methods marked with the
        :meth:`ClassSkill.script` decorator and instantiates
        :class:`InlineSkillScript` instances from them.
        The result is cached after the first access.

        Override this property to provide scripts explicitly instead of
        using decorator-based discovery.
        """
        if self._cached_scripts is not None:
            return list(self._cached_scripts)

        scripts: list[SkillScript] = []
        seen_names: set[str] = set()

        for attr_name, attr in _discover_marked_members(type(self), "_skill_script_marker"):
            marker: dict[str, Any] = attr
            script_name = marker.get("name") or _make_method_name(attr_name)
            if script_name in seen_names:
                raise ValueError(
                    f"Skill '{self._frontmatter.name}' already has a script named '{script_name}'. "
                    "Ensure each @ClassSkill.script has a unique name."
                )
            seen_names.add(script_name)

            bound_method = getattr(self, attr_name)
            script_description = marker.get("description")
            scripts.append(
                InlineSkillScript(
                    name=script_name,
                    function=bound_method,
                    description=script_description,
                    argument_parser=self._argument_parser,
                )
            )

        self._cached_scripts = scripts
        return list(self._cached_scripts)

    async def get_content(self) -> str:
        """Synthesized XML content containing name, description, instructions, resources, and scripts.

        The ``<available_resources>`` and ``<available_scripts>`` blocks are
        always emitted; an empty category is rendered as a self-closing element
        (e.g. ``<available_scripts />``) so the model knows none are available.

        The result is cached after the first access.

        Returns:
            The synthesized XML content string.
        """
        if self._cached_content is not None:
            return self._cached_content

        self._cached_content = _build_skill_content(
            self._frontmatter.name,
            self._frontmatter.description,
            self.instructions,
            self.resources,
            self.scripts,
        )
        return self._cached_content

    async def get_resource(self, name: str) -> SkillResource | None:
        """Get a resource by name from the :attr:`resources` list.

        Args:
            name: The resource name to look up (case-insensitive).

        Returns:
            The :class:`SkillResource`, or ``None`` when no resource with the
            given name exists.
        """
        name_lower = name.lower()
        return next((r for r in self.resources if r.name.lower() == name_lower), None)

    async def get_script(self, name: str) -> SkillScript | None:
        """Get a script by name from the :attr:`scripts` list.

        Args:
            name: The script name to look up (case-insensitive).

        Returns:
            The :class:`SkillScript`, or ``None`` when no script with the
            given name exists.
        """
        name_lower = name.lower()
        return next((s for s in self.scripts if s.name.lower() == name_lower), None)


class FileSkill(Skill):
    """A :class:`Skill` discovered from a filesystem directory backed by a SKILL.md file.

    Resource and script lookup is case-insensitive, so two resources or two
    scripts whose names differ only by case (e.g. ``readme.md`` and
    ``README.md``) are ambiguous and rejected with :class:`ValueError`.
    Comparison uses :meth:`str.lower`, not :meth:`str.casefold`.

    Attributes:
        path: Absolute path to the directory containing this skill.
    """

    def __init__(
        self,
        *,
        frontmatter: SkillFrontmatter,
        content: str,
        path: str,
        resources: Sequence[SkillResource] | None = None,
        scripts: Sequence[SkillScript] | None = None,
    ) -> None:
        """Initialize a FileSkill.

        Args:
            frontmatter: Skill specification metadata parsed from the
                SKILL.md file's YAML frontmatter (name, description,
                and optional spec fields).
            content: The full raw SKILL.md file content including YAML frontmatter.
            path: Absolute path to the skill directory on disk.
            resources: Resources discovered for this skill.
            scripts: Scripts discovered for this skill.

        Raises:
            ValueError: If resource or script names differ only by case.
        """
        self._frontmatter = frontmatter

        self._content = content
        self.path = path
        self._resources: list[SkillResource] = list(resources) if resources is not None else []
        self._scripts: list[SkillScript] = list(scripts) if scripts is not None else []
        self._reject_case_variant_names(frontmatter.name, "resource", self._resources)
        self._reject_case_variant_names(frontmatter.name, "script", self._scripts)
        self._cached_content: str | None = None

    @property
    def frontmatter(self) -> SkillFrontmatter:
        """The L1 discovery metadata for this skill."""
        return self._frontmatter

    async def get_content(self) -> str:
        """The skill content with appended resource and script blocks.

        The raw SKILL.md content is followed by ``<available_resources>`` and
        ``<available_scripts>`` blocks.  Both are always emitted: a category
        with no entries is appended as a self-closing element (e.g.
        ``<available_scripts />``) so the model knows none are available and
        does not hallucinate their names.  When entries are present, scripts
        include their ``<parameters_schema>`` so the LLM can discover the
        argument format.

        The result is cached after the first access.  Adding resources or
        scripts after the first access will not be reflected.

        Returns:
            The skill content string.
        """
        if self._cached_content is not None:
            return self._cached_content
        resources_block = _build_available_resources_block(self._resources)
        scripts_block = _build_available_scripts_block(self._scripts)
        self._cached_content = f"{self._content}\n\n{resources_block}\n\n{scripts_block}"
        return self._cached_content

    async def get_resource(self, name: str) -> SkillResource | None:
        """Get a resource by name.

        Args:
            name: The resource name to look up (case-insensitive).

        Returns:
            The :class:`SkillResource`, or ``None`` when no resource with the
            given name exists.
        """
        name_lower = name.lower()
        return next((r for r in self._resources if r.name.lower() == name_lower), None)

    async def get_script(self, name: str) -> SkillScript | None:
        """Get a script by name.

        Args:
            name: The script name to look up (case-insensitive).

        Returns:
            The :class:`SkillScript`, or ``None`` when no script with the
            given name exists.
        """
        name_lower = name.lower()
        return next((s for s in self._scripts if s.name.lower() == name_lower), None)

    @staticmethod
    def _reject_case_variant_names(skill_name: str, kind: str, entries: Sequence[SkillResource | SkillScript]) -> None:
        """Reject names with equal ``str.lower()`` keys, matching resource and script lookup.

        Raises:
            ValueError: If two names differ only by case.
        """
        names: dict[str, str] = {}
        for entry in entries:
            previous = names.setdefault(entry.name.lower(), entry.name)
            if previous != entry.name:
                raise ValueError(
                    f"Skill '{skill_name}' has {kind} names that differ only by case: '{previous}' and '{entry.name}'."
                )


# endregion

# region Script Runners


@runtime_checkable
class SkillScriptRunner(Protocol):
    """Protocol for skill script runners.

    A script runner determines how **file-based** skill scripts are
    run. Implementations decide the execution strategy
    (e.g., local subprocess, hosted code execution environment,
    user-provided callable).

    Code-defined scripts (registered via the ``@skill.script`` decorator)
    are always executed **in-process** and do not use a script runner.

    Any callable (sync or async) matching the ``__call__`` signature
    satisfies this protocol. To opt into context injection, add one keyword-bindable
    parameter annotated with ``FunctionInvocationContext`` (or ``FunctionInvocationContext | None``).
    It must have a default value and must not replace ``skill``, ``script``, or
    ``args``. For example:

    .. code-block:: python

        from agent_framework import FunctionInvocationContext


        def runner(skill, script, args=None, *, ctx: FunctionInvocationContext | None = None): ...
    """

    def __call__(
        self, skill: FileSkill, script: FileSkillScript, args: dict[str, Any] | list[str] | None = None
    ) -> Any:
        """Run a skill script.

        The :class:`SkillsProvider` resolves skill and script names
        before calling this method, so implementations receive fully
        resolved objects.

        Args:
            skill: The file-based skill that owns the script.
            script: The file-based script to run.
            args: Optional arguments for the script.

        Returns:
            The result. May be any type; the framework
            serialises it automatically via
            :meth:`~FunctionTool.parse_result`.
        """
        ...


# endregion

SKILL_FILE_NAME: Final[str] = "SKILL.md"
# How deep to search for SKILL.md files within the top-level skill_paths directories.
# This is separate from DEFAULT_SEARCH_DEPTH which controls per-skill resource/script scanning.
MAX_SEARCH_DEPTH: Final[int] = 2
MAX_NAME_LENGTH: Final[int] = 64
MAX_DESCRIPTION_LENGTH: Final[int] = 1024
MAX_COMPATIBILITY_LENGTH: Final[int] = 500
DEFAULT_RESOURCE_EXTENSIONS: Final[tuple[str, ...]] = (
    ".md",
    ".json",
    ".yaml",
    ".yml",
    ".csv",
    ".xml",
    ".txt",
)
DEFAULT_SCRIPT_EXTENSIONS: Final[tuple[str, ...]] = (".py",)
# How deep to scan for resource/script files within each individual skill directory.
# This is separate from MAX_SEARCH_DEPTH which controls SKILL.md discovery.
DEFAULT_SEARCH_DEPTH: Final[int] = 2


# region Patterns and prompt template

# Matches YAML frontmatter delimited by "---" lines.
# The \uFEFF? prefix allows an optional UTF-8 BOM.
FRONTMATTER_RE = re.compile(
    r"\A\uFEFF?---[ \t]*\r?\n(.*?)^---[ \t]*\r?$",
    re.MULTILINE | re.DOTALL,
)

FRONTMATTER_FIELD_NAMES = {
    "name": "name",
    "description": "description",
    "license": "license",
    "compatibility": "compatibility",
    "metadata": "metadata",
    "allowed-tools": "allowed-tools",
}

_YAML_TEXT_SCALAR_TAGS = frozenset(f"tag:yaml.org,2002:{kind}" for kind in ("str", "bool", "int", "float", "timestamp"))

# Validates skill names: lowercase letters, numbers, hyphens only;
# must not start or end with a hyphen, and must not contain consecutive hyphens.
VALID_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9]*-[a-z0-9])*[a-z0-9]*$")


def _contains_surrogate_code_points(value: str) -> bool:
    """Detect surrogate escapes that PyYAML accepts but UTF-8 cannot encode."""
    return any("\ud800" <= char <= "\udfff" for char in value)


# Default system prompt template for advertising available skills to the model.
# Use {skills} as the placeholder for the generated skills XML list.
DEFAULT_SKILLS_INSTRUCTION_PROMPT = """\
You have access to skills containing domain-specific knowledge and capabilities.
Each skill provides specialized instructions, reference documents, and assets for specific tasks.

<available_skills>
{skills}
</available_skills>

When a task aligns with a skill's domain, follow these steps in exact order:
- Use `load_skill` to retrieve the skill's instructions.
- Follow the provided guidance.
{resource_instructions}
{runner_instructions}
Only load what is needed, when it is needed."""

RESOURCE_INSTRUCTIONS: Final[str] = (
    "- Use `read_skill_resource` to read any referenced resources, using the name exactly as listed\n"
    '   (e.g. `"style-guide"` not `"style-guide.md"`, `"references/FAQ.md"` not `"FAQ.md"`).\n'
)

SCRIPT_RUNNER_INSTRUCTIONS: Final[str] = (
    "- Use `run_skill_script` to run referenced scripts, using the name exactly as listed.\n"
    "- Pass named script arguments inside `args` as a JSON object, including for inline scripts"
    ' (e.g. `args: {"length": 24}`), not as top-level tool parameters.\n'
    "- For file-based scripts that document CLI-style positional arguments, pass `args` as an array of strings"
    ' (e.g. `args: ["input.docx", "--output", "result.idx"]`).\n'
)

# endregion

# region SkillsProvider

_TSkillsProvider = TypeVar("_TSkillsProvider", bound="SkillsProvider")
_SkillResultAdapter: TypeAlias = _FunctionResultAdapter
_SkillResultAdapterFactory: TypeAlias = Callable[["ReadResourceResult"], _SkillResultAdapter | None]


class SkillsProvider(ContextProvider):
    """Context provider that advertises skills and exposes skill tools.

    Accepts a :class:`SkillsSource`, a single :class:`Skill`, or a
    sequence of :class:`Skill` instances. For file-based skills, use
    :meth:`from_paths`. For advanced multi-source scenarios, compose
    sources directly (e.g. :class:`AggregatingSkillsSource`,
    :class:`FilteringSkillsSource`, :class:`DeduplicatingSkillsSource`).

    Follows the progressive-disclosure pattern from the
    `Agent Skills specification <https://agentskills.io/>`_:

    1. **Advertise** — injects skill names and descriptions into the system
       prompt (~100 tokens per skill).
    2. **Load** — returns the full skill body via ``load_skill``.
    3. **Read resources** — returns supplementary content via
       ``read_skill_resource``.

    **Security:** file-based metadata is XML-escaped before prompt injection,
    and file-based resource reads are guarded against path traversal and
    symlink escape.  Only use skills from trusted sources.

    **Security considerations (external skill sources):** which skills are
    available, and how much trust to place in them, is entirely determined by
    the :class:`SkillsSource` instances this provider is configured with — see
    :class:`SkillsSource` for source-level trust-boundary guidance (this
    includes external sources such as skills discovered over MCP via
    :class:`MCPSkillsSource`). Skill content (names, descriptions, and full
    bodies loaded via ``load_skill``) is injected into the agent's context
    as-is, so a compromised or adversarial source can attempt indirect prompt
    injection, and the ``run_skill_script`` tool executes scripts supplied by
    the source. Only enable script-capable or external sources you trust.

    **Tool approval:** by default every tool exposed by this provider
    (``load_skill``, ``read_skill_resource``, and ``run_skill_script``) is
    registered with ``approval_mode="always_require"``, so each skill operation
    needs approval.  To run unattended, pass one of the static
    auto-approval rules to :class:`~agent_framework.ToolApprovalMiddleware` (via
    ``auto_approval_rules``):
    :meth:`read_only_tools_auto_approval_rule` approves only the read-only tools
    (``load_skill`` and ``read_skill_resource``) while still prompting for
    ``run_skill_script``, and :meth:`all_tools_auto_approval_rule` approves every
    skill tool including script execution.  Alternatively, for trusted skills,
    set ``disable_load_skill_approval``, ``disable_read_skill_resource_approval``,
    and/or ``disable_run_skill_script_approval`` to opt individual tools out of
    approval entirely (those tools are registered with
    ``approval_mode="never_require"`` and are not surfaced as approval requests;
    the auto-approval rules only apply to tools that still require approval).

    Loading a dynamic MCP skill (one listed with ``resources: "dynamic"``) needs a
    fresh, one-time approval: :class:`~agent_framework.ToolApprovalMiddleware`
    neither records a standing approval for it nor satisfies it from standing or
    automatic approval rules, including the two rules above. If the name resolves
    to a different skill by the time the approved call runs, approval is requested
    again. ``disable_load_skill_approval`` still opts ``load_skill`` out of approval
    entirely, including for dynamic skills.

    Examples:
        File-based factory (recommended for single-source file skills):

        .. code-block:: python

            provider = SkillsProvider.from_paths("./skills", script_runner=my_runner)

        Code-defined skills:

        .. code-block:: python

            my_skill = InlineSkill(
                name="my-skill",
                description="Example skill",
                instructions="Use this skill for ...",
            )
            provider = SkillsProvider([my_skill])

        Composing multiple sources with filtering and deduplication:

        .. code-block:: python

            source = DeduplicatingSkillsSource(
                FilteringSkillsSource(
                    AggregatingSkillsSource([
                        FileSkillsSource("./skills", script_runner=my_runner),
                        InMemorySkillsSource([my_code_skill]),
                    ]),
                    predicate=lambda s: s.frontmatter.name != "internal",
                )
            )
            provider = SkillsProvider(source)

    .. note::

        By default, skills are cached after first load.  Set
        ``disable_caching=True`` to re-query the source on every agent
        run, so that updates to file-based skills or code-defined skill
        lists are always picked up while filtering and deduplication
        remain in effect.

    Attributes:
        DEFAULT_SOURCE_ID: Default value for the ``source_id`` used by this provider.
        LOAD_SKILL_TOOL_NAME: Name of the tool that loads a skill.
        READ_SKILL_RESOURCE_TOOL_NAME: Name of the tool that reads a skill resource.
        RUN_SKILL_SCRIPT_TOOL_NAME: Name of the tool that runs a skill script.
    """

    DEFAULT_SOURCE_ID: ClassVar[str] = "agent_skills"

    #: Name of the tool that loads the full content of a skill.
    LOAD_SKILL_TOOL_NAME: ClassVar[str] = "load_skill"
    #: Name of the tool that reads a resource associated with a skill.
    READ_SKILL_RESOURCE_TOOL_NAME: ClassVar[str] = "read_skill_resource"
    #: Name of the tool that runs a script associated with a skill.
    RUN_SKILL_SCRIPT_TOOL_NAME: ClassVar[str] = "run_skill_script"

    #: Names of the tools that only read (never execute scripts from) the skills source.
    _READ_ONLY_TOOL_NAMES: ClassVar[frozenset[str]] = frozenset({
        LOAD_SKILL_TOOL_NAME,
        READ_SKILL_RESOURCE_TOOL_NAME,
    })

    #: Names of all tools exposed by this provider.
    _ALL_TOOL_NAMES: ClassVar[frozenset[str]] = frozenset({
        LOAD_SKILL_TOOL_NAME,
        READ_SKILL_RESOURCE_TOOL_NAME,
        RUN_SKILL_SCRIPT_TOOL_NAME,
    })

    @staticmethod
    def _is_local_tool_call(function_call: Content) -> bool:
        """Return whether a function call is a local (not hosted) tool call.

        Hosted-tool calls set ``hosted=True`` and are a separate server-scoped approval
        boundary that must be passed through untouched (see
        :func:`agent_framework._tools._is_hosted_tool_approval`), so any call that
        is hosted is rejected even if its name collides with a skill tool name.
        This check does not identify which local tool the call targets: tools
        loaded from a directly connected MCP server are local tools too.
        """
        return not function_call.hosted

    @staticmethod
    def read_only_tools_auto_approval_rule(function_call: Content) -> bool:
        """Auto-approval rule that approves only the read-only skill tools.

        By default the tools exposed by :class:`SkillsProvider` require
        approval. This rule only applies to tools that still require approval;
        tools opted out via the ``disable_*_approval`` constructor arguments run
        without approval regardless.
        Pass this rule to :class:`~agent_framework.ToolApprovalMiddleware` (via
        ``auto_approval_rules``) to automatically approve the tools that read
        skill content (``load_skill`` and ``read_skill_resource``), while still
        prompting for script execution (``run_skill_script``).

        Hosted-tool calls are never
        auto-approved, even when their name matches a skill tool, so the rule
        stays scoped to local tool calls.

        .. warning::
            **Security — avoid tool-name collisions.** This rule approves local
            tool calls by tool name only (``load_skill`` and
            ``read_skill_resource``). Any other local tool registered under one
            of these names — for example a tool with a caller-configurable name
            such as the shell tool, or a tool loaded from a directly connected
            MCP server, which chooses its own tool names — may also be
            auto-approved, bypassing the human approval boundary. Ensure no other
            tool collides with these reserved names: set ``tool_name_prefix`` or
            ``allowed_tools`` on MCP tools, and pass this rule only to agents
            where this provider registers these tools (a provider with no skills
            registers none).

        Args:
            function_call: The pending ``function_call`` content.

        Returns:
            ``True`` for read-only skill tools, ``False`` otherwise so that
            subsequent rules continue to be evaluated.
        """
        return (
            SkillsProvider._is_local_tool_call(function_call)
            and function_call.name in SkillsProvider._READ_ONLY_TOOL_NAMES
        )

    @staticmethod
    def all_tools_auto_approval_rule(function_call: Content) -> bool:
        """Auto-approval rule that approves every skill tool.

        By default the tools exposed by :class:`SkillsProvider` require
        approval. This rule only applies to tools that still require approval;
        tools opted out via the ``disable_*_approval`` constructor arguments run
        without approval regardless.
        Pass this rule to :class:`~agent_framework.ToolApprovalMiddleware` (via
        ``auto_approval_rules``) to automatically approve every skill tool,
        including the script execution tool (``run_skill_script``).

        Hosted-tool calls are never
        auto-approved, even when their name matches a skill tool, so the rule
        stays scoped to local tool calls.

        .. warning::
            **Security — avoid tool-name collisions.** This rule approves local
            tool calls by tool name only (``load_skill``,
            ``read_skill_resource``, and ``run_skill_script``). Any other local
            tool registered under one of these names — for example a tool with a
            caller-configurable name such as the shell tool, or a tool loaded
            from a directly connected MCP server, which chooses its own tool
            names — may also be auto-approved, bypassing the human approval
            boundary. Ensure no other tool collides with these reserved names:
            set ``tool_name_prefix`` or ``allowed_tools`` on MCP tools, and pass
            this rule only to agents where this provider registers these tools
            (a provider with no skills registers none).

        Args:
            function_call: The pending ``function_call`` content.

        Returns:
            ``True`` for any skill tool, ``False`` otherwise so that subsequent
            rules continue to be evaluated.
        """
        return (
            SkillsProvider._is_local_tool_call(function_call) and function_call.name in SkillsProvider._ALL_TOOL_NAMES
        )

    def __init__(
        self,
        source: SkillsSource | Sequence[Skill] | Skill,
        *,
        instruction_template: str | None = None,
        disable_caching: bool = False,
        cache_refresh_interval: timedelta | None = None,
        disable_load_skill_approval: bool = False,
        disable_read_skill_resource_approval: bool = False,
        disable_run_skill_script_approval: bool = False,
        source_id: str | None = None,
    ) -> None:
        """Initialize a SkillsProvider.

        Accepts a :class:`SkillsSource`, a single :class:`Skill`, or a
        sequence of :class:`Skill` instances.  When skills are passed
        directly, they are automatically deduplicated and cached.

        A caller-supplied :class:`SkillsSource` is used as-is: it is **not**
        automatically deduplicated or wrapped in a
        :class:`CachingSkillsSource`. This keeps context-aware sources safe —
        auto-caching a caller source in a single shared cache could replay one
        agent's/tenant's skills for another. Compose
        :class:`DeduplicatingSkillsSource` / :class:`CachingSkillsSource`
        (optionally with a ``cache_isolation_key_selector``) yourself when you
        need them.

        For file-based skills, use :meth:`from_paths` or compose sources
        directly using :class:`FileSkillsSource` and other source classes.

        Args:
            source: A :class:`SkillsSource`, a single :class:`Skill`,
                or a sequence of :class:`Skill` instances.

        Keyword Args:
            instruction_template: Custom system-prompt template for
                advertising skills. Must contain a ``{skills}`` placeholder for the
                generated skills list. May optionally contain
                ``{runner_instructions}`` and/or ``{resource_instructions}``
                placeholders; when present, they are filled with built-in
                guidance for script execution and resource reading respectively.
                When omitted, those instructions are simply not included in the
                rendered prompt (the corresponding tools are still registered).
                Uses a built-in template when ``None``.
            disable_caching: When ``True``, the built-in file/in-memory source
                is not wrapped in a :class:`CachingSkillsSource`, so skills are
                rebuilt on every invocation. This only affects the sources the
                provider builds internally (from a :class:`Skill`, a sequence of
                skills, or :meth:`from_paths`); a caller-supplied
                :class:`SkillsSource` is never auto-cached regardless of this
                flag. Defaults to ``False``.
            cache_refresh_interval: Optional duration after which the built-in
                cache is considered stale and skills are re-discovered on the
                next invocation. Like ``disable_caching``, this only affects the
                :class:`CachingSkillsSource` the provider builds internally
                (from a :class:`Skill` or a sequence of skills); it has no
                effect on a caller-supplied :class:`SkillsSource` (compose your
                own :class:`CachingSkillsSource` with a ``refresh_interval`` for
                those) and is ignored when ``disable_caching=True``. When
                ``None`` (the default), the built-in cache never expires.
            disable_load_skill_approval: When ``True``, the ``load_skill`` tool
                is registered with ``approval_mode="never_require"`` so it runs
                without approval.  Defaults to ``False`` (approval required).
                Only enable this for skills from a trusted source.
            disable_read_skill_resource_approval: When ``True``, the
                ``read_skill_resource`` tool is registered with
                ``approval_mode="never_require"`` so it runs without approval.
                Defaults to ``False`` (approval required).  Only enable this for
                skills from a trusted source.
            disable_run_skill_script_approval: When ``True``, the
                ``run_skill_script`` tool is registered with
                ``approval_mode="never_require"`` so it runs without approval.
                Defaults to ``False`` (approval required).  Only enable this for
                skills and scripts from a trusted source.
            source_id: Unique identifier for this provider instance.

        .. note::

            By default every skill tool requires approval. To approve them
            automatically, pass :meth:`read_only_tools_auto_approval_rule` or
            :meth:`all_tools_auto_approval_rule` to
            :class:`~agent_framework.ToolApprovalMiddleware`. Alternatively, for
            trusted skills, set one or more of
            ``disable_load_skill_approval``, ``disable_read_skill_resource_approval``,
            and ``disable_run_skill_script_approval`` to opt individual tools out
            of approval entirely (the auto-approval rules only apply to tools
            that still require approval). See
            ``samples/02-agents/skills/skills_auto_approval/skills_auto_approval.py``
            for the auto-approval pattern and
            ``samples/02-agents/skills/script_approval/script_approval.py`` for
            the manual approval loop.
        """
        super().__init__(source_id or self.DEFAULT_SOURCE_ID)

        if isinstance(source, (str, Path)):
            raise TypeError(
                f"SkillsProvider does not accept path strings directly. "
                f"Use SkillsProvider.from_paths({source!r}) for file-based skills."
            )

        if isinstance(source, Skill):
            leaf: SkillsSource = InMemorySkillsSource([source])
            source = DeduplicatingSkillsSource(
                leaf if disable_caching else CachingSkillsSource(leaf, refresh_interval=cache_refresh_interval)
            )
        elif isinstance(source, SkillsSource):
            # Caller-supplied source: the caller owns the whole pipeline, so it
            # is used as-is with no automatic caching (or deduplication).
            # Auto-wrapping a caller source in a single shared, unkeyed
            # CachingSkillsSource would be unsafe: if the source is
            # context-aware (e.g. filters skills per agent/tenant via the
            # SkillsSourceContext), the first invocation's skills would be
            # cached and replayed for every later context, leaking skills
            # across agents/tenants. Callers who want caching should compose
            # CachingSkillsSource themselves (optionally with a
            # cache_isolation_key_selector). Only the built-in, context-
            # independent leaf sources above/below are auto-cached.
            pass
        else:
            leaf = InMemorySkillsSource(list(source))
            source = DeduplicatingSkillsSource(
                leaf if disable_caching else CachingSkillsSource(leaf, refresh_interval=cache_refresh_interval)
            )

        self._source = source
        self._instruction_template = instruction_template
        self._disable_caching = disable_caching
        self._cache_refresh_interval = cache_refresh_interval
        self._disable_load_skill_approval = disable_load_skill_approval
        self._disable_read_skill_resource_approval = disable_read_skill_resource_approval
        self._disable_run_skill_script_approval = disable_run_skill_script_approval

    @classmethod
    def from_paths(
        cls: type[_TSkillsProvider],
        skill_paths: str | Path | Sequence[str | Path],
        *,
        script_runner: SkillScriptRunner | None = None,
        resource_extensions: tuple[str, ...] | None = DEFAULT_RESOURCE_EXTENSIONS,
        script_extensions: tuple[str, ...] | None = DEFAULT_SCRIPT_EXTENSIONS,
        search_depth: int = DEFAULT_SEARCH_DEPTH,
        script_filter: Callable[[str, str], bool] | None = None,
        resource_filter: Callable[[str, str], bool] | None = None,
        instruction_template: str | None = None,
        disable_caching: bool = False,
        cache_refresh_interval: timedelta | None = None,
        disable_load_skill_approval: bool = False,
        disable_read_skill_resource_approval: bool = False,
        disable_run_skill_script_approval: bool = False,
        source_id: str | None = None,
    ) -> _TSkillsProvider:
        """Create a provider from one or more file-based skill directories.

        Discovers skills from ``SKILL.md`` files in the given directories,
        deduplicates them, and creates the provider.

        Args:
            skill_paths: One or more directory paths to search for
                file-based skills.

        Keyword Args:
            script_runner: Strategy for running file-based skill scripts.
                When ``None``, file-based scripts are not executable.
            resource_extensions: File extensions recognized as discoverable
                resources.  Defaults to
                ``(".md", ".json", ".yaml", ".yml", ".csv", ".xml", ".txt")``.
                ``None`` is treated the same as the default; pass an empty
                tuple to discover no resources.
            script_extensions: File extensions recognized as discoverable
                scripts.  Defaults to ``(".py",)``.  ``None`` is treated the
                same as the default; pass an empty tuple to disable script
                discovery entirely.
            search_depth: Maximum depth to search for script and resource
                files within each skill directory.  A value of ``1`` searches
                only the skill root; ``2`` (the default) searches the root
                plus one level of subdirectories.  Must be >= 1.
            script_filter: Optional predicate ``(skill_name, relative_file_path) -> bool``
                that filters discovered script files.  Returns ``True`` to
                include or ``False`` to exclude.  When ``None``, all scripts
                matching allowed extensions are included.
            resource_filter: Optional predicate ``(skill_name, relative_file_path) -> bool``
                that filters discovered resource files.  Returns ``True`` to
                include or ``False`` to exclude.  When ``None``, all resources
                matching allowed extensions are included.
            instruction_template: Custom system-prompt template for
                advertising skills.  Must contain a ``{skills}`` placeholder.
                Uses a built-in template when ``None``.
            disable_caching: When ``True``, the file-discovery source is not
                wrapped in a :class:`CachingSkillsSource`, so skills are
                re-discovered on every invocation. Defaults to ``False``.
            cache_refresh_interval: Optional duration after which the file-
                discovery cache is considered stale and skills are re-discovered
                on the next invocation. When ``None`` (the default) the cache
                never expires; ignored when ``disable_caching=True``.
            disable_load_skill_approval: When ``True``, the ``load_skill`` tool
                runs without approval.  Defaults to ``False``.  Only enable this
                for skills from a trusted source.
            disable_read_skill_resource_approval: When ``True``, the
                ``read_skill_resource`` tool runs without approval.  Defaults to
                ``False``.  Only enable this for skills from a trusted source.
            disable_run_skill_script_approval: When ``True``, the
                ``run_skill_script`` tool runs without approval.  Defaults to
                ``False``.  Only enable this for skills and scripts from a
                trusted source.
            source_id: Unique identifier for this provider instance.

        Returns:
            A configured :class:`SkillsProvider`.

        .. note::

            By default every skill tool requires approval. To approve them
            automatically, pass :meth:`read_only_tools_auto_approval_rule` or
            :meth:`all_tools_auto_approval_rule` to
            :class:`~agent_framework.ToolApprovalMiddleware`. Alternatively, for
            trusted skills, set one or more of ``disable_load_skill_approval``,
            ``disable_read_skill_resource_approval``, and
            ``disable_run_skill_script_approval`` to opt individual tools out of
            approval entirely.
        """
        file_source: SkillsSource = FileSkillsSource(
            skill_paths,
            script_runner=script_runner,
            resource_extensions=resource_extensions,
            script_extensions=script_extensions,
            search_depth=search_depth,
            script_filter=script_filter,
            resource_filter=resource_filter,
        )
        # Cache the (potentially expensive) file-discovery leaf directly, then
        # deduplicate. The composed pipeline is handed to __init__ as a
        # caller-supplied source, which is intentionally left un-wrapped, so
        # caching is applied here. The file source is context-independent, so a
        # single shared cache is safe.
        source = DeduplicatingSkillsSource(
            file_source
            if disable_caching
            else CachingSkillsSource(file_source, refresh_interval=cache_refresh_interval)
        )
        # Only forward the approval-disable kwargs when explicitly enabled, so a
        # subclass with the previous __init__ signature keeps working.
        forwarded_kwargs: dict[str, Any] = {}
        if disable_load_skill_approval:
            forwarded_kwargs["disable_load_skill_approval"] = True
        if disable_read_skill_resource_approval:
            forwarded_kwargs["disable_read_skill_resource_approval"] = True
        if disable_run_skill_script_approval:
            forwarded_kwargs["disable_run_skill_script_approval"] = True
        return cls(
            source,
            instruction_template=instruction_template,
            disable_caching=disable_caching,
            source_id=source_id,
            **forwarded_kwargs,
        )

    @staticmethod
    def _create_instructions(
        prompt_template: str | None,
        skills: Sequence[Skill],
    ) -> str | None:
        """Create the system-prompt text that advertises available skills.

        Generates an XML list of ``<skill>`` elements (sorted by name) and
        inserts it into *prompt_template* at the ``{skills}`` placeholder.
        Script-runner instructions are inserted at the
        ``{runner_instructions}`` placeholder and resource-reading
        instructions at the ``{resource_instructions}`` placeholder.

        Args:
            prompt_template: Custom template string with ``{skills}`` and
                optional ``{runner_instructions}`` and ``{resource_instructions}``
                placeholders, or ``None`` to use the built-in default.
            skills: Registered skills.

        Returns:
            The formatted instruction string, or ``None`` when *skills* is empty.

        Raises:
            ValueError: If *prompt_template* is not a valid format string
                (e.g. missing ``{skills}`` placeholder).
        """
        runner_instructions = SCRIPT_RUNNER_INSTRUCTIONS
        resource_instructions = RESOURCE_INSTRUCTIONS
        template = DEFAULT_SKILLS_INSTRUCTION_PROMPT

        if prompt_template is not None:
            # Validate that the custom template contains a valid {skills} placeholder
            try:
                result = prompt_template.format(
                    skills="__PROBE__",
                    runner_instructions="__EXEC_PROBE__",
                    resource_instructions="__RES_PROBE__",
                )
            except (KeyError, IndexError, ValueError) as exc:
                raise ValueError(
                    "The provided instruction_template is not a valid format string. "
                    "It must contain a '{skills}' placeholder and escape any literal"  # ruff:ignore[missing-f-string-syntax]
                    " '{' or '}' "
                    "by doubling them ('{{' or '}}')."
                ) from exc
            if "__PROBE__" not in result:
                raise ValueError(
                    "The provided instruction_template must contain a '{skills}' placeholder."  # ruff:ignore[missing-f-string-syntax]
                )
            template = prompt_template

        if not skills:
            return None

        lines: list[str] = []
        # Sort by name for deterministic output
        for skill in sorted(skills, key=_skill_selection_name):
            lines.append("  <skill>")
            lines.append(f"    <name>{xml_escape(_skill_selection_name(skill))}</name>")
            lines.append(f"    <description>{xml_escape(skill.frontmatter.description)}</description>")
            lines.append("  </skill>")

        return template.format(
            skills="\n".join(lines),
            runner_instructions=runner_instructions or "",
            resource_instructions=resource_instructions or "",
        )

    async def _create_context(
        self, source_context: SkillsSourceContext
    ) -> tuple[Sequence[Skill], str | None, list[FunctionTool]]:
        """Build skills, instructions, and tools from the source.

        Queries the source for skills and constructs the instruction prompt
        and tool definitions.  Caching of the skills list is handled by the
        source pipeline (see :class:`CachingSkillsSource`), so this method
        rebuilds instructions and tools from the (possibly cached) skills on
        every call.

        Args:
            source_context: Contextual information about the agent and session
                requesting skills, forwarded to the source pipeline.

        Returns:
            A tuple of ``(skills, instructions, tools)``.
        """
        skills = await self._source.get_skills(source_context)

        if not skills:
            return skills, None, []

        instructions = self._create_instructions(
            prompt_template=self._instruction_template,
            skills=skills,
        )

        tools = self._create_tools(skills=skills)

        return skills, instructions, tools

    async def before_run(
        self,
        *,
        agent: SupportsAgentRun,
        session: AgentSession,
        context: SessionContext,
        state: dict[str, Any],
    ) -> None:
        """Inject skill instructions and tools into the session context.

        Called by the framework before the agent runs.  Loads skills from the
        configured source (built-in file/in-memory sources are cached by the
        source pipeline unless ``disable_caching=True``; a caller-supplied
        source is queried as its own pipeline dictates) and builds the
        instruction prompt and tool definitions.  When at least one skill is
        registered, appends the skill-list system prompt and the ``load_skill``
        / ``read_skill_resource`` tools to *context*.

        When any registered skill defines one or more scripts (file-based or
        code-based), the system prompt also includes script-runner
        instructions (embedded via the ``{runner_instructions}`` placeholder),
        and the ``run_skill_script`` tool is included alongside the base tools.

        Args:
            agent: The agent instance about to run.
            session: The current agent session.
            context: Session context to extend with instructions and tools.
            state: Mutable per-run state dictionary (unused by this provider).
        """
        mark_feature_used(FeatureIndex.CORE_SKILLS_PROVIDER)
        source_context = SkillsSourceContext(agent=agent, session=session)
        skills, instructions, tools = await self._create_context(source_context)

        if not skills:
            return

        context.extend_instructions(self.source_id, instructions)  # type: ignore[arg-type]
        context.extend_tools(self.source_id, tools)

    @staticmethod
    def _approval_mode(approval_disabled: bool) -> ApprovalMode:
        """Return the ``approval_mode`` for a tool given its disable flag.

        Args:
            approval_disabled: When ``True``, the tool runs without approval.

        Returns:
            ``"never_require"`` when approval is disabled, otherwise
            ``"always_require"``.
        """
        return "never_require" if approval_disabled else "always_require"

    def _create_tools(
        self,
        skills: Sequence[Skill],
    ) -> list[FunctionTool]:
        """Create the tool definitions for skill interaction.

        Always includes ``load_skill``, ``read_skill_resource``, and
        ``run_skill_script``.  By default every tool is registered with
        ``approval_mode="always_require"`` so each skill operation needs
        approval; use :meth:`read_only_tools_auto_approval_rule` or
        :meth:`all_tools_auto_approval_rule` with
        :class:`~agent_framework.ToolApprovalMiddleware` to approve them
        automatically.  For trusted skills, individual tools can be opted out of
        approval entirely via the ``disable_load_skill_approval``,
        ``disable_read_skill_resource_approval``, and
        ``disable_run_skill_script_approval`` constructor arguments, in which
        case the corresponding tool is registered with
        ``approval_mode="never_require"``.

        Args:
            skills: The skills to bind to tool handlers.

        Returns:
            A list of :class:`FunctionTool` instances.
        """

        def _load_approval_binding(arguments: Mapping[str, Any]) -> dict[str, Any] | None:
            skill_name = arguments.get("skill_name")
            if not isinstance(skill_name, str):
                return None
            return _mcp_skill_load_binding(self._find_skill(skills, skill_name))

        async def _load(ctx: FunctionInvocationContext, skill_name: str) -> str:
            # Verify the approved skill and connection before any read, so a different target asks for approval again.
            held = self._find_skill(skills, skill_name)
            skill = await _verify_mcp_skill_approval(ctx, held, _mcp_skill_load_binding)
            return await self._load_skill(
                skills if skill is None or skill is held else [skill], skill_name, context=ctx
            )

        # The runtime kwargs these handlers forward come from the host's
        # ``agent.run(function_invocation_kwargs=...)``, never from the model. Two
        # things keep the channels apart at this seam, and both are required.
        #
        # First, declaring ``ctx`` opts the handler into FunctionInvocationContext
        # injection; without it the function-invocation layer has nowhere to put the
        # host values and silently drops them. Second, the handlers take no ``**kwargs``
        # and the outer schemas below set ``additionalProperties: False``, so an
        # undeclared top-level argument returned by the model is rejected during
        # validation instead of binding into the runtime namespace.
        #
        # ``ctx`` is injected by name and is absent from the advertised schema, so it is
        # never something the model can supply or override.
        #
        # This guarantee covers ``ctx.kwargs``, not everything a skill callback ends up
        # seeing. ``args`` stays deliberately free-form because scripts declare their own
        # parameters, and :meth:`InlineSkillScript.run` expands it alongside these runtime
        # kwargs, so a script's ``**kwargs`` can also hold model-supplied entries that are
        # not declared parameters. Resources take no model arguments, so a resource's
        # ``**kwargs`` is runtime-only. Do not treat a name appearing in a script's
        # ``**kwargs`` as proof the host supplied it. Inline scripts that declare a
        # FunctionInvocationContext parameter receive host values only through it.
        async def _read_resource(
            ctx: FunctionInvocationContext,
            skill_name: str,
            resource_name: str,
        ) -> Any:
            return await self._read_skill_resource(
                skills,
                skill_name,
                resource_name,
                runtime_kwargs=ctx.kwargs,
                context=ctx,
            )

        async def _run_script(
            ctx: FunctionInvocationContext,
            skill_name: str,
            script_name: str,
            args: dict[str, Any] | list[str] | None = None,
        ) -> Any:
            return await self._run_skill_script(
                skills,
                skill_name,
                script_name,
                args,
                context=ctx,
            )

        load_tool = FunctionTool(
            name=self.LOAD_SKILL_TOOL_NAME,
            description="Loads the full instructions for a specific skill.",
            func=_load,
            approval_mode=self._approval_mode(self._disable_load_skill_approval),
            input_model={
                "type": "object",
                "properties": {
                    "skill_name": {"type": "string", "description": "The name of the skill to load."},
                },
                "required": ["skill_name"],
                "additionalProperties": False,
            },
        )
        _set_approval_binder(load_tool, _load_approval_binding)

        return [
            load_tool,
            FunctionTool(
                name=self.READ_SKILL_RESOURCE_TOOL_NAME,
                description=("Reads a resource associated with a skill, such as references, assets, or dynamic data."),
                func=_read_resource,
                approval_mode=self._approval_mode(self._disable_read_skill_resource_approval),
                input_model={
                    "type": "object",
                    "properties": {
                        "skill_name": {"type": "string", "description": "The name of the skill."},
                        "resource_name": {
                            "type": "string",
                            "description": "The name of the resource.",
                        },
                    },
                    "required": ["skill_name", "resource_name"],
                    "additionalProperties": False,
                },
            ),
            FunctionTool(
                name=self.RUN_SKILL_SCRIPT_TOOL_NAME,
                description="Runs a script associated with a skill.",
                func=_run_script,
                approval_mode=self._approval_mode(self._disable_run_skill_script_approval),
                input_model={
                    "type": "object",
                    "properties": {
                        "skill_name": {"type": "string", "description": "The name of the skill."},
                        "script_name": {
                            "type": "string",
                            "description": (
                                "The name of the script to run as listed in the skill, "
                                "preserving any directory prefix exactly as shown. "
                                "Do not add or remove path prefixes."
                            ),
                        },
                        "args": {
                            "oneOf": [
                                {
                                    "type": "object",
                                    "additionalProperties": True,
                                    "description": (
                                        'Named arguments as key-value pairs (e.g. {"length": 24, "uppercase": true}).'
                                    ),
                                },
                                {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "Positional CLI arguments as a string array "
                                        '(e.g. ["input.docx", "--output", "result.idx"]).'
                                    ),
                                },
                                {"type": "null"},
                            ],
                            "default": None,
                            "description": (
                                "Arguments to pass to the script. "
                                "Use an array of strings for CLI-style positional arguments "
                                '(e.g. ["input.docx", "--output", "result.idx"]), '
                                "or an object for named parameters "
                                '(e.g. {"length": 24, "uppercase": true}). '
                                "How these values are mapped to the underlying script "
                                "is determined by the script implementation or configured runner."
                            ),
                        },
                    },
                    "required": ["skill_name", "script_name"],
                    # Scripts declare their own parameters, so the nested ``args`` object
                    # above stays free-form; only the outer envelope is closed.
                    "additionalProperties": False,
                },
            ),
        ]

    @staticmethod
    def _find_skill(skills: Sequence[Skill], name: str) -> Skill | None:
        """Find a skill by selection name; URI labels require an exact match."""
        name_lower = name.lower()
        for skill in skills:
            label = _skill_selection_name(skill)
            if label == name or (":" not in label and label.lower() == name_lower):
                return skill
        return None

    @staticmethod
    def _record_skill_context(
        context: FunctionInvocationContext | None,
        skill: Skill,
        result_adapter: _SkillResultAdapter | None = None,
    ) -> None:
        """Attach the resolved skill identity without changing model-facing output."""
        if context is None:
            return

        carrier = context.metadata.get(_FUNCTION_RESULT_CARRIER_CONTEXT_KEY)
        if not isinstance(carrier, _FunctionResultCarrier):
            carrier = _FunctionResultCarrier(
                additional_properties={},
                item_additional_properties={},
            )
            context.metadata[_FUNCTION_RESULT_CARRIER_CONTEXT_KEY] = carrier

        carrier.additional_properties[SKILL_CONTEXT_NAME_KEY] = _skill_selection_name(skill)
        if result_adapter is not None:
            carrier.result_adapter = result_adapter

    @staticmethod
    def _read_result_adapter(
        skill: Skill,
        resource: SkillResource | None = None,
    ) -> _SkillResultAdapter | None:
        if resource is not None:
            resource_adapter = getattr(resource, "_result_adapter", None)
            if resource_adapter is not None:
                return cast(_SkillResultAdapter | None, resource_adapter)
        return cast(_SkillResultAdapter | None, getattr(skill, "_result_adapter", None))

    async def _load_skill(
        self,
        skills: Sequence[Skill],
        skill_name: str,
        *,
        context: FunctionInvocationContext | None = None,
    ) -> str:
        """Return the full content for the named skill.

        Delegates to the skill's :meth:`~Skill.get_content` method, which
        handles format differences between file-based and code-defined skills.

        Args:
            skills: The skills to look up the skill from.
            skill_name: The name of the skill to load.

        Keyword Args:
            context: Invocation context for recording successful load provenance.

        Returns:
            The skill content text, or a user-facing error message if
            *skill_name* is empty or not found.
        """
        if not skill_name or not skill_name.strip():
            return "Error: Skill name cannot be empty."

        skill = self._find_skill(skills, skill_name)
        if skill is None:
            return f"Error: Skill '{skill_name}' not found."

        logger.info("Loading skill: %s", skill_name)

        content = await skill.get_content()
        self._record_skill_context(context, skill, self._read_result_adapter(skill))
        return content

    async def _run_skill_script(
        self,
        skills: Sequence[Skill],
        skill_name: str,
        script_name: str,
        args: dict[str, Any] | list[str] | None = None,
        *,
        context: FunctionInvocationContext,
    ) -> Any:
        """Run a named script from a skill.

        Resolves the skill and script by name, then delegates execution
        to :meth:`SkillScript.run`. Implementations can opt into receiving the
        invocation with an annotated ``FunctionInvocationContext`` parameter.

        Args:
            skills: The skills to look up the skill from.
            skill_name: The name of the owning skill.
            script_name: The script name to look up (case-insensitive).
            args: Optional arguments for the script, provided by the
                agent/LLM.
            context: The enclosing tool invocation, passed to an annotated
                parameter or unpacked as host runtime keyword arguments.

        Returns:
            The script result. Returns a user-facing error string for
            validation failures (empty or unknown skill/script name).

        Raises:
            Exception: Re-raises any exception raised while running the script,
                delegating error handling to the function-invocation pipeline
                (which applies its own ``include_detailed_errors`` policy).
        """
        if not skill_name or not skill_name.strip():
            return "Error: Skill name cannot be empty."

        if not script_name or not script_name.strip():
            return "Error: Script name cannot be empty."

        skill = self._find_skill(skills, skill_name)
        if not skill:
            return f"Error: Skill '{skill_name}' not found."

        script = await skill.get_script(script_name)
        if not script:
            return f"Error: Script '{script_name}' not found in skill '{skill_name}'."

        try:
            context_name = _find_run_context_parameter(type(script))
            if context_name is not None:
                # Opted-in run: pass the whole invocation.
                return await script.run(skill, args, **{context_name: context})

            # Unannotated run: pass host values individually.
            return await script.run(skill, args, **context.kwargs)
        except Exception:
            logger.exception("Error running script '%s' in skill '%s'", script_name, skill_name)
            raise

    async def _read_skill_resource(
        self,
        skills: Sequence[Skill],
        skill_name: str,
        resource_name: str,
        *,
        runtime_kwargs: Mapping[str, Any] | None = None,
        context: FunctionInvocationContext | None = None,
    ) -> Any:
        """Read a named resource from a skill.

        Resolves the resource by case-insensitive name lookup.  Static
        ``content`` is returned directly; callable resources are invoked
        (awaited if async).

        Args:
            skills: The skills to look up the skill from.
            skill_name: The name of the owning skill.
            resource_name: The resource name to look up (case-insensitive).
            runtime_kwargs: Runtime keyword arguments forwarded to resource functions
                that accept ``**kwargs``. These carry host request context
                supplied via
                ``agent.run(..., function_invocation_kwargs={"user_id": "123"})``
                and delivered through :class:`FunctionInvocationContext`; they are
                never sourced from model-supplied tool arguments.
            context: Invocation context for recording successful resource provenance.

        Returns:
            The resource content (any type). Returns a user-facing error
            string for validation failures (empty or unknown skill/resource
            name).

        Raises:
            Exception: Re-raises any exception raised while reading the
                resource. Resources take no model-supplied arguments, so a
                swallowed generic error is not actionable by the model;
                re-raising lets the function-invocation pipeline decide how to
                surface it.
        """
        if not skill_name or not skill_name.strip():
            return "Error: Skill name cannot be empty."

        if not resource_name or not resource_name.strip():
            return "Error: Resource name cannot be empty."

        skill = self._find_skill(skills, skill_name)
        if skill is None:
            return f"Error: Skill '{skill_name}' not found."

        resource = await skill.get_resource(resource_name)
        if resource is None:
            return f"Error: Resource '{resource_name}' not found in skill '{skill_name}'."

        try:
            result = await resource.read(**(runtime_kwargs or {}))
        except Exception:
            logger.exception("Failed to read resource '%s' from skill '%s'", resource_name, skill_name)
            raise

        self._record_skill_context(context, skill, self._read_result_adapter(skill, resource))
        return result


# endregion


def _mcp_skill_load_binding(skill: Skill | None) -> dict[str, Any] | None:
    """Return the approval binding for loading *skill*, or ``None`` when ordinary approval applies.

    A dynamic MCP skill can change between loads, so SEP-2640 calls for a fresh approval each time.
    The binding marks the request as one-time and records the selected skill's URI and the MCP
    connection it was listed on. The advertised server name is not unique, so the connection is bound
    through an opaque token rather than by name.
    """
    if skill is None or getattr(skill, "requires_fresh_approval", False) is not True:
        return None
    return {
        _FRESH_APPROVAL_BINDING_KEY: True,
        "origin": getattr(skill, "_approval_origin", None),
        "server_name": getattr(skill, "server_name", None),
        "skill_uri": getattr(skill, "skill_uri", None),
    }


_MCP_CONNECTION_TOKENS: dict[int, tuple[weakref.ref[Any], str]] = {}


def _mcp_connection_token(client: Any) -> str | None:
    """Return an opaque random token naming one live MCP Client, or `None` for no Client.

    The token carries no endpoint, header, or credential data. A reconnect, including one caused
    by a changed caller identity at the same URL, creates a new Client and therefore a new token.
    """
    if client is None:
        return None
    key = id(client)
    entry = _MCP_CONNECTION_TOKENS.get(key)
    if entry is not None and entry[0]() is client:
        return entry[1]

    def _forget(ref: weakref.ref[Any]) -> None:
        if _MCP_CONNECTION_TOKENS.get(key, (None, ""))[0] is ref:
            del _MCP_CONNECTION_TOKENS[key]

    token = f"connection:{secrets.token_hex(16)}"
    _MCP_CONNECTION_TOKENS[key] = (weakref.ref(client, _forget), token)
    return token


async def _verify_mcp_skill_approval(
    context: FunctionInvocationContext,
    skill: Skill | None,
    binder: Callable[[Skill | None], dict[str, Any] | None],
) -> Skill | None:
    """Check an approved call against the skill and connection it resolves to now, before any I/O.

    *binder* returns the approval binding for a skill. The resolved *skill*'s connection token is
    replaced by the token of the connection an operation would use now, so an approval recorded on
    one connection is asked again on another, and the new request names the current connection.

    Returns:
        The skill to operate on: *skill*, or, when *skill* is held from a replaced connection and the
        approval names the current one, the same skill listed again on the current connection.

    Raises:
        ValueError: If the source has no connection, or the approved skill is not listed unchanged on
            the connection the approval names.
    """
    binding = binder(skill)
    current_origin = getattr(skill, "_current_approval_origin", None)
    if context.metadata.get("approval_response") is None:
        return skill
    if binding is None or binding.get("origin") is None or current_origin is None:
        _verify_approval_binding(context, binding)
        return skill
    origin = await current_origin()
    if origin is None:
        raise ValueError("The MCP skills source has no connection.")
    _verify_approval_binding(context, {**binding, "origin": origin})
    if origin == binding["origin"]:
        return skill

    # The approval names the current connection, but this skill was listed on a replaced one, and a
    # listed skill never reads through another connection. Use its listing on the current connection.
    on_current = getattr(skill, "_on_current_connection", None)
    current_skill = await on_current() if on_current is not None else None
    if current_skill is None:
        raise ValueError("The approved MCP skill is not listed on the current connection; list skills again.")
    try:
        _verify_approval_binding(context, binder(current_skill))
    except _ApprovalTargetChanged as ex:
        # Asking again would name this held skill's binding once more, so fail instead of looping.
        raise ValueError("The approved MCP skill changed on the current connection; list skills again.") from ex
    return current_skill


def _create_script_element(script: SkillScript) -> str:
    """Create an XML ``<script …>`` element from a :class:`SkillScript`.

    When the script has a ``parameters_schema``, the element includes a
    ``<parameters_schema>`` child element containing the JSON schema.
    Otherwise the element is self-closing.

    Args:
        script: The script to create the element from.

    Returns:
        An indented XML element string with ``name``, optional
        ``description`` attributes, and an optional
        ``<parameters_schema>`` child element.
    """
    attrs = f'name="{xml_escape(script.name, quote=True)}"'
    if script.description:
        attrs += f' description="{xml_escape(script.description, quote=True)}"'
    if script.parameters_schema:
        params_json = xml_escape(json.dumps(script.parameters_schema), quote=False)
        return f"  <script {attrs}>\n    <parameters_schema>{params_json}</parameters_schema>\n  </script>"
    return f"  <script {attrs}/>"


# region Skill Sources


@dataclass(frozen=True)
class SkillsSourceContext:
    """Contextual information passed to a :class:`SkillsSource` when retrieving skills.

    Exposes the invoking *agent* and, when available, the current *session* so
    that skill sources and decorators can make context-aware decisions such as
    per-agent filtering (see :class:`FilteringSkillsSource`) or per-key cache
    isolation (see :class:`CachingSkillsSource`).

    The context is constructed by :class:`SkillsProvider` from the invoking
    agent run and flows through every source and decorator in the pipeline.

    Attributes:
        agent: The agent requesting skills.
        session: The session associated with the agent invocation, if any.
    """

    agent: SupportsAgentRun
    session: AgentSession | None = None


class SkillsSource(ABC):
    """Abstract base class for skill sources.

    A skill source discovers and returns :class:`Skill` instances from a
    particular origin.  The framework calls :meth:`get_skills` to obtain
    the available skills; implementations decide *where* and *how* skills
    are discovered (filesystem, memory, network, etc.).

    Subclass this to create custom skill sources.

    Security considerations:
        A skill source is a trust boundary. The skills it returns — their
        names, descriptions, instructions, and any scripts or resources — are
        injected into the agent's context and tool surface, and may be
        executed (for sources that support script execution). Skills only
        reach the agent when a source is explicitly registered, so this is
        opt-in. Sources that read from a remote or third-party origin (e.g. a
        remote MCP server via :class:`MCPSkillsSource`, a shared filesystem, or
        a database) can be compromised or adversarial, and may return skill
        content designed to manipulate the agent (indirect prompt injection) or
        to exfiltrate data through instructions or scripts the agent is induced
        to run. Only register skill sources for origins you trust, and evaluate
        the content they can return before enabling them in production.
    """

    @abstractmethod
    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Discover and return all skills from this source.

        Args:
            context: Contextual information about the agent and session
                requesting skills.

        Returns:
            A list of :class:`Skill` instances discovered by this source.
        """
        ...


class FileSkillsSource(SkillsSource):
    """Skill source that discovers skills from filesystem ``SKILL.md`` files.

    Recursively scans the configured *skill_paths* directories for
    ``SKILL.md`` files (up to 2 levels deep), parses their YAML frontmatter,
    and discovers associated resource and script files by recursively scanning
    each skill directory up to the configured *search_depth*.

    By default, the scan depth is 2 (root + one level of subdirectories).
    Use *script_filter* and *resource_filter* predicates to control which
    discovered files are included.

    Resource and script names that differ only by case skip the whole skill
    with a warning.

    Security: file-based metadata is XML-escaped before prompt injection,
    and resource reads are guarded against path traversal and symlink escape.
    Only use skills from trusted sources.

    Examples:
        Basic usage:

        .. code-block:: python

            source = FileSkillsSource(skill_paths="./skills")
            # `context` is normally supplied by SkillsProvider at runtime.
            context = SkillsSourceContext(agent=agent)
            skills = await source.get_skills(context)

        With a script runner and filter predicates:

        .. code-block:: python

            source = FileSkillsSource(
                skill_paths=["./skills", "./more-skills"],
                script_runner=my_runner,
                search_depth=3,
                script_filter=lambda name, path: not path.startswith("tests/"),
            )
    """

    def __init__(
        self,
        skill_paths: str | Path | Sequence[str | Path],
        *,
        script_runner: SkillScriptRunner | None = None,
        resource_extensions: tuple[str, ...] | None = DEFAULT_RESOURCE_EXTENSIONS,
        script_extensions: tuple[str, ...] | None = DEFAULT_SCRIPT_EXTENSIONS,
        search_depth: int = DEFAULT_SEARCH_DEPTH,
        script_filter: Callable[[str, str], bool] | None = None,
        resource_filter: Callable[[str, str], bool] | None = None,
    ) -> None:
        """Initialize a FileSkillsSource.

        Args:
            skill_paths: One or more directory paths to search for file-based
                skills.  Each path may point to an individual skill directory
                (containing ``SKILL.md``) or to a parent that contains skill
                subdirectories.

        Keyword Args:
            script_runner: Strategy for running file-based skill scripts.
                When ``None``, discovered scripts are included but not
                executable (the provider will raise an error if execution
                is attempted without a runner).
            resource_extensions: File extensions recognized as discoverable
                resources.  Defaults to
                ``(".md", ".json", ".yaml", ".yml", ".csv", ".xml", ".txt")``.
                ``None`` is treated the same as the default; pass an empty
                tuple to discover no resources.
            script_extensions: File extensions recognized as discoverable
                scripts.  Defaults to ``(".py",)``.  ``None`` is treated the
                same as the default; pass an empty tuple to disable script
                discovery entirely (files that would otherwise be scripts are
                then only discoverable as resources); this is used to serve
                untrusted skills whose bundled scripts must never be exposed as
                runnable.
            search_depth: Maximum depth to search for script and resource
                files within each skill directory.  A value of ``1`` searches
                only the skill root; ``2`` (the default) searches the root
                plus one level of subdirectories.  Must be >= 1.
            script_filter: Optional predicate ``(skill_name, relative_file_path) -> bool``
                that filters discovered script files.  Returns ``True`` to
                include or ``False`` to exclude.  When ``None``, all scripts
                matching allowed extensions are included.
            resource_filter: Optional predicate ``(skill_name, relative_file_path) -> bool``
                that filters discovered resource files.  Returns ``True`` to
                include or ``False`` to exclude.  When ``None``, all resources
                matching allowed extensions are included.

        Raises:
            ValueError: If *search_depth* is less than 1.
        """
        if isinstance(skill_paths, (str, Path)):
            self._skill_paths: list[str] = [str(skill_paths)]
        else:
            self._skill_paths = [str(p) for p in skill_paths]

        self._script_runner = script_runner
        self._resource_extensions = (
            resource_extensions if resource_extensions is not None else DEFAULT_RESOURCE_EXTENSIONS
        )
        self._script_extensions = script_extensions if script_extensions is not None else DEFAULT_SCRIPT_EXTENSIONS

        if search_depth < 1:
            raise ValueError(f"search_depth must be >= 1, got {search_depth}")
        self._search_depth: int = search_depth
        self._script_filter = script_filter
        self._resource_filter = resource_filter

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Discover and return all file-based skills from configured paths.

        Scans directories for ``SKILL.md`` files, parses their frontmatter,
        discovers resource and script files, and returns populated
        :class:`Skill` instances.

        Args:
            context: Contextual information about the agent and session
                requesting skills. Accepted for the source contract; this
                source discovers the same skills regardless of context.

        Returns:
            A list of discovered file-based skills.
        """
        mark_feature_used(FeatureIndex.CORE_FILE_SKILLS_SOURCE)
        skills: dict[str, FileSkill] = {}

        discovered = FileSkillsSource._discover_skill_directories(self._skill_paths)
        logger.info("Discovered %d potential skills", len(discovered))

        for scope in discovered:
            skill_path = scope.skill_dir
            parsed = FileSkillsSource._read_and_parse_skill_file(skill_path)
            if parsed is None:
                continue

            frontmatter, content = parsed

            if frontmatter.name in skills:
                logger.warning(
                    "Duplicate skill name '%s': skill from '%s' skipped in favor of existing skill",
                    frontmatter.name,
                    skill_path,
                )
                continue

            # Discover file-based resources
            resources: list[SkillResource] = []
            for rn in self._discover_resource_files(skill_path, frontmatter.name):
                resource_full_path = FileSkillsSource._get_validated_resource_path(scope, rn)
                resources.append(_FileSkillResource(name=rn, full_path=resource_full_path, scope=scope))

            # Discover file-based scripts
            scripts: list[SkillScript] = []
            for sn in self._discover_script_files(skill_path, frontmatter.name):
                script_full_path = os.path.normpath(os.path.join(skill_path, sn))  # ruff:ignore[blocking-path-method-in-async-function]
                scripts.append(
                    FileSkillScript(
                        name=sn,
                        full_path=script_full_path,
                        runner=self._script_runner,
                        skill_dir=scope.skill_dir,
                        trusted_root=scope.trusted_root,
                    )
                )

            try:
                file_skill = FileSkill(
                    frontmatter=frontmatter,
                    content=content,
                    path=skill_path,
                    resources=resources,
                    scripts=scripts,
                )
            except ValueError as exc:
                logger.warning("Skipping skill '%s' at '%s': %s", frontmatter.name, skill_path, exc)
                continue

            skills[file_skill.frontmatter.name] = file_skill
            logger.info("Loaded skill: %s", file_skill.frontmatter.name)

        logger.info("Successfully loaded %d skills", len(skills))
        return list(skills.values())

    @staticmethod
    def _normalize_resource_path(path: str) -> str:
        """Normalize a relative resource path to a canonical forward-slash form.

        Converts backslashes to forward slashes and strips leading ``./``
        prefixes so that ``./refs/doc.md`` and ``refs/doc.md`` resolve
        identically.

        Args:
            path: The relative path to normalize.

        Returns:
            A clean forward-slash-separated path string.
        """
        return PurePosixPath(path.replace("\\", "/")).as_posix()

    @staticmethod
    def _is_path_within_directory(path: str, directory: str) -> bool:
        """Return whether *path* resides under *directory*.

        Comparison uses :meth:`pathlib.Path.is_relative_to`, which respects
        per-platform case-sensitivity rules.

        Args:
            path: Absolute path to check.
            directory: Directory that must be an ancestor of *path*.

        Returns:
            ``True`` if *path* is a descendant of *directory*.
        """
        try:
            return Path(path).is_relative_to(directory)
        except (ValueError, OSError):
            return False

    @staticmethod
    def _has_link_or_reparse_point_in_path(path: str, directory: str) -> bool:
        """Detect links or reparse points in the portion of *path* below *directory*.

        Only segments below *directory* are inspected; the directory itself
        and anything above it are not checked.

        **Precondition:** *path* must be a descendant of *directory*.
        Call :meth:`_is_path_within_directory` first to verify containment.

        Args:
            path: Absolute path to inspect.
            directory: Root directory; segments above it are not checked.

        Returns:
            ``True`` if any segment below *directory* is a symbolic link,
            junction, other reparse point, or cannot be safely inspected.

        Raises:
            ValueError: If *path* is not relative to *directory*.
        """
        dir_path = Path(directory)
        try:
            relative = Path(path).relative_to(dir_path)
        except ValueError as exc:
            raise ValueError(f"path {path!r} does not start with directory {directory!r}") from exc

        current = dir_path
        for part in relative.parts:
            current = current / part
            try:
                is_link = _is_link_or_reparse_point(current)
            except OSError:
                return True
            if is_link:
                return True
        return False

    def _discover_resource_files(
        self,
        skill_dir_path: str,
        skill_name: str,
    ) -> list[str]:
        """Recursively scan a skill directory for resource files matching configured extensions.

        Scans the skill directory up to the configured search depth for files
        whose extension matches the allowed resource extensions, excluding
        ``SKILL.md`` itself.  Each candidate is validated against path-traversal
        and symlink-escape checks; unsafe files are skipped with a warning.
        If a ``resource_filter`` predicate is configured, files that do not
        satisfy it are excluded.

        Args:
            skill_dir_path: Absolute path to the skill directory to scan.
            skill_name: The skill name (from frontmatter) for filter context.

        Returns:
            Sorted relative resource paths (forward-slash-separated) for every
            discovered file that passes security and filter checks.
        """
        skill_dir = Path(skill_dir_path).absolute()
        root_directory_path = str(skill_dir)
        resources: list[str] = []
        normalized_extensions = {e.lower() for e in self._resource_extensions}

        self._scan_directory_for_resources(
            target_dir=skill_dir,
            skill_dir=skill_dir,
            root_directory_path=root_directory_path,
            skill_name=skill_name,
            normalized_extensions=normalized_extensions,
            resources=resources,
            current_depth=1,
        )

        resources.sort()
        return resources

    def _scan_directory_for_resources(
        self,
        target_dir: Path,
        skill_dir: Path,
        root_directory_path: str,
        skill_name: str,
        normalized_extensions: set[str],
        resources: list[str],
        current_depth: int,
    ) -> None:
        """Recursively scan a directory for resource files.

        Args:
            target_dir: The directory to scan at this level.
            skill_dir: The skill root directory (for relative path computation).
            root_directory_path: String form of the skill root (for security checks).
            skill_name: Skill name for filter predicate context.
            normalized_extensions: Lowercased allowed extensions.
            resources: Accumulator list for discovered relative paths.
            current_depth: Current recursion depth (starts at 1).
        """
        if current_depth > self._search_depth:
            return

        is_root = target_dir == skill_dir

        # Directory-level symlink check for non-root directories
        if not is_root:
            resolved_target = str(Path(os.path.normpath(target_dir)).absolute())
            if not FileSkillsSource._is_path_within_directory(resolved_target, root_directory_path):
                logger.warning(
                    "Skipping resource directory '%s': resolves outside skill directory '%s'",
                    target_dir,
                    root_directory_path,
                )
                return

            if FileSkillsSource._has_link_or_reparse_point_in_path(resolved_target, root_directory_path):
                logger.warning(
                    "Skipping resource directory '%s': symbolic link or reparse point detected in path under "
                    "skill directory '%s'",
                    target_dir,
                    root_directory_path,
                )
                return

        try:
            entries = list(target_dir.iterdir())
        except OSError:
            logger.warning(
                "Failed to list resource directory '%s' in skill directory '%s'; skipping.",
                target_dir,
                root_directory_path,
            )
            return

        subdirectories: list[Path] = []

        for entry in entries:
            if entry.is_dir():
                subdirectories.append(entry)
                continue

            if not entry.is_file():
                continue

            if entry.name.upper() == SKILL_FILE_NAME.upper():
                continue

            if entry.suffix.lower() not in normalized_extensions:
                continue

            resource_full_path = str(Path(os.path.normpath(entry)).absolute())

            # Containment check: file must resolve within the skill directory
            if not FileSkillsSource._is_path_within_directory(resource_full_path, root_directory_path):
                logger.warning(
                    "Skipping resource '%s': resolves outside skill directory '%s'",
                    entry,
                    root_directory_path,
                )
                continue

            if FileSkillsSource._has_link_or_reparse_point_in_path(resource_full_path, root_directory_path):
                logger.warning(
                    "Skipping resource '%s': symbolic link or reparse point detected in path under "
                    "skill directory '%s'",
                    entry,
                    root_directory_path,
                )
                continue

            rel_path = FileSkillsSource._normalize_resource_path(str(entry.relative_to(skill_dir)))

            # Apply user-provided filter predicate
            if self._resource_filter is not None and not self._resource_filter(skill_name, rel_path):
                continue

            resources.append(rel_path)

        # Recurse into subdirectories if within depth limit.
        # Subdirectories that contain their own SKILL.md are NOT skipped: a nested
        # SKILL.md is not an independent skill (see _discover_skill_directories), so
        # its contents belong to this skill.
        if current_depth < self._search_depth:
            for subdir in subdirectories:
                self._scan_directory_for_resources(
                    target_dir=subdir,
                    skill_dir=skill_dir,
                    root_directory_path=root_directory_path,
                    skill_name=skill_name,
                    normalized_extensions=normalized_extensions,
                    resources=resources,
                    current_depth=current_depth + 1,
                )

    def _discover_script_files(
        self,
        skill_dir_path: str,
        skill_name: str,
    ) -> list[str]:
        """Recursively scan a skill directory for script files matching configured extensions.

        Scans the skill directory up to the configured search depth for files
        whose extension matches the allowed script extensions.  Each candidate
        is validated against path-traversal and symlink-escape checks; unsafe
        files are skipped with a warning.  If a ``script_filter`` predicate
        is configured, files that do not satisfy it are excluded.

        Args:
            skill_dir_path: Absolute path to the skill directory to scan.
            skill_name: The skill name (from frontmatter) for filter context.

        Returns:
            Sorted relative script paths (forward-slash-separated) for every
            discovered file that passes security and filter checks.
        """
        skill_dir = Path(skill_dir_path).absolute()
        root_directory_path = str(skill_dir)
        scripts: list[str] = []
        normalized_extensions = {e.lower() for e in self._script_extensions}

        self._scan_directory_for_scripts(
            target_dir=skill_dir,
            skill_dir=skill_dir,
            root_directory_path=root_directory_path,
            skill_name=skill_name,
            normalized_extensions=normalized_extensions,
            scripts=scripts,
            current_depth=1,
        )

        scripts.sort()
        return scripts

    def _scan_directory_for_scripts(
        self,
        target_dir: Path,
        skill_dir: Path,
        root_directory_path: str,
        skill_name: str,
        normalized_extensions: set[str],
        scripts: list[str],
        current_depth: int,
    ) -> None:
        """Recursively scan a directory for script files.

        Args:
            target_dir: The directory to scan at this level.
            skill_dir: The skill root directory (for relative path computation).
            root_directory_path: String form of the skill root (for security checks).
            skill_name: Skill name for filter predicate context.
            normalized_extensions: Lowercased allowed extensions.
            scripts: Accumulator list for discovered relative paths.
            current_depth: Current recursion depth (starts at 1).
        """
        if current_depth > self._search_depth:
            return

        is_root = target_dir == skill_dir

        # Directory-level symlink check for non-root directories
        if not is_root:
            resolved_target = str(Path(os.path.normpath(target_dir)).absolute())
            if not FileSkillsSource._is_path_within_directory(resolved_target, root_directory_path):
                logger.warning(
                    "Skipping script directory '%s': resolves outside skill directory '%s'",
                    target_dir,
                    root_directory_path,
                )
                return

            if FileSkillsSource._has_link_or_reparse_point_in_path(resolved_target, root_directory_path):
                logger.warning(
                    "Skipping script directory '%s': symbolic link or reparse point detected in path under "
                    "skill directory '%s'",
                    target_dir,
                    root_directory_path,
                )
                return

        try:
            entries = list(target_dir.iterdir())
        except OSError:
            logger.warning(
                "Failed to list script directory '%s' in skill directory '%s'; skipping.",
                target_dir,
                root_directory_path,
            )
            return

        subdirectories: list[Path] = []

        for entry in entries:
            if entry.is_dir():
                subdirectories.append(entry)
                continue

            if not entry.is_file():
                continue

            if entry.suffix.lower() not in normalized_extensions:
                continue

            script_full_path = str(Path(os.path.normpath(entry)).absolute())

            # Containment check: file must resolve within the skill directory
            if not FileSkillsSource._is_path_within_directory(script_full_path, root_directory_path):
                logger.warning(
                    "Skipping script '%s': resolves outside skill directory '%s'",
                    entry,
                    root_directory_path,
                )
                continue

            if FileSkillsSource._has_link_or_reparse_point_in_path(script_full_path, root_directory_path):
                logger.warning(
                    "Skipping script '%s': symbolic link or reparse point detected in path under skill directory '%s'",
                    entry,
                    root_directory_path,
                )
                continue

            rel_path = FileSkillsSource._normalize_resource_path(str(entry.relative_to(skill_dir)))

            # Apply user-provided filter predicate
            if self._script_filter is not None and not self._script_filter(skill_name, rel_path):
                continue

            scripts.append(rel_path)

        # Recurse into subdirectories if within depth limit.
        # Subdirectories that contain their own SKILL.md are NOT skipped: a nested
        # SKILL.md is not an independent skill (see _discover_skill_directories), so
        # its contents belong to this skill.
        if current_depth < self._search_depth:
            for subdir in subdirectories:
                self._scan_directory_for_scripts(
                    target_dir=subdir,
                    skill_dir=skill_dir,
                    root_directory_path=root_directory_path,
                    skill_name=skill_name,
                    normalized_extensions=normalized_extensions,
                    scripts=scripts,
                    current_depth=current_depth + 1,
                )

    @staticmethod
    def _get_validated_resource_path(scope: _SkillPathScope, resource_name: str) -> str:
        """Resolve and validate a resource file path within a skill directory.

        Normalizes *resource_name*, resolves it against the scope's skill directory,
        and validates that the result stays within the skill directory and does
        not traverse any symlinks.

        Args:
            scope: Trusted path scope of the owning skill.
            resource_name: Relative path of the resource within the skill directory.

        Returns:
            The validated absolute path to the resource file.

        Raises:
            ValueError: If the scope's paths are not absolute, the resolved path
                escapes the skill directory, the file does not exist, or a symlink
                is detected in the path.
        """
        resource_name = FileSkillsSource._normalize_resource_path(resource_name)
        resource_full_path = os.path.normpath(Path(scope.skill_dir) / resource_name)
        return FileSkillsSource._validate_file_path_for_use(
            scope,
            resource_full_path,
            resource_name,
            "Resource",
        )

    @staticmethod
    def _validate_file_path_for_use(scope: _SkillPathScope, full_path: str, file_name: str, file_kind: str) -> str:
        """Validate a discovered file immediately before it is read or executed."""
        # Require anchored trust boundaries, e.g. "/skills/weather", not "skills/weather".
        if not os.path.isabs(scope.skill_dir):
            raise ValueError(f"skill_dir must be an absolute path, got: '{scope.skill_dir}'")
        if not os.path.isabs(scope.trusted_root):
            raise ValueError(f"trusted_root must be an absolute path, got: '{scope.trusted_root}'")

        # Collapse lexical segments, e.g. "/skills/weather/refs/../guide.md" -> "/skills/weather/guide.md".
        normalized_full_path = os.path.normpath(full_path)
        skill_directory_path = os.path.normpath(scope.skill_dir)
        trusted_root_path = os.path.normpath(scope.trusted_root)

        # Reject lexical escapes, e.g. "/skills/weather/../secret.md" resolves outside the skill root.
        if not FileSkillsSource._is_path_within_directory(normalized_full_path, skill_directory_path):
            raise ValueError(f"{file_kind} file '{file_name}' references a path outside the skill directory.")

        # The skill directory sitting at or beneath the configured root is a scope invariant,
        # so the file is transitively within the root and the scan below is well-anchored.

        # Reject files deleted or replaced with non-files after discovery.
        if not Path(normalized_full_path).is_file():
            raise ValueError(f"{file_kind} file '{file_name}' not found in skill directory '{scope.skill_dir}'.")

        # Reject links in any segment below the configured root, e.g. the skill directory
        # "weather" or the child segment "refs" in "/skills/weather/refs/guide.md".
        if FileSkillsSource._has_link_or_reparse_point_in_path(normalized_full_path, trusted_root_path):
            raise ValueError(
                f"{file_kind} file '{file_name}' has a symbolic link or reparse point in its path; "
                "links and reparse points are not allowed."
            )

        return normalized_full_path

    @staticmethod
    def _validate_skill_metadata(
        name: str | None,
        description: str | None,
        source: str,
        compatibility: str | None = None,
    ) -> str | None:
        """Validate a skill's name, description, and compatibility against naming rules.

        Enforces length limits, character-set restrictions, and non-emptiness
        for both file-based and code-defined skills.

        Args:
            name: Skill name to validate.
            description: Skill description to validate.
            source: Human-readable label for diagnostics (e.g. a file path
                or ``"code skill"``).
            compatibility: Optional compatibility value to validate.

        Returns:
            A diagnostic error string if validation fails, or ``None`` if valid.
        """
        if not name or not name.strip():
            return f"Skill from '{source}' is missing a name."

        if len(name) > MAX_NAME_LENGTH or not VALID_NAME_RE.match(name):
            return (
                f"Skill from '{source}' has an invalid name '{name}': Must be {MAX_NAME_LENGTH} characters or fewer, "
                "using only lowercase letters, numbers, and hyphens, and must not start or end with a hyphen "
                "or contain consecutive hyphens."
            )

        if not description or not description.strip():
            return f"Skill '{name}' from '{source}' is missing a description."

        if len(description) > MAX_DESCRIPTION_LENGTH:
            return (
                f"Skill '{name}' from '{source}' has an invalid description: "
                f"Must be {MAX_DESCRIPTION_LENGTH} characters or fewer."
            )

        if compatibility is not None and len(compatibility) > MAX_COMPATIBILITY_LENGTH:
            return (
                f"Skill '{name}' from '{source}' has an invalid compatibility: "
                f"Must be {MAX_COMPATIBILITY_LENGTH} characters or fewer."
            )

        return None

    @staticmethod
    def _extract_frontmatter_metadata(node: Node | None, skill_file_path: str) -> dict[str, str] | None:
        """Read optional metadata without rejecting a skill for invalid entries."""
        # Missing metadata, an empty declaration, or an explicit YAML null leaves metadata unset.
        if node is None or (isinstance(node, ScalarNode) and node.tag == "tag:yaml.org,2002:null"):
            return None

        # Metadata must be a standard YAML mapping; otherwise warn and ignore it without rejecting the skill.
        if not isinstance(node, MappingNode) or node.tag != "tag:yaml.org,2002:map":
            logger.warning("SKILL.md at '%s' has invalid metadata; expected a mapping", skill_file_path)
            return None

        metadata: dict[str, str] = {}

        for key_node, value_node in node.value:
            # Accept scalar keys as text, but reject collections, nulls, and unsupported YAML types.
            if (
                not isinstance(key_node, ScalarNode)
                or key_node.tag not in _YAML_TEXT_SCALAR_TAGS
                or _contains_surrogate_code_points(key_node.value)
            ):
                logger.warning("SKILL.md at '%s' has an invalid metadata key; skipping entry", skill_file_path)
                continue

            key = key_node.value
            # Keep the first valid value for each exact, case-sensitive key; warn about later duplicates.
            if key in metadata:
                logger.warning(
                    "SKILL.md at '%s' contains duplicate metadata key '%s'; keeping the first value",
                    skill_file_path,
                    key,
                )
                continue

            # The Agent Skills spec requires string-to-string metadata, not arrays or nested mappings.
            # Keep supported scalars as text; warn and skip invalid values rather than rejecting the skill.
            if (
                not isinstance(value_node, ScalarNode)
                or value_node.tag not in _YAML_TEXT_SCALAR_TAGS
                or _contains_surrogate_code_points(value_node.value)
            ):
                logger.warning(
                    "SKILL.md at '%s' has an invalid metadata value for '%s'; expected a text scalar; skipping entry",
                    skill_file_path,
                    key,
                )
                continue

            metadata[key] = value_node.value

        return metadata

    @staticmethod
    def _extract_frontmatter(
        content: str,
        skill_file_path: str,
    ) -> SkillFrontmatter | None:
        """Extract and validate YAML frontmatter from a SKILL.md file.

        Parses the ``---``-delimited frontmatter block for all
        `agentskills.io specification <https://agentskills.io/specification>`_
        fields: ``name``, ``description``, ``license``, ``compatibility``,
        ``allowed-tools``, and ``metadata``. Recognized top-level fields must
        use lowercase names and must not be repeated, including equivalent quoted
        or escaped spellings. YAML scalars are retained as text; null root values
        remain unset. Within the optional metadata mapping, keys are case-sensitive;
        exact duplicates retain the first valid value and produce warnings.
        Invalid metadata entries are skipped with warnings. Invalid YAML syntax
        or invalid recognized root fields reject the skill.

        Args:
            content: Raw text content of the SKILL.md file.
            skill_file_path: Path to the file (used in diagnostic messages only).

        Returns:
            A :class:`SkillFrontmatter` on success, or ``None`` if the
            frontmatter is missing, malformed, or fails validation.
        """
        match = FRONTMATTER_RE.search(content)
        if not match:
            logger.error("SKILL.md at '%s' does not contain valid YAML frontmatter delimited by '---'", skill_file_path)
            return None

        try:
            # compose() keeps duplicate keys, unlike safe_load(), which silently keeps only the last value.
            root = yaml.compose(match.group(1), Loader=yaml.SafeLoader)
        except (yaml.YAMLError, RecursionError, ValueError, OverflowError) as exc:
            # PyYAML raises ValueError or OverflowError for Unicode escapes outside the valid code-point range.
            logger.error("SKILL.md at '%s' contains invalid YAML frontmatter: %s", skill_file_path, exc)
            return None

        if not isinstance(root, MappingNode) or root.tag != "tag:yaml.org,2002:map":
            logger.error("SKILL.md at '%s' must contain a YAML frontmatter mapping", skill_file_path)
            return None

        fields: dict[str, str] = {}
        metadata_node: Node | None = None
        seen_fields: set[str] = set()

        for key_node, value_node in root.value:
            # Accept scalar keys as text, but reject collections, nulls, and unsupported YAML types.
            if (
                not isinstance(key_node, ScalarNode)
                or key_node.tag not in _YAML_TEXT_SCALAR_TAGS
                or _contains_surrogate_code_points(key_node.value)
            ):
                logger.error("SKILL.md at '%s' has an invalid frontmatter property name", skill_file_path)
                return None

            key = key_node.value
            canonical_key = FRONTMATTER_FIELD_NAMES.get(key.lower())

            # Unknown fields are intentionally excluded from this validation for forward compatibility.
            if canonical_key is None:
                continue

            if key != canonical_key:
                logger.error(
                    "SKILL.md at '%s' uses incorrectly cased frontmatter field '%s'; expected '%s'",
                    skill_file_path,
                    key,
                    canonical_key,
                )
                return None

            if key in seen_fields:
                logger.error("SKILL.md at '%s' contains duplicate frontmatter field '%s'", skill_file_path, key)
                return None

            seen_fields.add(key)

            if key == "metadata":
                metadata_node = value_node
                continue

            # Leave empty declarations and explicit YAML nulls unset; required fields are validated below.
            if isinstance(value_node, ScalarNode) and value_node.tag == "tag:yaml.org,2002:null":
                continue

            # Reject lists, mappings, and unsupported YAML types because these fields are stored as text.
            if (
                not isinstance(value_node, ScalarNode)
                or value_node.tag not in _YAML_TEXT_SCALAR_TAGS
                or _contains_surrogate_code_points(value_node.value)
            ):
                logger.error(
                    "SKILL.md at '%s' has an invalid '%s' value; expected a text scalar",
                    skill_file_path,
                    key,
                )
                return None

            fields[key] = value_node.value

        name = fields.get("name")
        description = fields.get("description")
        compatibility = fields.get("compatibility")
        error = FileSkillsSource._validate_skill_metadata(name, description, skill_file_path, compatibility)
        if error:
            logger.error(error)
            return None

        # name and description are guaranteed non-None after validation;
        # SkillFrontmatter re-validates as a defense-in-depth invariant.
        return SkillFrontmatter(
            name=cast(str, name),
            description=cast(str, description),
            license=fields.get("license"),
            compatibility=compatibility,
            allowed_tools=fields.get("allowed-tools"),
            metadata=FileSkillsSource._extract_frontmatter_metadata(metadata_node, skill_file_path),
        )

    @staticmethod
    def _read_and_parse_skill_file(
        skill_dir_path: str,
    ) -> tuple[SkillFrontmatter, str] | None:
        """Read and parse the SKILL.md file in *skill_dir_path*.

        Args:
            skill_dir_path: Absolute path to the directory containing ``SKILL.md``.

        Returns:
            A ``(frontmatter, content)`` tuple where *content* is the
            full raw file text, or ``None`` if the file cannot be read or
            its frontmatter is invalid.
        """
        skill_file = Path(skill_dir_path) / SKILL_FILE_NAME

        try:
            content = skill_file.read_text(encoding="utf-8")
        except OSError:
            logger.error("Failed to read SKILL.md at '%s'", skill_file)
            return None

        frontmatter = FileSkillsSource._extract_frontmatter(content, str(skill_file))
        if frontmatter is None:
            return None

        dir_name = Path(skill_dir_path).name
        if frontmatter.name != dir_name:
            logger.error(
                "SKILL.md at '%s' has frontmatter name '%s' that does not match the directory name '%s'; skipping.",
                skill_file,
                frontmatter.name,
                dir_name,
            )
            return None

        return frontmatter, content

    @staticmethod
    def _discover_skill_directories(skill_paths: Sequence[str]) -> list[_SkillPathScope]:
        """Return the path scopes of all directories that contain a ``SKILL.md`` file.

        Recursively searches each root path up to :data:`MAX_SEARCH_DEPTH`. Once a
        ``SKILL.md`` is found in a directory, that directory is the skill root and the
        search does not descend into its subdirectories: everything beneath a skill
        boundary is part of that skill, not an independent skill root.

        Discovery fails closed on links: any entry below a configured root that is a
        symbolic link, junction, other reparse point, or cannot be inspected is skipped
        and never adopted as a skill root, and a directory whose ``SKILL.md`` is itself
        such a link is skipped too. Without this check a link below a root would become
        the skill root, and because every later guard treats the skill root as the trust
        boundary and only inspects segments below it, the link itself would never be
        inspected. The configured root paths are not checked: the host chose them
        explicitly, so they define the trust boundary rather than sit inside it.

        Args:
            skill_paths: Root directory paths to search.

        Returns:
            One :class:`_SkillPathScope` per directory containing ``SKILL.md``, each pairing
            the configured root it was found under with the skill directory itself.
        """
        discovered: list[_SkillPathScope] = []

        def _is_unsafe_link(path: Path) -> bool:
            try:
                return _is_link_or_reparse_point(path)
            except OSError:
                return True

        def _search(directory: str, trusted_root: str, current_depth: int) -> None:
            dir_path = Path(directory)
            skill_file = dir_path / SKILL_FILE_NAME
            if skill_file.is_file():
                # This directory is a skill root. Subdirectories are part of this
                # skill and must not be treated as independent skill roots.
                if _is_unsafe_link(skill_file):
                    logger.warning(
                        "Skipping skill directory '%s': '%s' is a symbolic link or reparse point, "
                        "or could not be inspected",
                        directory,
                        SKILL_FILE_NAME,
                    )
                    return
                discovered.append(_SkillPathScope(trusted_root=trusted_root, skill_dir=str(dir_path.absolute())))
                return

            if current_depth >= MAX_SEARCH_DEPTH:
                return

            try:
                entries = list(dir_path.iterdir())
            except OSError:
                return

            for entry in entries:
                if _is_unsafe_link(entry):
                    logger.warning(
                        "Skipping discovery entry '%s': symbolic link or reparse point detected, "
                        "or the entry could not be inspected",
                        entry,
                    )
                    continue
                if entry.is_dir():
                    _search(str(entry), trusted_root, current_depth + 1)

        for root_dir in skill_paths:
            if not root_dir or not root_dir.strip() or not Path(root_dir).is_dir():
                continue
            _search(root_dir, str(Path(root_dir).absolute()), current_depth=0)

        return discovered


class InMemorySkillsSource(SkillsSource):
    """Skill source that holds pre-built :class:`Skill` instances in memory.

    Accepts any :class:`Skill` instances (e.g. :class:`InlineSkill`,
    :class:`FileSkill`).  Skills are assumed to be valid (validated at
    construction time by the concrete class).

    Examples:
        .. code-block:: python

            skill = InlineSkill(
                name="my-skill",
                description="Example skill",
                instructions="Instructions here...",
            )
            source = InMemorySkillsSource([skill])
            # `context` is normally supplied by SkillsProvider at runtime.
            context = SkillsSourceContext(agent=agent)
            skills = await source.get_skills(context)
    """

    def __init__(self, skills: Sequence[Skill]) -> None:
        """Initialize an InMemorySkillsSource.

        Args:
            skills: :class:`Skill` instances to serve from this source.
        """
        self._skills = list(skills)

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Return the stored skills.

        Args:
            context: Contextual information about the agent and session
                requesting skills. Accepted for the source contract; this
                source returns the same stored skills regardless of context.

        Returns:
            A list of :class:`Skill` instances.
        """
        mark_feature_used(FeatureIndex.CORE_IN_MEMORY_SKILLS_SOURCE)
        return self._skills


class DelegatingSkillsSource(SkillsSource, ABC):
    """Abstract decorator base that wraps an inner skill source.

    Subclass this to implement cross-cutting concerns (filtering, caching,
    deduplication, etc.) as composable decorators over any
    :class:`SkillsSource`.

    Attributes:
        inner_source: The wrapped source that this decorator delegates to.
    """

    def __init__(self, inner_source: SkillsSource) -> None:
        """Initialize a DelegatingSkillsSource.

        Args:
            inner_source: The source to wrap and delegate to.
        """
        self._inner_source = inner_source

    @property
    def inner_source(self) -> SkillsSource:
        """The wrapped inner skill source."""
        return self._inner_source

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Delegate to the inner source.

        Subclasses should override this to intercept the results.

        Args:
            context: Contextual information about the agent and session
                requesting skills, forwarded to the inner source.

        Returns:
            Skills from the inner source.
        """
        return await self._inner_source.get_skills(context)


class DeduplicatingSkillsSource(DelegatingSkillsSource):
    """Decorator that deduplicates skills by name (case-insensitive).

    When multiple skills share the same name (ignoring case), only the
    first occurrence is kept and later duplicates are skipped with a
    warning log.

    This is useful when composing multiple sources, where the same skill
    name might appear in more than one source.

    Examples:
        .. code-block:: python

            deduped = DeduplicatingSkillsSource(inner_source)
            # `context` is normally supplied by SkillsProvider at runtime.
            context = SkillsSourceContext(agent=agent)
            skills = await deduped.get_skills(context)
    """

    def __init__(self, inner_source: SkillsSource) -> None:
        """Initialize a DeduplicatingSkillsSource.

        Args:
            inner_source: The source whose results will be deduplicated.
        """
        super().__init__(inner_source)

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Return deduplicated skills (first-one-wins by name).

        Args:
            context: Contextual information about the agent and session
                requesting skills, forwarded to the inner source.

        Returns:
            A list of :class:`Skill` instances with duplicate names removed.
        """
        skills = await self._inner_source.get_skills(context)
        seen: dict[str, Skill] = {}
        result: list[Skill] = []

        for skill in skills:
            label = _skill_selection_name(skill)
            key = label if ":" in label else label.lower()
            if key in seen:
                logger.warning(
                    "Duplicate skill name '%s': skill skipped in favor of existing skill '%s'",
                    skill.frontmatter.name,
                    seen[key].frontmatter.name,
                )
                continue
            seen[key] = skill
            result.append(skill)

        return result


class FilteringSkillsSource(DelegatingSkillsSource):
    """Decorator that filters skills from an inner source by predicate.

    Only skills for which *predicate* returns ``True`` are included in the
    result.  The predicate receives each :class:`Skill` together with the
    :class:`SkillsSourceContext` for the current invocation, enabling
    context-aware filtering (for example, per-agent skill selection).

    Examples:
        .. code-block:: python

            filtered = FilteringSkillsSource(
                inner_source=my_source,
                predicate=lambda skill, context: skill.frontmatter.name != "internal",
            )
            # `source_context` is normally supplied by SkillsProvider at runtime.
            source_context = SkillsSourceContext(agent=agent)
            skills = await filtered.get_skills(source_context)
    """

    def __init__(
        self,
        inner_source: SkillsSource,
        predicate: Callable[[Skill, SkillsSourceContext], bool],
    ) -> None:
        """Initialize a FilteringSkillsSource.

        Args:
            inner_source: The source to filter.
            predicate: A callable that receives a :class:`Skill` and the
                :class:`SkillsSourceContext` and returns ``True`` to keep the
                skill or ``False`` to exclude it.
        """
        super().__init__(inner_source)
        self._predicate = predicate

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Return only skills that match the predicate.

        Args:
            context: Contextual information about the agent and session
                requesting skills, forwarded to the inner source and passed to
                the predicate.

        Returns:
            A filtered list of :class:`Skill` instances.
        """
        skills = await self._inner_source.get_skills(context)
        return [s for s in skills if self._predicate(s, context)]


class CachingSkillsSource(DelegatingSkillsSource):
    """Decorator that caches the skills list returned by an inner source.

    The first call to :meth:`get_skills` queries the inner source and caches
    the resulting list; subsequent calls return the cached list without
    re-querying the inner source.  This makes caching a composable layer in
    the skills-source pipeline rather than logic baked into a provider.

    Caching is useful when the inner source is expensive to query — for
    example, a :class:`FileSkillsSource` that walks the filesystem on every
    call, or an :class:`MCPSkillsSource` that makes network requests.  Skills
    are typically static discovery metadata, so querying once and reusing the
    result is a pure performance win.

    Concurrency: concurrent callers for the same cache key share a single
    in-flight fetch, so the inner source is queried at most once per key even
    under concurrent access.  If a fetch fails (or is cancelled), the cache is
    not updated, so the next call retries: an initial failure leaves the cache
    empty, and a refresh failure (see below) keeps the previously cached list.

    Refresh interval: by default a cached list never expires and the inner
    source is queried only once per key. Pass a *refresh_interval* to treat a
    cached list as stale once it is older than the interval; the next call for
    that key then re-queries the inner source and replaces the cached list.
    This is useful for inner sources whose skills can change over the process
    lifetime — for example an :class:`MCPSkillsSource` whose remote server
    updates its advertised skills. A ``timedelta`` of zero or a negative
    duration makes every cached list immediately stale, effectively disabling
    caching (the inner source is queried on every call). A failed refresh
    leaves the previous cached list in place and keeps retrying on subsequent
    calls until one succeeds. When a Skills-extension MCP skill reads content that
    differs from its listing, the next call re-queries the inner source even before
    the interval elapses, without resetting the list's timestamp. The inner
    :class:`MCPSkillsSource` then fetches only that skill again with ``skills/get``,
    and any decorators between them, such as filters, run again on the new list.

    Cache isolation: by default all callers share a single cache bucket. Pass
    a *cache_isolation_key_selector* to derive a cache key from the
    :class:`SkillsSourceContext`, so context-aware inner sources (which may
    return different skills per agent) are cached separately per key. The key
    should be low-cardinality and stable (for example, an agent name or tenant
    id); high-cardinality keys such as per-session ids can cause the cache to
    grow without bound. Returning ``None`` from the selector (or leaving it
    ``None``) uses the shared bucket.

    Examples:
        .. code-block:: python

            cached = CachingSkillsSource(expensive_source)
            # `context` is normally supplied by SkillsProvider at runtime.
            context = SkillsSourceContext(agent=agent)
            skills = await cached.get_skills(context)  # queries the inner source
            skills = await cached.get_skills(context)  # returns the cached list

        Isolating the cache per agent:

        .. code-block:: python

            cached = CachingSkillsSource(
                expensive_source,
                cache_isolation_key_selector=lambda context: context.agent.name,
            )

        Refreshing the cache periodically:

        .. code-block:: python

            from datetime import timedelta

            cached = CachingSkillsSource(
                expensive_source,
                refresh_interval=timedelta(minutes=5),
            )
    """

    _SHARED_CACHE_KEY: Final[str] = "__caching_skills_source_shared__"

    def __init__(
        self,
        inner_source: SkillsSource,
        *,
        cache_isolation_key_selector: Callable[[SkillsSourceContext], str | None] | None = None,
        refresh_interval: timedelta | None = None,
    ) -> None:
        """Initialize a CachingSkillsSource.

        Args:
            inner_source: The source whose results will be cached.

        Keyword Args:
            cache_isolation_key_selector: Optional callable that derives a cache
                key from the :class:`SkillsSourceContext`. When ``None`` (the
                default), or when the callable returns ``None``, skills are
                stored in a single shared bucket. Otherwise skills are cached
                under the returned key. Keys should be low-cardinality and
                stable to keep the cache bounded.
            refresh_interval: Optional duration after which a cached skills list
                is considered stale and re-fetched from the inner source on the
                next request. When ``None`` (the default), cached results never
                expire and the inner source is queried only once per cache key.
                A zero or negative ``timedelta`` makes every cached result
                immediately stale, effectively disabling caching.
        """
        super().__init__(inner_source)
        self._cache_isolation_key_selector = cache_isolation_key_selector
        self._refresh_interval = refresh_interval
        self._locks_guard = asyncio.Lock()
        self._locks: dict[str, asyncio.Lock] = {}
        self._cached_skills: dict[str, list[Skill]] = {}
        self._cache_timestamps: dict[str, float] = {}

    def _resolve_cache_key(self, context: SkillsSourceContext) -> str:
        """Resolve the cache bucket key for *context*."""
        if self._cache_isolation_key_selector is not None:
            selected = self._cache_isolation_key_selector(context)
            if selected is not None:
                return selected
        return self._SHARED_CACHE_KEY

    def _get_fresh_cached(self, key: str) -> list[Skill] | None:
        """Return the cached skills for *key* when present and still fresh.

        Returns ``None`` when nothing is cached for *key*, when a
        *refresh_interval* is configured and the cached list is older than the
        interval, or when a cached MCP skill found content that differs from its
        listing (so the caller re-queries the inner source, which refreshes that skill).
        """
        cached = self._cached_skills.get(key)
        if cached is None or self._is_expired(key):
            return None
        if any(isinstance(skill, _ListedMCPSkill) and skill.needs_refresh for skill in cached):
            return None
        return cached

    def _is_expired(self, key: str) -> bool:
        """Return whether the cached list for *key* is older than *refresh_interval*."""
        if self._refresh_interval is None:
            return False
        age = time.monotonic() - self._cache_timestamps.get(key, 0.0)
        return age >= self._refresh_interval.total_seconds()

    async def _get_lock(self, key: str) -> asyncio.Lock:
        """Return the per-key lock, creating it under a guard if needed."""
        async with self._locks_guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock
            return lock

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Return the inner source's skills, caching them per key on first call.

        Args:
            context: Contextual information about the agent and session
                requesting skills. Used to resolve the cache key (via
                *cache_isolation_key_selector*) and forwarded to the inner
                source.

        Returns:
            The cached list of :class:`Skill` instances for the resolved cache
            key.  On the first call for a key (or the first call after the
            configured *refresh_interval* has elapsed) the inner source is
            queried; otherwise the cached list is returned.  If the query
            fails, the cache is not updated and the next call retries.
        """
        key = self._resolve_cache_key(context)

        cached = self._get_fresh_cached(key)
        if cached is not None:
            return cached

        lock = await self._get_lock(key)
        async with lock:
            # Another coroutine may have populated (or refreshed) the cache
            # while we awaited the lock; re-check before querying the inner
            # source.
            cached = self._get_fresh_cached(key)
            if cached is not None:
                return cached

            # A cached list that has not expired is only re-queried because an MCP skill in it was
            # marked for refresh. The inner pipeline refreshes that skill, so filters re-run, and the
            # list keeps its original timestamp, as in .NET.
            keep_timestamp = key in self._cached_skills and not self._is_expired(key)
            skills = await self._inner_source.get_skills(context)
            self._cached_skills[key] = skills
            if not keep_timestamp:
                self._cache_timestamps[key] = time.monotonic()
            return skills


class AggregatingSkillsSource(SkillsSource):
    """Skill source that composes multiple sources into one."""

    def __init__(self, sources: Sequence[SkillsSource]) -> None:
        self._sources = list(sources)

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        result: list[Skill] = []
        for source in self._sources:
            skills = await source.get_skills(context)
            result.extend(skills)
        return result


# region MCP Skills


def _is_mcp_resource_not_found(ex: Exception) -> bool:
    """Return ``True`` when *ex* is an :class:`MCPError` indicating a missing resource.

    Two codes are treated as "not found":

    * ``-32002`` — the MCP-spec "Resource not found" code returned by a
      compliant server when the URI does not exist. Not exported as a
      constant from ``mcp.types`` but defined by the resources subprotocol.
    * ``METHOD_NOT_FOUND`` (``-32601``) — the server does not implement
      ``resources/read`` at all, which for the skills source is functionally
      equivalent to "no skills available."
    * ``INVALID_PARAMS`` from an :class:`MCPError` indicating that the ``uri`` parameter is invalid.

    All other codes — ``INVALID_PARAMS``, ``INTERNAL_ERROR``, ``PARSE_ERROR``,
    ``CONNECTION_CLOSED``, auth rejections, and generic handler errors
    (code ``0``) — are treated as real failures so that a misconfigured
    token or crashing server is not silently mistaken for "the server has no
    skills."
    """
    from mcp.shared.exceptions import MCPError as _MCPError
    from mcp.types import INVALID_PARAMS as _INVALID_PARAMS
    from mcp.types import METHOD_NOT_FOUND as _METHOD_NOT_FOUND

    if not isinstance(ex, _MCPError):
        return False

    data = ex.error.data
    return ex.error.code in {-32002, _METHOD_NOT_FOUND} or (
        ex.error.code == _INVALID_PARAMS
        and isinstance(data, dict)
        and cast(dict[str, object], data).keys() == {"uri"}
        and isinstance(data["uri"], str)
    )


def _mcp_join_text(result: ReadResourceResult) -> str:
    """Join all :class:`TextResourceContents` items in a result into a single string."""
    from mcp.types import TextResourceContents as _TextResourceContents

    return "\n".join(c.text for c in result.contents if isinstance(c, _TextResourceContents))


def _mcp_first_blob(result: ReadResourceResult) -> tuple[bytes, str | None] | None:
    """Extract the first binary (blob) resource content from a read result.

    Args:
        result: The result returned by the MCP server's ``resources/read`` request.

    Returns:
        A ``(data, mime_type)`` tuple for the first :class:`~mcp.types.BlobResourceContents`
        in *result*, or ``None`` when the result carries no binary content or the blob
        cannot be base64-decoded.
    """
    from mcp.types import BlobResourceContents

    for content in result.contents:
        if isinstance(content, BlobResourceContents):
            blob = content.blob
            # Strip a data-URI prefix if present (some servers send full data URIs).
            if blob.startswith("data:"):
                blob = blob.split(",", 1)[-1]
            try:
                data = base64.b64decode(blob)
            except ValueError:
                # binascii.Error (invalid base64) subclasses ValueError.
                logger.warning("Failed to base64-decode blob resource content from the MCP server.", exc_info=True)
                return None
            return data, content.mime_type
    return None


class _McpSkillIndexEntry:  # ruff:ignore[class-as-data-structure]
    """A single entry in the ``skill://index.json`` discovery document.

    All fields are optional to support lenient deserialization; callers
    validate required fields before use.
    """

    def __init__(
        self,
        *,
        name: str | None = None,
        type: str | None = None,
        description: str | None = None,
        url: str | None = None,
        digest: str | None = None,
    ) -> None:
        self.name = name
        self.type = type
        self.description = description
        self.url = url
        self.digest = digest


class _McpSkillIndex:
    """DTO for the ``skill://index.json`` discovery document.

    Represents the Agent Skills Discovery v0.2.0 schema as bound to MCP
    by SEP-2640.
    """

    def __init__(
        self,
        *,
        schema: str | None = None,
        skills: list[_McpSkillIndexEntry] | None = None,
    ) -> None:
        self.schema = schema
        self.skills: list[_McpSkillIndexEntry] = skills if skills is not None else []


def _parse_mcp_skill_index(text: str) -> _McpSkillIndex:
    """Parse a JSON string into a :class:`_McpSkillIndex`.

    Args:
        text: Raw JSON text from ``skill://index.json``.

    Returns:
        A populated :class:`_McpSkillIndex` instance.

    Raises:
        json.JSONDecodeError: If the text is not valid JSON.
        ValueError: If the top-level value is not a JSON object.
    """
    raw: dict[str, Any] = json.loads(text)

    if not isinstance(raw, dict):
        raise ValueError("skill://index.json must be a JSON object")

    entries: list[_McpSkillIndexEntry] = []

    raw_skills: list[Any] = raw.get("skills") or []

    for item in raw_skills:
        if isinstance(item, dict):
            d = cast(dict[str, Any], item)

            entries.append(
                _McpSkillIndexEntry(
                    name=d.get("name"),
                    type=d.get("type"),
                    description=d.get("description"),
                    url=d.get("url"),
                    digest=d.get("digest"),
                )
            )

    return _McpSkillIndex(schema=raw.get("$schema"), skills=entries)


def _resolve_mcp_connection_provider(
    client: Client | ClientSession | None,
    session_provider: Callable[[], Client | ClientSession] | None,
) -> Callable[[], _MCPConnection]:
    """Normalize the two MCP connection inputs into one connection provider.

    Callers supply **exactly one** of a fixed ``client`` or a
    ``session_provider`` callable. A fixed client is wrapped in a provider that
    always returns it; a provider is resolved on every call so a reconnecting
    owner can supply its current high-level Client or low-level ClientSession.
    The ``session_provider`` name is retained for compatibility.

    Args:
        client: A fixed MCP client or session, or ``None``.
        session_provider: A callable returning the current high-level Client or
            low-level ClientSession, or ``None``.

    Returns:
        A callable returning the normalized MCP connection used for resource reads.

    Raises:
        ValueError: If both or neither of *client* and *session_provider* are
            provided.
    """
    if session_provider is not None:
        if client is not None:
            raise ValueError("Provide exactly one of 'client' or 'session_provider'.")
        return lambda: _as_mcp_connection(session_provider())

    if client is None:
        raise ValueError("Provide exactly one of 'client' or 'session_provider'.")

    fixed = _as_mcp_connection(client)
    return lambda: fixed


@experimental(feature_id=ExperimentalFeature.MCP_SKILLS)
class MCPSkillResource(SkillResource):
    """A :class:`SkillResource` backed by content fetched from an MCP server.

    The :class:`~mcp.types.ReadResourceResult` is fetched eagerly by
    :meth:`MCPSkill.get_resource` at construction time; :meth:`read`
    extracts text or binary content from the result.
    """

    def __init__(
        self,
        *,
        name: str,
        result: ReadResourceResult,
        _result_adapter_factory: _SkillResultAdapterFactory | None = None,
        _verified_content: str | bytes | None = None,
        _result_adapter: _SkillResultAdapter | None = None,
    ) -> None:
        """Initialize an MCPSkillResource.

        Args:
            name: The resource name (e.g. a relative path or identifier).
            result: The result returned by the MCP server's ``resources/read`` request.
            _result_adapter_factory: Private factory for adapting the built-in tool result.
            _verified_content: Private, already-verified content for a listed skill resource.
            _result_adapter: Private adapter already created for a verified resource.
        """
        super().__init__(name=name)
        self._result = result
        self._result_adapter = (
            _result_adapter_factory(result) if _result_adapter_factory is not None else _result_adapter
        )
        self._verified_content = _verified_content

    async def read(self, **kwargs: Any) -> Any:
        """Read the resource content.

        Returns:
            A ``bytes`` object when the resource contains binary content,
            a ``str`` when it contains text, or ``None`` when the server
            returned no content blocks.
        """
        if self._verified_content is not None:
            return self._verified_content

        from mcp.types import BlobResourceContents, TextResourceContents

        for content in self._result.contents:
            if isinstance(content, BlobResourceContents):
                blob = content.blob
                # Strip data-URI prefix if present (some MCP servers send
                # full data URIs instead of raw base64).
                if blob.startswith("data:"):
                    blob = blob.split(",", 1)[-1]
                return base64.b64decode(blob)

        text = "\n".join(c.text for c in self._result.contents if isinstance(c, TextResourceContents))
        return text if text else None


_RESOURCE_CONTROL_CHARS: Final = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_MAX_RESOURCE_NAME_DECODING_DEPTH: Final[int] = 32


@lru_cache(maxsize=128)
def _fully_unquote(value: str, *, remaining_depth: int = _MAX_RESOURCE_NAME_DECODING_DEPTH) -> str | None:
    """Percent-decode *value* until stable, normalizing backslashes to forward slashes.

    Decoding never removes a literal ``.``, ``/``, ``:``, or control character, so
    checking the final form also covers every nested encoding layer (e.g. ``%252e``).
    Each layer is cached, keyed by the remaining depth so reuse cannot bypass the limit.

    Args:
        value: The value to decode.

    Keyword Args:
        remaining_depth: The number of further decoding layers allowed.

    Returns:
        The decoded value, or ``None`` if the decoding depth exceeds the limit.
    """
    decoded = unquote(value).replace("\\", "/")
    if decoded == value:
        return value
    return _fully_unquote(decoded, remaining_depth=remaining_depth - 1) if remaining_depth > 0 else None


@experimental(feature_id=ExperimentalFeature.MCP_SKILLS)
class MCPSkill(Skill):
    """A :class:`Skill` whose ``SKILL.md`` and supporting files are MCP resources.

    :class:`MCPSkillsSource` creates these from Skills-extension ``skills/list``
    results or, for servers without the extension, from ``skill://index.json``
    discovery metadata. :meth:`get_content` fetches the full ``SKILL.md`` content
    from the MCP server on demand via ``resources/read``.

    Per SEP-2640, resources referenced inside SKILL.md are fetched on demand
     via the originating MCP server: :meth:`get_resource` resolves a relative
    resource name against the skill's root URI, issues a ``resources/read``
     request, and returns an :class:`MCPSkillResource` with pre-fetched content.
    """

    _SKILL_MD_SUFFIX: Final[str] = "SKILL.md"

    def __init__(
        self,
        frontmatter: SkillFrontmatter,
        skill_md_uri: str,
        client: Client | ClientSession | None = None,
        *,
        session_provider: Callable[[], Client | ClientSession] | None = None,
        _result_adapter_factory: _SkillResultAdapterFactory | None = None,
    ) -> None:
        """Initialize an MCPSkill.

        Provide **exactly one** of *client* or *session_provider*.

        Args:
            frontmatter: The parsed frontmatter metadata for this skill.
            skill_md_uri: The full MCP resource URI of the ``SKILL.md`` resource
                (e.g. ``skill://unit-converter/SKILL.md``). The skill's root URI
                is derived by stripping the trailing ``SKILL.md`` segment.
            client: A fixed, already-entered high-level MCP Client or a deprecated
                caller-owned ClientSession used to fetch resources on demand.
                MCPSkill borrows the connection and never enters or closes it.

        Keyword Args:
            session_provider: Compatibility-named callable returning the current
                high-level Client or low-level ClientSession, resolved on every
                fetch. Use it when the owner may replace the underlying connection;
                MCPSkill borrows each returned connection and never enters or closes it.
            _result_adapter_factory: Private factory for adapting each successful
                MCP resource read at the built-in skill tool boundary.

        Raises:
            ValueError: If both or neither of *client* and *session_provider* are
                provided.
        """
        self._frontmatter = frontmatter
        self._skill_md_uri = skill_md_uri
        self._skill_root_uri = self._compute_skill_root_uri(skill_md_uri)
        self._connection_provider = _resolve_mcp_connection_provider(client, session_provider)
        self._result_adapter_factory = _result_adapter_factory
        self._content: str | None = None
        self._result_adapter: _SkillResultAdapter | None = None

    @property
    def frontmatter(self) -> SkillFrontmatter:
        """The L1 discovery metadata for this skill."""
        return self._frontmatter

    async def get_content(self) -> str:
        """Get the full SKILL.md content from the MCP server.

        Fetches the content via ``resources/read`` on the first call and
        caches the result for subsequent calls.

        Returns:
            The SKILL.md content string.

        Raises:
            ValueError: If the MCP server returned no text content for the
                SKILL.md resource.
        """
        if self._content is not None:
            return self._content

        result = await self._connection_provider().read_resource(self._skill_md_uri)
        self._check_read_result(self._skill_md_uri, result)
        text = _mcp_join_text(result)
        if not text:
            raise ValueError(f"The MCP server returned no text content for SKILL.md resource '{self._skill_md_uri}'.")
        result_adapter = self._result_adapter_factory(result) if self._result_adapter_factory is not None else None
        self._content = text
        self._result_adapter = result_adapter
        return text

    async def get_resource(self, name: str) -> SkillResource | None:
        """Get a sibling resource by name from the MCP server.

        Resolves *name* as a relative path against the skill's root URI,
        issues a ``resources/read`` request to the MCP server, and returns
        an :class:`MCPSkillResource` with the pre-fetched content.

        Args:
            name: The resource name (e.g. ``references/checklist.md``).

        Returns:
            An :class:`MCPSkillResource`, or ``None`` when the name is empty
            or unsafe, or the resource does not exist on the server.
        """
        if not name or not name.strip():
            return None

        normalized = self._validate_resource_name(name)
        if normalized is None:
            return None

        uri = self._skill_root_uri + normalized
        return await self._read_resource(uri, name)

    async def _read_resource(self, uri: str, name: str) -> SkillResource | None:
        """Read a resource URI and wrap its result."""
        try:
            result = await self._connection_provider().read_resource(uri)
        except Exception as ex:
            if _is_mcp_resource_not_found(ex):
                _log_mcp_exception(
                    logging.DEBUG,
                    ex,
                    "MCP resource '%s' not available: %s",
                    uri,
                    ex,
                    redacted_message="MCP skill resource not available",
                )
                return None
            raise

        self._check_read_result(uri, result)
        return MCPSkillResource(
            name=name,
            result=result,
            _result_adapter_factory=self._result_adapter_factory,
        )

    def _check_read_result(self, uri: str, result: ReadResourceResult) -> None:
        """Validate a ``resources/read`` result before it is used; legacy skills accept any blocks."""

    @staticmethod
    def _validate_resource_name(name: str) -> str | None:
        """Validate a resource name and return the normalized form.

        Defense in depth: refuses names that could escape the skill root
        (absolute paths, embedded URI schemes, parent-traversal segments,
        or control characters), including percent-encoded forms.
        Names requiring more than 32 percent-decoding passes are also refused.
        The MCP server is the authority on URI resolution, but rejecting
        obviously unsafe shapes client-side avoids leaking escape attempts
        upstream.

        Args:
            name: The raw resource name to validate.

        Returns:
            The normalized name with backslashes replaced by forward slashes,
            or ``None`` if the name is unsafe.
        """
        # Treat backslashes as separators, e.g. "..\x" is checked as "../x".
        normalized = name.replace("\\", "/")
        # Split at the first literal "?"/"#" before decoding, so "a%3f/%2e%2e/x" stays one path while
        # "a/b.md?q=/../x" leaves "/../x" in the query; then decode each part once.
        raw_path, *raw_suffix = re.split(r"[?#]", normalized, maxsplit=1)
        path, suffix = _fully_unquote(raw_path), _fully_unquote("".join(raw_suffix))
        if (
            # Excessive encoding depth, e.g. a name requiring more than 32 decoding passes.
            path is None
            or suffix is None
            # Absolute path, e.g. "/etc/passwd" or "%2fetc/passwd".
            or path.startswith("/")
            # Embedded URI, e.g. "http://example.com/other" or "%68ttp%3a%2f%2fexample.com".
            or "://" in path
            # Parent traversal, e.g. "../x", "%2e%2e/x", "%252e%252e/x", "a%3f/../../x", or ".. "
            # (URI parsers can trim trailing spaces).
            or any(segment.rstrip(" ") == ".." for segment in re.split(r"[/?#]", path))
            # Control characters anywhere, e.g. "a/\0/b.md", ".\t./x", or ".%09./x".
            or _RESOURCE_CONTROL_CHARS.search(path + suffix)
        ):
            logger.debug("Rejecting resource name with unsafe path components.")
            return None
        return normalized

    @staticmethod
    def _compute_skill_root_uri(skill_md_uri: str) -> str:
        """Strip the trailing ``SKILL.md`` from the URI to produce the skill root.

        If the URI doesn't end with ``SKILL.md``, ensures it ends with a
        trailing slash.
        """
        if skill_md_uri.endswith(MCPSkill._SKILL_MD_SUFFIX):
            return skill_md_uri[: -len(MCPSkill._SKILL_MD_SUFFIX)]
        if skill_md_uri.endswith("/"):
            return skill_md_uri
        return skill_md_uri + "/"


def _skill_selection_name(skill: Skill) -> str:
    if isinstance(skill, _ListedMCPSkill) and skill.selection_alias is not None:
        return skill.selection_alias
    return skill.frontmatter.name


def _drop_current_directory_segments(normalized: str) -> str:
    """Remove literal ``.`` path segments from a validated relative name, leaving any query or fragment unchanged."""
    match = re.search(r"[?#]", normalized)
    split_at = match.start() if match is not None else len(normalized)
    path, suffix = normalized[:split_at], normalized[split_at:]
    return "/".join(segment for segment in path.split("/") if segment != ".") + suffix


_DEFAULT_MCP_SKILL_MAX_RESOURCES: Final[int] = 512
_DEFAULT_MCP_SKILL_MAX_TOTAL_BYTES: Final[int] = 16 * 1024 * 1024
_MAX_MCP_SKILL_FRONTMATTER_DEPTH: Final[int] = 64
_MCP_SKILL_DIGEST_RE: Final = re.compile(r"\Asha256:[0-9a-f]{64}\Z")
_MCP_JSON_NUMBER_RE: Final = re.compile(r"\A-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")
_MCP_LINE_BREAK_RE: Final = re.compile(r"\r\n|\r|\n")
_BASE64_WHITESPACE_TABLE: Final = str.maketrans("", "", " \t\r\n")
_BASE64_NORMALIZE_CHUNK_CHARS: Final[int] = 64 * 1024

_McpFrontmatterValue: TypeAlias = (
    str | bool | Decimal | list["_McpFrontmatterValue"] | dict[str, "_McpFrontmatterValue"] | None
)


@dataclass(frozen=True, slots=True)
class _ListedMCPResource:
    uri: str
    size: int | None
    digest: str | None = None


def _parse_mcp_frontmatter_scalar(event: ScalarEvent) -> str | bool | Decimal | None:
    if event.anchor is not None or event.tag is not None or _contains_surrogate_code_points(event.value):
        raise ValueError("Skill frontmatter contains an unsupported scalar.")
    if event.style is not None:
        return event.value
    if event.value in ("", "null"):
        return None
    if event.value == "true":
        return True
    if event.value == "false":
        return False
    if _MCP_JSON_NUMBER_RE.fullmatch(event.value):
        try:
            return Decimal(event.value)
        except InvalidOperation as exc:
            raise ValueError("Skill frontmatter contains an invalid JSON number.") from exc
    return event.value


def _parse_mcp_frontmatter_value(event: Event, events: Iterator[Event], depth: int) -> _McpFrontmatterValue:
    if isinstance(event, AliasEvent):
        raise ValueError("YAML aliases are not supported in skill frontmatter.")
    if isinstance(event, ScalarEvent):
        return _parse_mcp_frontmatter_scalar(event)
    if not isinstance(event, (MappingStartEvent, SequenceStartEvent)):
        raise ValueError("Skill frontmatter contains an unsupported YAML node.")
    if event.anchor is not None or event.tag is not None:
        raise ValueError("YAML anchors and tags are not supported in skill frontmatter.")
    if depth >= _MAX_MCP_SKILL_FRONTMATTER_DEPTH:
        raise ValueError("Skill frontmatter exceeds the maximum nesting depth.")

    if isinstance(event, SequenceStartEvent):
        sequence: list[_McpFrontmatterValue] = []
        while not isinstance(item := next(events), SequenceEndEvent):
            sequence.append(_parse_mcp_frontmatter_value(item, events, depth + 1))
        return sequence

    mapping: dict[str, _McpFrontmatterValue] = {}
    while not isinstance(key_event := next(events), MappingEndEvent):
        if not isinstance(key_event, ScalarEvent):
            raise ValueError("Skill frontmatter requires string mapping keys.")
        key = _parse_mcp_frontmatter_scalar(key_event)
        if not isinstance(key, str) or (key_event.style is None and key == "<<"):
            raise ValueError("Skill frontmatter requires string keys and does not support YAML merge keys.")
        if key in mapping:
            raise ValueError("Skill frontmatter contains a duplicate mapping key.")
        mapping[key] = _parse_mcp_frontmatter_value(next(events), events, depth + 1)
    return mapping


def _extract_mcp_skill_frontmatter(content: str, uri: str) -> str:
    # Like .NET's StringReader.ReadLine, accept CRLF, LF, or CR line breaks around the delimiters.
    # Scan line breaks lazily and stop at the closing delimiter so the body never drives allocation.
    line_breaks = _MCP_LINE_BREAK_RE.finditer(content)
    first_break = next(line_breaks, None)
    if first_break is None or content[: first_break.start()].removeprefix("\ufeff").rstrip(" \t") != "---":
        raise ValueError(f"SKILL.md resource '{uri}' has no valid frontmatter.")
    frontmatter_start = line_start = first_break.end()
    for line_break in line_breaks:
        if content[line_start : line_break.start()].rstrip(" \t") == "---":
            return _MCP_LINE_BREAK_RE.sub("\n", content[frontmatter_start:line_start])
        line_start = line_break.end()
    if content[line_start:].rstrip(" \t") == "---":
        return _MCP_LINE_BREAK_RE.sub("\n", content[frontmatter_start:line_start])
    raise ValueError(f"SKILL.md resource '{uri}' has no valid frontmatter.")


def _normalize_mcp_base64(blob: str, max_encoded_chars: int) -> str | None:
    """Strip Base64 whitespace in bounded chunks; return None once the encoded length exceeds the limit."""
    chunks: list[str] = []
    length = 0
    for start in range(0, len(blob), _BASE64_NORMALIZE_CHUNK_CHARS):
        chunk = blob[start : start + _BASE64_NORMALIZE_CHUNK_CHARS].translate(_BASE64_WHITESPACE_TABLE)
        length += len(chunk)
        if length > max_encoded_chars:
            return None
        chunks.append(chunk)
    return "".join(chunks)


def _parse_mcp_skill_frontmatter(content: str, uri: str) -> dict[str, _McpFrontmatterValue]:
    frontmatter = _extract_mcp_skill_frontmatter(content, uri)
    try:
        events = iter(yaml.parse(frontmatter, Loader=yaml.SafeLoader))
        if not isinstance(next(events), StreamStartEvent) or not isinstance(next(events), DocumentStartEvent):
            raise ValueError("Skill frontmatter must contain one YAML document.")
        root = _parse_mcp_frontmatter_value(next(events), events, 0)
        if not isinstance(root, dict):
            raise ValueError("Skill frontmatter must be a mapping.")
        if not isinstance(next(events), DocumentEndEvent) or not isinstance(next(events), StreamEndEvent):
            raise ValueError("Skill frontmatter must contain one YAML document.")
        return root
    except (yaml.YAMLError, ValueError, StopIteration, RecursionError, OverflowError) as exc:
        raise ValueError(f"SKILL.md resource '{uri}' contains invalid frontmatter.") from exc


def _mcp_frontmatter_equal(expected: object, actual: _McpFrontmatterValue) -> bool:
    if isinstance(actual, dict):
        if not isinstance(expected, dict):
            return False
        expected_mapping = cast(dict[str, object], expected)
        return expected_mapping.keys() == actual.keys() and all(
            _mcp_frontmatter_equal(expected_mapping[key], value) for key, value in actual.items()
        )
    if isinstance(actual, list):
        if not isinstance(expected, list):
            return False
        expected_sequence = cast(list[object], expected)
        return len(expected_sequence) == len(actual) and all(
            _mcp_frontmatter_equal(expected_item, actual_item)
            for expected_item, actual_item in zip(expected_sequence, actual, strict=True)
        )
    if isinstance(actual, Decimal):
        if isinstance(expected, bool):
            return False
        if isinstance(expected, int):
            return Decimal(expected) == actual
        # Compare as JSON doubles so values like 0.30000000000000004 match the parsed listing.
        return isinstance(expected, float) and math.isfinite(expected) and float(actual) == expected  # ruff: ignore[float-equality-comparison]
    return type(expected) is type(actual) and expected == actual


def _decode_listed_mcp_resource(result: ReadResourceResult, uri: str, max_bytes: int) -> tuple[str | bytes, bytes]:
    from mcp.types import BlobResourceContents, TextResourceContents

    if len(result.contents) != 1:
        raise ValueError(f"MCP resource '{uri}' must contain exactly one text or binary content block.")

    content = result.contents[0]
    if isinstance(content, TextResourceContents):
        if len(content.text) > max_bytes:
            raise ValueError(f"MCP resource '{uri}' exceeds the maximum resource size of {max_bytes} bytes.")
        try:
            data = content.text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"MCP resource '{uri}' contains invalid Unicode text.") from exc
        value: str | bytes = content.text
    elif isinstance(content, BlobResourceContents):
        blob = _normalize_mcp_base64(content.blob, 4 * ((max_bytes + 2) // 3))
        if blob is None:
            raise ValueError(f"MCP resource '{uri}' exceeds the maximum resource size of {max_bytes} bytes.")
        try:
            data = base64.b64decode(blob, validate=True)
        except ValueError as exc:
            raise ValueError(f"MCP resource '{uri}' contains invalid Base64 content.") from exc
        value = data
    else:
        raise ValueError(f"MCP resource '{uri}' contains an unsupported content block.")

    if len(data) > max_bytes:
        raise ValueError(f"MCP resource '{uri}' exceeds the maximum resource size of {max_bytes} bytes.")
    return value, data


class _MCPSkillVerificationError(ValueError):
    """Fetched content differs from the listed size, digest, or frontmatter; a skill refresh may resolve it."""


def _verify_listed_mcp_resource(resource: _ListedMCPResource | None, data: bytes) -> None:
    if resource is None:
        return
    if resource.size is not None and resource.size != len(data):
        raise _MCPSkillVerificationError(
            f"MCP resource '{resource.uri}' has a byte size that differs from its advertisement."
        )
    if resource.digest is not None and hashlib.sha256(data).hexdigest() != resource.digest.removeprefix("sha256:"):
        raise _MCPSkillVerificationError(
            f"MCP resource '{resource.uri}' has a SHA-256 digest that differs from its advertisement."
        )


class _ListedMCPSkill(MCPSkill):
    """Retain a Skills-extension descriptor and borrow its originating Client.

    Construction performs no I/O and does not discover or enable extensions.
    :class:`MCPSkillsSource` supplies a descriptor returned by ``skills/list`` and
    the already-entered high-level Client it was listed on. Unlike legacy MCPSkill instances, this object never follows
    a connection provider to a replacement connection. Its manifest belongs only to this descriptor on this
    connection. Every read is re-verified; response caching is left to the MCP SDK Client.

    A static manifest restricts supporting reads to its exact URIs. A ``dynamic``
    manifest has no list, so supporting files within the skill directory are read
    on demand. The root ``SKILL.md`` is only available through ``get_content``.

    Advertised fields other than name and description remain opaque, including
    allowed-tools: server metadata never grants tool permissions.
    """

    selection_alias: str | None = None
    _relist: Callable[[], Awaitable[Sequence[Skill]]] | None = None
    """Lists the source's skills again on the connection it uses now; set by :class:`MCPSkillsSource`."""

    def __init__(
        self,
        advertised_skill: MCPListedSkill,
        *,
        server_name: str | None,
        client: Client,
        max_skill_resources: int = _DEFAULT_MCP_SKILL_MAX_RESOURCES,
        max_skill_size_bytes: int = _DEFAULT_MCP_SKILL_MAX_TOTAL_BYTES,
        refresh_timeout: int | None = None,
        _result_adapter_factory: _SkillResultAdapterFactory | None = None,
        _current_client: Callable[[], Any] | None = None,
        _bypass_cache_uris: frozenset[str] = frozenset(),
    ) -> None:
        self._advertised_skill = advertised_skill.model_copy(deep=True)
        self._origin = _mcp_connection_token(client)
        # The connection a later operation would select; a fixed skill only ever has its listing Client.
        self._current_client: Callable[[], Any] = _current_client or (lambda: client)
        self._listing_client = client
        self._refresh_timeout = refresh_timeout
        resources = self._advertised_skill.resources
        self._dynamic_resources = resources == "dynamic"
        uri = self._advertised_skill.uri
        parts = urlsplit(uri)
        path_and_suffix = parts.path.lstrip("/") + (f"?{parts.query}" if parts.query else "")
        path_and_suffix += f"#{parts.fragment}" if parts.fragment else ""
        if _RESOURCE_CONTROL_CHARS.search(uri) or self._validate_resource_name(path_and_suffix) is None:
            raise ValueError("The advertised SKILL.md URI has unsafe path components.")

        self._max_skill_resources = max_skill_resources
        self._max_skill_size_bytes = max_skill_size_bytes
        self._resource_metadata: dict[str, _ListedMCPResource] = {}
        self._resource_sizes: dict[str, int] = {}
        self._accounted_uris: set[str] = {self._advertised_skill.uri}
        # Set when fetched content differs from this descriptor; MCPSkillsSource then refreshes it.
        self._stale = False
        # URIs whose content differed from the listing, carried into the replacement skill.
        self._mismatched_uris: set[str] = set()
        # URIs the previous skill object read with mismatched content. The SDK may still cache
        # those responses, so the first read of each bypasses the cached response once.
        self._bypass_cache_uris: set[str] = set(_bypass_cache_uris)
        self._resource_uris: frozenset[str] | None = None
        if resources != "dynamic":
            self._load_static_manifest(resources)

        self._server_name = server_name
        super().__init__(
            frontmatter=SkillFrontmatter(
                name=self._advertised_skill.frontmatter["name"],
                description=self._advertised_skill.frontmatter["description"],
            ),
            skill_md_uri=self._advertised_skill.uri,
            client=client,
            _result_adapter_factory=_result_adapter_factory,
        )

    @property
    def advertised_skill(self) -> MCPListedSkill:
        """Return a detached copy of the raw frontmatter, metadata, URI, and manifest."""
        return self._advertised_skill.model_copy(deep=True)

    @property
    def server_name(self) -> str | None:
        """Return the host-assigned server label, else the server's untrusted ``serverInfo.name``, or ``None``."""
        return self._server_name

    @property
    def skill_uri(self) -> str:
        """Return the advertised SKILL.md URI on the originating connection."""
        return self._skill_md_uri

    @property
    def requires_fresh_approval(self) -> bool:
        """Whether loading this skill needs a fresh, one-time approval because its content is dynamic."""
        return self._dynamic_resources

    @property
    def _approval_origin(self) -> str | None:
        """Return the opaque token of the MCP connection this skill was listed on, for approval bindings."""
        return self._origin

    async def _current_approval_origin(self) -> str | None:
        """Return the token of the connection an operation would use now, or ``None`` without one.

        It differs from :attr:`_approval_origin` once the source has moved to another connection.
        """
        return _mcp_connection_token(self._current_client())

    async def _on_current_connection(self) -> _ListedMCPSkill | None:
        """Return this skill as listed on the connection the source uses now, or ``None`` if not listed there.

        A listed skill never reads through another connection, so a skill held from a replaced
        connection is listed again rather than redirected.
        """
        current = await self._current_approval_origin()
        if current == self._origin:
            return self
        if current is None or self._relist is None:
            return None
        for skill in await self._relist():
            if (
                isinstance(skill, _ListedMCPSkill)
                and skill._origin == current
                and skill.skill_uri == self.skill_uri
                and skill.frontmatter.name == self.frontmatter.name
            ):
                # Keep the label the model selected, which the new listing may not have assigned.
                skill.selection_alias = self.selection_alias
                return skill
        return None

    async def get_content(self) -> str:
        """Fetch and verify SKILL.md on every call; response caching is left to the MCP SDK."""
        if not self._dynamic_resources and (
            self._resource_uris is None or self._skill_md_uri not in self._resource_uris
        ):
            raise ValueError(f"MCP skill URI '{self._skill_md_uri}' is not present in its static resource manifest.")
        _, content, result_adapter = await self._read_verified_resource(self._skill_md_uri)
        if not isinstance(content, str):
            raise ValueError(f"The MCP server returned no text content for SKILL.md resource '{self._skill_md_uri}'.")
        self._result_adapter = result_adapter
        return content

    async def get_resource(self, name: str) -> SkillResource | None:
        """Fetch and verify a safe relative resource, requiring exact manifest membership for static descriptors.

        Dynamic descriptors have no manifest, so supporting files are read on demand,
        with each path segment percent-encoded. The root SKILL.md and its aliases are
        not supporting resources.
        """
        if not name or not name.strip():
            return None

        normalized = self._validate_resource_name(name)
        if normalized is None:
            return None
        normalized = _drop_current_directory_segments(normalized)
        if self._is_instructions_resource(self._skill_root_uri + normalized):
            return None

        # Classify the decoded path without changing the URI sent to the server.
        path = _fully_unquote(re.split(r"[?#]", normalized, maxsplit=1)[0])
        if path is not None:
            segments = [segment for segment in path.split("/") if segment not in ("", ".")]
            if segments == [self._SKILL_MD_SUFFIX]:
                logger.debug("Rejecting a supporting read of MCP skill instructions; use load_skill instead.")
                return None

        if self._resource_uris is None:
            path = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", normalized)
            return await self._read_resource(self._skill_root_uri + quote(path, safe="/%"), name)

        escaped = self._skill_root_uri + "/".join(quote(segment, safe="") for segment in normalized.split("/"))
        raw = self._skill_root_uri + normalized
        if escaped in self._resource_uris:
            uri = escaped
        elif raw in self._resource_uris:
            uri = raw
        else:
            uri = None
        if uri is None:
            from .observability import OBSERVABILITY_SETTINGS

            if OBSERVABILITY_SETTINGS.SENSITIVE_DATA_ENABLED:
                logger.debug("Rejecting MCP skill resource absent from its static manifest: %r", name)
            else:
                logger.debug("Rejecting an MCP skill resource absent from its static manifest.")
            return None
        return await self._read_resource(uri, name)

    def _check_read_result(self, uri: str, result: ReadResourceResult) -> None:
        """Reject response blocks that belong to a URI other than the requested manifest entry."""
        for content in result.contents:
            if content.uri != uri:
                raise ValueError(f"MCP server returned content for a different URI than requested '{uri}'.")

    async def _read_resource(self, uri: str, name: str) -> SkillResource | None:
        try:
            result, content, result_adapter = await self._read_verified_resource(uri)
        except Exception as ex:
            if _is_mcp_resource_not_found(ex):
                _log_mcp_exception(
                    logging.DEBUG,
                    ex,
                    "MCP resource '%s' not available: %s",
                    uri,
                    ex,
                    redacted_message="MCP skill resource not available",
                )
                return None
            raise
        return MCPSkillResource(
            name=name,
            result=result,
            _verified_content=content,
            _result_adapter=result_adapter,
        )

    def _check_resource_budget(self, uris: set[str], sizes: Mapping[str, int]) -> None:
        if len(uris) > self._max_skill_resources:
            raise ValueError(f"MCP skill exceeds max_skill_resources={self._max_skill_resources}.")
        if sum(sizes.values()) > self._max_skill_size_bytes:
            raise ValueError(f"MCP skill exceeds max_skill_size_bytes={self._max_skill_size_bytes}.")

    def _is_instructions_resource(self, uri: str) -> bool:
        if uri == self._skill_md_uri:
            return True
        if not uri.startswith(self._skill_root_uri):
            return False
        path = re.split(r"[?#]", uri[len(self._skill_root_uri) :], maxsplit=1)[0]
        decoded = _fully_unquote(path)
        if decoded is None:
            return False
        return "/".join(segment for segment in decoded.split("/") if segment not in ("", ".")) == self._SKILL_MD_SUFFIX

    async def _read_verified_resource(
        self, uri: str
    ) -> tuple[ReadResourceResult, str | bytes, _SkillResultAdapter | None]:
        """Read and verify a resource against this skill's listed descriptor.

        Like .NET, a size, digest, or frontmatter mismatch never changes this skill object.
        The read fails and the skill is marked for refresh, so the next :meth:`MCPSkillsSource.get_skills`
        call fetches its current descriptor with ``skills/get`` and returns a new skill object.
        """
        try:
            return await self._read_and_verify(uri)
        except _MCPSkillVerificationError as mismatch:
            self._mismatched_uris.add(uri)
            self._stale = True
            _log_mcp_exception(
                logging.WARNING,
                mismatch,
                "MCP skill '%s' content differs from its listing; the skill needs to be refreshed: %s",
                self._frontmatter.name,
                mismatch,
                redacted_message="MCP skill content differs from its listing; the skill needs to be refreshed",
            )
            raise

    @property
    def needs_refresh(self) -> bool:
        """Whether fetched content differed from this descriptor, so the skill must be refreshed."""
        return self._stale

    async def fetch_replacement(self) -> _ListedMCPSkill | None:
        """Fetch this skill's current descriptor with ``skills/get`` and return a new skill object.

        This object is never changed. Returns ``None`` when the server no longer serves the skill
        (``INVALID_PARAMS`` or resource not found); other errors propagate. The replacement reads
        each mismatched URI once with ``cache_mode="refresh"``, so a stale SDK-cached response
        cannot fail it again before its TTL expires.
        """
        from mcp.client.extensions.skills import Skills
        from mcp.shared.exceptions import MCPError as _MCPError
        from mcp.types import INVALID_PARAMS as _INVALID_PARAMS

        uri = self._advertised_skill.uri
        try:
            async with asyncio.timeout(self._refresh_timeout):
                descriptor = await self._listing_client.extension(Skills).get_skill(uri)
        except _MCPError as ex:
            if ex.error.code in {_INVALID_PARAMS, -32002}:
                logger.info("MCP skill '%s' is no longer served; removing it.", self._frontmatter.name)
                return None
            raise
        return _ListedMCPSkill(
            descriptor,
            server_name=self._server_name,
            client=self._listing_client,
            max_skill_resources=self._max_skill_resources,
            max_skill_size_bytes=self._max_skill_size_bytes,
            refresh_timeout=self._refresh_timeout,
            _result_adapter_factory=self._result_adapter_factory,
            _bypass_cache_uris=frozenset(self._mismatched_uris),
        )

    async def _read_and_verify(self, uri: str) -> tuple[ReadResourceResult, str | bytes, _SkillResultAdapter | None]:
        if uri in self._bypass_cache_uris:
            result = await self._listing_client.read_resource(uri, cache_mode="refresh")
            self._bypass_cache_uris.discard(uri)
        else:
            result = await self._connection_provider().read_resource(uri)
        content, data = _decode_listed_mcp_resource(result, uri, self._max_skill_size_bytes)
        _verify_listed_mcp_resource(self._resource_metadata.get(uri), data)
        if self._is_instructions_resource(uri):
            if not isinstance(content, str):
                raise ValueError(f"The MCP server returned no text content for SKILL.md resource '{uri}'.")
            frontmatter = _parse_mcp_skill_frontmatter(content, uri)
            if not _mcp_frontmatter_equal(self._advertised_skill.frontmatter, frontmatter):
                raise _MCPSkillVerificationError(
                    f"SKILL.md resource '{uri}' has frontmatter that differs from its advertisement."
                )

        sizes = self._resource_sizes.copy()
        sizes[uri] = max(sizes.get(uri, 0), len(data))
        uris = self._accounted_uris | {uri}
        self._check_resource_budget(uris, sizes)
        result_adapter = self._result_adapter_factory(result) if self._result_adapter_factory is not None else None
        self._resource_sizes = sizes
        self._accounted_uris = uris
        return result, content, result_adapter

    def _load_static_manifest(self, resources: Sequence[MCPListedSkillResource]) -> None:
        if len(resources) > self._max_skill_resources:
            raise ValueError(f"MCP skill exceeds max_skill_resources={self._max_skill_resources}.")
        metadata: dict[str, _ListedMCPResource] = {}
        for resource in resources:
            if resource.uri in metadata:
                raise ValueError(f"MCP skill manifest contains a duplicate URI: {resource.uri!r}.")
            if resource.size < 0 or not _MCP_SKILL_DIGEST_RE.fullmatch(resource.digest):
                raise ValueError(f"MCP skill resource '{resource.uri}' has invalid size or SHA-256 metadata.")
            metadata[resource.uri] = _ListedMCPResource(resource.uri, resource.size, resource.digest)
        sizes = {uri: resource.size for uri, resource in metadata.items() if resource.size is not None}
        accounted = {self._advertised_skill.uri, *metadata}
        self._check_resource_budget(accounted, sizes)
        self._resource_metadata = metadata
        self._resource_sizes = sizes
        self._accounted_uris = accounted
        self._resource_uris = frozenset(metadata)


_DEFAULT_ARCHIVE_MAX_FILE_COUNT: Final[int] = 20
"""Default maximum number of files that may be extracted from a single archive skill."""

_DEFAULT_ARCHIVE_MAX_SIZE_BYTES: Final[int] = 1 * 1024 * 1024
"""Default maximum size, in bytes, of a downloaded archive skill resource."""

_DEFAULT_ARCHIVE_MAX_UNCOMPRESSED_SIZE_BYTES: Final[int] = 1 * 1024 * 1024
"""Default maximum total uncompressed size, in bytes, of all files extracted from an archive skill."""

_DEFAULT_MCP_SKILL_DISCOVERY_TIMEOUT_SECONDS: Final[int] = 10
"""Default total time allowed for retrieving the MCP skills catalog."""

_ARCHIVE_READ_BUFFER_SIZE: Final[int] = 81920


class _ArchiveFormat(Enum):
    """The archive container formats supported during archive skill discovery."""

    UNKNOWN = "unknown"
    ZIP = "zip"


def _detect_archive_format(data: bytes, media_type: str | None, url: str | None) -> _ArchiveFormat:
    """Determine the archive format from magic bytes, media type, and URL suffix.

    Magic-number sniffing takes precedence as it is the most reliable signal; the
    advertised media type and finally the URL suffix are used as fallbacks.

    Args:
        data: The raw archive bytes.
        media_type: The advertised MIME type, if any.
        url: The resource URL the archive was read from, if any.

    Returns:
        The detected :class:`_ArchiveFormat`, or :attr:`_ArchiveFormat.UNKNOWN`.
    """
    # Reject gzip by signature before considering potentially incorrect MIME type or URL hints.
    if len(data) >= 2 and data[0] == 0x1F and data[1] == 0x8B:
        return _ArchiveFormat.UNKNOWN

    if len(data) >= 4 and data[0] == 0x50 and data[1] == 0x4B and data[2] in (0x03, 0x05, 0x07):
        return _ArchiveFormat.ZIP

    media = (media_type or "").strip().lower()
    if media in ("application/zip", "application/x-zip-compressed"):
        return _ArchiveFormat.ZIP

    lowered = (url or "").lower()
    if lowered.endswith(".zip"):
        return _ArchiveFormat.ZIP

    return _ArchiveFormat.UNKNOWN


def _normalize_archive_member_name(entry_path: str) -> str | None:
    """Normalize an archive member path to a safe relative POSIX path, or ``None``.

    A member whose path attempts to escape the skill namespace via a parent-traversal
    (``..``) segment is treated as a hostile archive and raises, aborting extraction of
    the whole skill (consistent with how the file-count and uncompressed-size limits
    reject a malformed archive). Absolute/rooted paths are neutralized to relative, and
    degenerate non-file entries that cannot escape (empty names, or paths that resolve to
    nothing such as ``.`` or ``/``) return ``None`` so the caller skips just that member.
    No filesystem is touched; the returned name is used only as an in-memory resource key.

    Args:
        entry_path: The archive-relative path of the member.

    Returns:
        A cleaned forward-slash-separated relative path, or ``None`` when the member is a
        degenerate non-file entry that should be skipped.

    Raises:
        ValueError: If the member path attempts a path-traversal ("zip-slip") escape via
            a ``..`` parent-traversal segment.
    """
    if not entry_path or not entry_path.strip():
        return None

    normalized = entry_path.replace("\\", "/").lstrip("/")
    if any(segment == ".." for segment in normalized.split("/")):
        raise ValueError(f"Skill archive member '{entry_path}' attempts to escape the skill namespace.")

    parts = [segment for segment in normalized.split("/") if segment not in ("", ".")]
    if not parts:
        return None

    return "/".join(parts)


def _read_member_with_limit(source: IO[bytes], remaining_bytes: int) -> tuple[bytes, int]:
    """Read one archive member fully into memory within a shared uncompressed-byte budget.

    Counts bytes actually produced by the decompressor rather than trusting archive
    metadata, the authoritative defense against decompression bombs. The member is read
    in chunks so the running budget is enforced before the whole member is materialized.

    Args:
        source: The (possibly decompressing) input stream for a single member.
        remaining_bytes: The remaining uncompressed-byte budget shared across the archive.

    Returns:
        A ``(data, remaining_bytes)`` tuple: the member's bytes and the budget left after
        reading it.

    Raises:
        ValueError: If the remaining budget is exhausted.
    """
    chunks: list[bytes] = []
    while True:
        chunk = source.read(_ARCHIVE_READ_BUFFER_SIZE)
        if not chunk:
            break
        remaining_bytes -= len(chunk)
        if remaining_bytes < 0:
            raise ValueError("Skill archive exceeds the maximum allowed uncompressed size.")
        chunks.append(chunk)
    return b"".join(chunks), remaining_bytes


def _extract_archive_to_memory(
    data: bytes,
    archive_format: _ArchiveFormat,
    max_file_count: int,
    max_uncompressed_size_bytes: int,
) -> dict[str, bytes]:
    """Extract an archive's regular files into an in-memory ``{relative-path: bytes}`` mapping.

    Supports ZIP payloads. A member that attempts to escape the skill namespace via a
    ``..`` parent-traversal ("zip-slip") aborts extraction of the whole archive by
    raising. Extraction is bounded by a maximum file count and total uncompressed size
    to mitigate decompression-bomb attacks. No filesystem is touched.
    Duplicate normalized member paths reject the archive.

    Args:
        data: The raw archive bytes.
        archive_format: The detected container format.
        max_file_count: The maximum number of files that may be extracted.
        max_uncompressed_size_bytes: The maximum total uncompressed size, in bytes.

    Returns:
        A mapping of forward-slash-separated relative paths to file bytes.

    Raises:
        ValueError: If the format is unknown, a limit is exceeded, or a member attempts
            a path-traversal ("zip-slip") escape, or two members normalize to the same path.
        OSError: If the payload cannot be read.
        zipfile.BadZipFile: If a ZIP payload is malformed.
    """
    if archive_format is _ArchiveFormat.ZIP:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return _extract_zip_to_memory(archive, max_file_count, max_uncompressed_size_bytes)
    raise ValueError(f"Unsupported skill archive format '{archive_format}'. Use ZIP instead.")


def _extract_zip_to_memory(
    archive: zipfile.ZipFile,
    max_file_count: int,
    max_uncompressed_size_bytes: int,
) -> dict[str, bytes]:
    """Read regular files from a ZIP archive into memory. See :func:`_extract_archive_to_memory`."""
    remaining_bytes = max_uncompressed_size_bytes
    files: dict[str, bytes] = {}
    file_count = 0

    for info in archive.infolist():
        if info.is_dir():
            continue

        file_count += 1
        if file_count > max_file_count:
            raise ValueError(f"Skill archive exceeds the maximum allowed file count ({max_file_count}).")

        name = _normalize_archive_member_name(info.filename)
        if name is None:
            continue
        if name in files:
            raise ValueError(f"Duplicate archive member {info.filename!r}: normalized path {name!r}.")

        with archive.open(info) as source:
            content, remaining_bytes = _read_member_with_limit(source, remaining_bytes)
        files[name] = content

    return files


class _ArchiveEntryLoader:
    """Loads ``archive``-type ``skill://index.json`` entries entirely in memory.

    Each entry's ``url`` points to a ZIP archive resource, which is unpacked **in memory** into a
    :class:`FileSkill` whose ``SKILL.md`` body drives the skill and whose sibling files
    (matching the configured resource extensions, within the configured depth) become
    in-memory :class:`InlineSkillResource` resources. Nothing is written to disk, so
    there are no temporary directories to create, own, or prune.

    Bundled scripts are never surfaced as runnable scripts: only files matching the
    resource extensions become readable resources; a script file is at most a readable
    resource, never a :class:`SkillScript`.

    Extraction is hardened against path-traversal ("zip-slip") member names,
    oversized downloads, excessive file counts, and decompression bombs.
    Duplicate normalized member paths reject the archive, and resource names that
    differ only by case reject the skill.
    Supplied SHA-256 digests are verified before extraction; archives without
    a digest remain supported.
    """

    def __init__(
        self,
        *,
        resource_extensions: tuple[str, ...] | None,
        resource_search_depth: int,
        max_file_count: int,
        max_size_bytes: int,
        max_uncompressed_size_bytes: int,
        result_adapter_factory: _SkillResultAdapterFactory | None,
    ) -> None:
        self._result_adapter_factory = result_adapter_factory
        self._resource_extensions: tuple[str, ...] = (
            resource_extensions if resource_extensions is not None else DEFAULT_RESOURCE_EXTENSIONS
        )
        self._resource_search_depth = resource_search_depth
        self._max_file_count = max_file_count
        self._max_size_bytes = max_size_bytes
        self._max_uncompressed_size_bytes = max_uncompressed_size_bytes

    async def load(
        self,
        entries: list[_McpSkillIndexEntry],
        context: SkillsSourceContext,
        *,
        connection: _MCPConnection,
    ) -> list[Skill]:
        """Download and unpack every valid archive entry into an in-memory skill.

        Args:
            entries: The ``archive`` index entries. May be empty.
            context: Accepted for symmetry with the skill-md path; unused, since archive
                discovery does not depend on the invoking agent or session.

        Keyword Args:
            connection: The connection selected for this discovery pass.

        Returns:
            A list of discovered :class:`FileSkill` instances (in-memory backed).
        """
        skills: list[Skill] = []
        seen_names: set[str] = set()

        for entry in entries:
            if not entry.name or not entry.name.strip():
                logger.debug("Skipping archive entry: missing required 'name' field")
                continue
            if not entry.url or not entry.url.strip():
                logger.debug("Skipping entry '%s': missing required 'url' field", entry.name)
                continue

            downloaded = await self._download(entry, connection)
            if downloaded is None:
                continue

            data, mime_type, result = downloaded
            skill = self._build_skill(entry, data, mime_type, result)
            if skill is None:
                continue

            if skill.frontmatter.name in seen_names:
                logger.warning(
                    "Duplicate archive skill name '%s': later entry skipped in favor of the first",
                    skill.frontmatter.name,
                )
                continue

            seen_names.add(skill.frontmatter.name)
            skills.append(skill)
            logger.info("Loaded archive skill: %s", skill.frontmatter.name)

        return skills

    async def _download(
        self, entry: _McpSkillIndexEntry, connection: _MCPConnection
    ) -> tuple[bytes, str | None, ReadResourceResult] | None:
        """Download and decode the binary content of a skill's archive resource.

        Only "resource not found" MCP errors are swallowed (the skill is skipped);
        every other exception (auth failure, ``INTERNAL_ERROR``, connection drop,
        timeout, etc.) propagates so a transient transport failure is not silently
        turned into a missing skill — which, under :class:`CachingSkillsSource`,
        would otherwise overwrite a previously cached list with a partial result.

        Returns:
            A ``(data, mime_type, result)`` tuple, or ``None`` when the
            resource is not found, contains no binary content, is empty, exceeds
            the configured size limit, or has an invalid or mismatched digest.

        Raises:
            Exception: Any error other than a "resource not found" MCP error raised
                while reading the archive resource is re-raised.
        """
        try:
            result = await connection.read_resource(cast(str, entry.url))
        except Exception as ex:
            if _is_mcp_resource_not_found(ex):
                logger.debug("Archive resource '%s' for skill '%s' not available: %s", entry.url, entry.name, ex)
                return None
            logger.warning("Failed to read archive resource for skill '%s'.", entry.name, exc_info=True)
            raise

        blob = _mcp_first_blob(result)
        if blob is None:
            logger.warning("Skipping skill '%s': archive resource returned no binary content", entry.name)
            return None

        data, mime_type = blob
        if not data:
            logger.warning("Skipping skill '%s': archive resource returned empty content", entry.name)
            return None

        if len(data) > self._max_size_bytes:
            logger.warning(
                "Skipping skill '%s': archive resource exceeds the maximum allowed size (%d bytes)",
                entry.name,
                self._max_size_bytes,
            )
            return None

        if entry.digest is not None and not self._verify_digest(entry, data):
            return None

        return data, mime_type, result

    @staticmethod
    def _verify_digest(entry: _McpSkillIndexEntry, data: bytes) -> bool:
        """Verify a supplied digest against decoded archive bytes, before extraction."""
        digest = entry.digest
        if not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
            logger.warning(
                "Skipping skill '%s': archive digest must be 'sha256:' followed by 64 lowercase hexadecimal characters",
                entry.name,
            )
            return False

        if hashlib.sha256(data).hexdigest() != digest[7:]:
            logger.warning("Skipping skill '%s': archive digest does not match downloaded content", entry.name)
            return False

        return True

    def _build_skill(
        self,
        entry: _McpSkillIndexEntry,
        data: bytes,
        mime_type: str | None,
        result: ReadResourceResult,
    ) -> FileSkill | None:
        """Detect the format of and unpack one archive entry into an in-memory :class:`FileSkill`.

        Returns:
            A :class:`FileSkill`, or ``None`` when the archive cannot be materialized
            (unsupported format, malformed archive, missing/invalid ``SKILL.md``, or a
            frontmatter name that does not match the advertised entry name).
        """
        archive_format = _detect_archive_format(data, mime_type, entry.url)
        if archive_format is _ArchiveFormat.UNKNOWN:
            logger.warning(
                "Skipping skill '%s': unsupported archive media type '%s'", entry.name, mime_type or "(none)"
            )
            return None

        try:
            files = _extract_archive_to_memory(
                data, archive_format, self._max_file_count, self._max_uncompressed_size_bytes
            )
        except (OSError, ValueError, EOFError, zipfile.BadZipFile):
            logger.warning("Failed to extract archive for skill '%s'.", entry.name, exc_info=True)
            return None

        return self._skill_from_files(entry, files, result)

    def _skill_from_files(
        self,
        entry: _McpSkillIndexEntry,
        files: dict[str, bytes],
        result: ReadResourceResult,
    ) -> FileSkill | None:
        """Assemble an in-memory :class:`FileSkill` from the archive's extracted files."""
        try:
            skill_md_key = self._find_skill_md(files)
        except ValueError as exc:
            logger.warning("Skipping skill '%s': %s", entry.name, exc)
            return None
        if skill_md_key is None:
            logger.warning("Skipping skill '%s': archive contains no SKILL.md", entry.name)
            return None

        try:
            content = files[skill_md_key].decode("utf-8")
        except UnicodeDecodeError:
            logger.warning("Skipping skill '%s': SKILL.md is not valid UTF-8", entry.name)
            return None

        frontmatter = FileSkillsSource._extract_frontmatter(  # pyright: ignore[reportPrivateUsage]
            content, f"{cast(str, entry.name)}/{SKILL_FILE_NAME}"
        )
        if frontmatter is None:
            return None

        if frontmatter.name != entry.name:
            logger.warning(
                "Skipping skill '%s': SKILL.md frontmatter name '%s' does not match the advertised entry name",
                entry.name,
                frontmatter.name,
            )
            return None

        # The SKILL.md's directory within the archive is the skill root; resources are
        # discovered relative to it, mirroring file-based skill discovery.
        root_prefix = skill_md_key[: skill_md_key.rfind("/") + 1] if "/" in skill_md_key else ""
        resources = self._build_resources(files, skill_md_key, root_prefix)

        # ``path`` records the archive's origin URL; it is informational only, as the
        # skill and its resources are served entirely from memory (no filesystem access).
        try:
            skill = FileSkill(
                frontmatter=frontmatter,
                content=content,
                path=cast(str, entry.url),
                resources=resources,
                scripts=[],
            )
        except ValueError as exc:
            logger.warning("Skipping skill '%s': %s", entry.name, exc)
            return None
        if self._result_adapter_factory is not None:
            setattr(skill, "_result_adapter", self._result_adapter_factory(result))  # ruff: ignore[set-attr-with-constant]
        return skill

    @staticmethod
    def _find_skill_md(files: dict[str, bytes]) -> str | None:
        """Return the shallowest ``SKILL.md`` key, rejecting manifest paths that differ only by case."""
        candidates = [key for key in files if key.rsplit("/", 1)[-1].upper() == SKILL_FILE_NAME.upper()]
        if not candidates:
            return None
        if len({key.lower() for key in candidates}) != len(candidates):
            raise ValueError("Archive contains SKILL.md paths that differ only by case.")
        # Prefer the shallowest SKILL.md; break ties deterministically by name.
        return min(candidates, key=lambda key: (key.count("/"), key))

    def _build_resources(self, files: dict[str, bytes], skill_md_key: str, root_prefix: str) -> list[SkillResource]:
        """Build in-memory resources from archive files under the ``SKILL.md`` directory.

        A file is included when it sits under *root_prefix*, is not the ``SKILL.md``
        itself, matches an allowed resource extension, is within the configured search
        depth, and decodes as UTF-8 text. Scripts are never emitted, so bundled scripts
        can at most surface as readable resources, never as runnable scripts.
        """
        allowed = {ext.lower() for ext in self._resource_extensions}
        resources: list[SkillResource] = []

        for key in sorted(files):
            if key == skill_md_key:
                continue
            if root_prefix and not key.startswith(root_prefix):
                continue

            rel = key[len(root_prefix) :]
            if not rel:
                continue

            # Depth: the skill root is depth 1, one nested directory is depth 2, and so on.
            if rel.count("/") + 1 > self._resource_search_depth:
                continue

            basename = rel.rsplit("/", 1)[-1]
            dot = basename.rfind(".")
            suffix = basename[dot:].lower() if dot > 0 else ""
            if suffix not in allowed:
                continue

            try:
                text = files[key].decode("utf-8")
            except UnicodeDecodeError:
                logger.debug("Skipping resource '%s': not valid UTF-8", rel)
                continue

            resources.append(InlineSkillResource(name=rel, content=text))

        return resources


async def _list_mcp_skills(
    client: Client, *, max_pages: int | None = None, max_items: int | None = None
) -> list[MCPListedSkill]:
    """Fetch ``skills/list`` pages through the SDK's single-page request.

    The SDK's ``SkillsClient.list_skills`` stops after 100 pages and leaves out entries that fail
    validation. Discovery instead rejects a repeated cursor, keeps the first copy of a URI listed
    on more than one page, and fails the whole listing on a non-conformant page.

    Like MCP tool and prompt discovery, *max_pages* is checked before requesting another page and
    *max_items* counts every received entry, including repeated URIs. Exceeding either raises, and
    nothing is returned until the whole catalog has been fetched. ``None`` disables a budget.
    """
    from mcp.extensions.skills.types import LIST_SKILLS, ListSkillsRequestParams

    cursor: str | None = None
    skills: list[MCPListedSkill] = []
    seen_cursors: set[str] = set()
    seen_uris: set[str] = set()
    pages_loaded = 0
    items_loaded = 0
    while True:
        if max_pages is not None and pages_loaded >= max_pages:
            raise ValueError(
                f"skills/list has more than {max_pages} pages; the server returned a continuation cursor "
                f"after page {pages_loaded}."
            )
        page = await client.request(LIST_SKILLS, ListSkillsRequestParams(cursor=cursor))
        pages_loaded += 1
        items_loaded += len(page.skills)
        if max_items is not None and items_loaded > max_items:
            raise ValueError(
                f"MCP skills discovery exceeded max_discovery_items={max_items}; the server returned "
                f"{items_loaded} skills. Increase max_discovery_items, or set it to None only for a trusted MCP server."
            )
        if page.next_cursor is not None and page.next_cursor in seen_cursors:
            raise ValueError(f"server repeated skills/list pagination cursor {page.next_cursor!r}")
        for skill in page.skills:
            if skill.uri not in seen_uris:
                seen_uris.add(skill.uri)
                skills.append(skill)
        if page.next_cursor is None:
            return skills
        seen_cursors.add(page.next_cursor)
        cursor = page.next_cursor


@experimental(feature_id=ExperimentalFeature.MCP_SKILLS)
class MCPSkillsSource(SkillsSource):
    """A :class:`SkillsSource` that discovers Agent Skills served over MCP.

    When the Client registered the SDK ``SkillsClientExtension()`` extension and the server
    advertises it, discovery uses ``skills/list``. Listed skills with a static
    manifest read only its exact URIs. Skills with a ``dynamic`` manifest read
    any safe relative path within their skill directory on demand, without
    listing files in advance. Extension errors propagate without falling back
    to the legacy index.

    Each extension-listed skill defaults to at most 512 resources and 16 MiB
    of combined resource content, including SKILL.md. Static manifest sizes and
    digests are validated, and each fetched resource is checked against any
    declared size and SHA-256 digest. The SKILL.md frontmatter must match the
    complete listed descriptor; server-provided ``allowed-tools`` never grants
    tool permissions. Limits are applied after the SDK receives each response.
    Legacy index and archive skills do not use these extension-specific checks.

    Skills catalog discovery publishes at most 1,000 entries per fetch by
    default; ``None`` disables the limit. The MCP SDK fetches every page before
    the limit applies, so it bounds what is published, not network traffic.

    Otherwise, the source falls back to the deprecated SEP-2640 ``skill://index.json``
    resource and constructs one :class:`Skill` per index entry. This fallback is a
    compatibility path for servers and SDKs without the Skills extension and will
    be removed in a future release.

    Index entries are dispatched by their ``type`` (matched case-insensitively):

    * ``skill-md`` — one :class:`MCPSkill` is created directly from the entry's
      ``name``, ``description``, and ``url`` fields. The referenced ``SKILL.md``
      resource is **not** read during discovery; the host fetches its body on
      demand via ``resources/read`` when the skill content is needed.
    * ``archive`` — the entry's ``url`` points to a ZIP archive resource
      whose content unpacks into the skill's
      namespace. The archive is downloaded and unpacked **in memory** into a
      skill whose ``SKILL.md`` body drives it and whose sibling files become
      in-memory resources; nothing is written to disk. Scripts bundled inside an
      archive are surfaced as read-only resources only; MCP-delivered scripts
      are never discovered as runnable.

    Archive resource names that differ only by case, or members that normalize
    to the same path, skip the whole archive skill with a warning.

    Entries whose type has no registered handler (e.g. ``mcp-resource-template``)
    are skipped.

    If ``skill://index.json`` is absent, unreadable, empty, or fails to
    parse, this source returns an empty list.

    Archive extraction behavior is configured via the ``archive_*`` constructor
    keyword arguments. Because Python's :class:`CachingSkillsSource` decorator
    already provides refresh/caching for any source, this source does not offer
    a separate refresh interval; wrap it in :class:`CachingSkillsSource` to cache.

    When backed by a high-level MCP ``Client``, individual resource reads honor
    modern server ``ttlMs`` / ``cacheScope`` hints through the SDK response cache.
    A caller-supplied ``ClientSession`` remains uncached. This wire-response cache
    is separate from :class:`CachingSkillsSource`, which caches the parsed skill list.
    Extension-listed resources are re-verified on every read, including reads served
    from this cache. When content differs from the listing, the read fails and the skill
    object stays unchanged. Like .NET, the skill is marked for refresh: the next
    :meth:`get_skills` call on the same Client fetches only that skill again with
    ``skills/get`` and returns a new list with a new skill object, or without the skill if
    the server no longer serves it. The new skill reads each mismatched resource once with
    ``cache_mode="refresh"``, bypassing the stale SDK response. If the fetch fails, the
    next call retries. A wrapping :class:`CachingSkillsSource` re-queries this source
    when a cached skill is marked, so decorators between them, such as filters, run again.
    This source otherwise lists the full catalog on every call; it remembers the last
    listed skills only to refresh marked ones.

    Connection ownership:
        Caller-created Clients must register ``mcp.extensions.skills.client.SkillsClientExtension()``
        at construction to opt into the Skills extension; this source never modifies
        their extension registration. MCP tools register it when created with
        ``extensions=["skills"]``.
        Caller-owned ``ClientSession`` connections remain legacy-only
        (``skill://index.json``). Listed skills stay bound to the Client they
        were listed on.

    Archive digests:
        An archive entry's non-null ``digest`` must be ``sha256:`` followed by
        64 lowercase hexadecimal characters. It is verified against the decoded
        archive bytes before extraction. Invalid, unsupported, or mismatched
        digests cause a warning and the archive is skipped; other entries remain
        available. A cache refresh therefore replaces its list without rejected
        archives. Omitted or null digests remain allowed. This verification
        applies only to ``archive`` entries, not lazily fetched ``skill-md``
        entries or their supporting resources.

    Security considerations:
        Supporting resource names are checked for absolute paths, parent
        traversal (including percent-encoded forms), and control characters
        before an MCP request is sent. Index URLs retain their MCP resource
        schemes: they are sent to the connected server, not opened locally.
        This client-side guard does not replace server-side authorization.

        Discovering skills over MCP means an *external* MCP server controls
        what skill content (including instructions and, for script-capable
        skills, the scripts the agent may run) reaches the agent. This source
        is never enabled by default; it is only used when the caller connects
        it to a server explicitly. A compromised, malicious, or simply
        untrustworthy server can return adversarial skill content designed to
        manipulate the agent through indirect prompt injection, or
        instructions/scripts designed to exfiltrate data once loaded and, for
        script-capable skills, executed. Only connect this source to MCP
        servers you have vetted and trust, and treat their responses as
        untrusted input. Archive extraction is hardened against path-traversal
        ("zip-slip") and decompression bombs, but the skill *content* is still
        untrusted. A matching digest proves consistency with the index, not
        trustworthiness: a server controlling both the index and archive can
        replace both, or omit the digest. Discovery stops after 100
        ``skills/list`` pages or ``max_discovery_items`` received entries, and a
        10-second total timeout bounds the default discovery time; none of these
        limit the size of one page. Disabling the timeout is appropriate only
        for trusted servers.

    Examples:
        .. code-block:: python

            from mcp import Client
            from mcp.extensions.skills.client import SkillsClientExtension

            async with Client("https://example.com/mcp", extensions=[SkillsClientExtension()]) as client:
                source = MCPSkillsSource(client=client)
                # `context` is normally supplied by SkillsProvider at runtime.
                context = SkillsSourceContext(agent=agent)
                skills = await source.get_skills(context)
    """

    _INDEX_URI: Final[str] = "skill://index.json"
    _SKILL_MD_TYPE: Final[str] = "skill-md"
    _ARCHIVE_TYPE: Final[str] = "archive"

    def __init__(
        self,
        client: Client | ClientSession | None = None,
        *,
        session_provider: Callable[[], Client | ClientSession] | None = None,
        server_label: str | None = None,
        _result_adapter_factory: _SkillResultAdapterFactory | None = None,
        max_discovery_items: int | None = _DEFAULT_MCP_DISCOVERY_MAX_ITEMS,
        mcp_skill_discovery_timeout: int | None = _DEFAULT_MCP_SKILL_DISCOVERY_TIMEOUT_SECONDS,
        max_skill_resources: int = _DEFAULT_MCP_SKILL_MAX_RESOURCES,
        max_skill_size_bytes: int = _DEFAULT_MCP_SKILL_MAX_TOTAL_BYTES,
        archive_resource_extensions: tuple[str, ...] | None = None,
        archive_resource_search_depth: int = DEFAULT_SEARCH_DEPTH,
        archive_max_file_count: int = _DEFAULT_ARCHIVE_MAX_FILE_COUNT,
        archive_max_size_bytes: int = _DEFAULT_ARCHIVE_MAX_SIZE_BYTES,
        archive_max_uncompressed_size_bytes: int = _DEFAULT_ARCHIVE_MAX_UNCOMPRESSED_SIZE_BYTES,
    ) -> None:
        """Initialize an MCPSkillsSource.

        Provide **exactly one** of *client* or *session_provider*.

        Args:
            client: A fixed, already-entered high-level MCP Client or a deprecated
                caller-owned ClientSession connected to a server that exposes
                Agent Skills resources. MCPSkillsSource borrows the connection;
                it never enters or closes it.

        Keyword Args:
            session_provider: Compatibility-named callable returning the current
                high-level Client or low-level ClientSession. It is resolved on
                every discovery and on-demand fetch, so cached skills can follow
                a replacement connection without reading ``MCPTool.session``.
                MCPSkillsSource borrows every returned connection and never enters
                or closes it.
            server_label: Host-assigned label recorded as each extension-listed
                skill's ``server_name``. When omitted, the server's self-reported
                ``serverInfo.name`` is used; treat that fallback as untrusted.
            _result_adapter_factory: Private factory for adapting successful
                MCP resource reads at the built-in skill tool boundary.
            max_discovery_items: Maximum entries received per skills catalog
                fetch, counted across pages as they arrive (repeated URIs
                included). Defaults to 1,000; ``None`` disables the limit. Like
                MCP tool discovery, the fetch also stops after 100 pages.
                Exceeding either limit fails discovery without publishing a
                partial catalog. Neither limits the size of one server response.
            mcp_skill_discovery_timeout: Maximum time in whole seconds for the SDK to fetch
                the complete ``skills/list`` catalog, including all pages. Defaults
                to 10 seconds; ``None`` disables the timeout and should be used only
                with trusted servers. This bounds elapsed time, not the size or
                number of entries fetched.
            max_skill_resources: Maximum number of resources per extension-listed skill,
                including SKILL.md. Defaults to 512 and must be positive.
            max_skill_size_bytes: Maximum combined declared or fetched resource size,
                in bytes, per extension-listed skill. Defaults to 16 MiB and must be
                positive. This does not limit the encoded response received by the SDK.
            archive_resource_extensions: Allowed file extensions for resources discovered
                in ``archive``-type skills. When ``None`` (the default), the file-source
                default set (``.md``, ``.json``, ``.yaml``, ``.yml``, ``.csv``, ``.xml``,
                ``.txt``) is used. Files that would otherwise be scripts are never exposed
                as runnable.
            archive_resource_search_depth: Maximum depth to search for resource files
                within each archive skill. ``1`` searches only the skill root; ``2`` (the
                default) searches the root plus one level of subdirectories. Must be >= 1.
            archive_max_file_count: Maximum number of files that may be extracted from a
                single archive skill (excessive-file-count DoS guard). Defaults to ``20``.
                An archive that exceeds the limit is skipped.
            archive_max_size_bytes: Maximum size, in bytes, of a downloaded archive skill
                resource. Defaults to ``1 MB``. An archive that exceeds the limit is skipped.
            archive_max_uncompressed_size_bytes: Maximum total uncompressed size, in bytes,
                of all files extracted from a single archive skill (decompression-bomb
                guard). Defaults to ``1 MB``. An archive that exceeds the limit is skipped.

        Raises:
            ValueError: If both or neither of *client* and *session_provider* are provided.
                Also raised if *max_discovery_items* is non-positive and not ``None``,
                if *mcp_skill_discovery_timeout* is not a positive integer or ``None``,
                or if an extension skill resource limit is non-positive.
        """
        if max_discovery_items is not None and max_discovery_items <= 0:
            raise ValueError("max_discovery_items must be positive or None.")
        if mcp_skill_discovery_timeout is not None and (
            isinstance(mcp_skill_discovery_timeout, bool)
            or not isinstance(mcp_skill_discovery_timeout, int)
            or mcp_skill_discovery_timeout <= 0
        ):
            raise ValueError("mcp_skill_discovery_timeout must be a positive integer or None.")
        if max_skill_resources <= 0:
            raise ValueError("max_skill_resources must be positive.")
        if max_skill_size_bytes <= 0:
            raise ValueError("max_skill_size_bytes must be positive.")

        self._connection_provider = _resolve_mcp_connection_provider(client, session_provider)
        self._server_label = server_label
        self._result_adapter_factory = _result_adapter_factory
        self._max_discovery_items = max_discovery_items
        self._mcp_skill_discovery_timeout = mcp_skill_discovery_timeout
        self._max_skill_resources = max_skill_resources
        self._max_skill_size_bytes = max_skill_size_bytes
        # Last listed skills and the Client they came from; reused only to refresh marked skills.
        self._listed: tuple[Client, list[Skill]] | None = None
        self._archive_loader = _ArchiveEntryLoader(
            resource_extensions=archive_resource_extensions,
            resource_search_depth=archive_resource_search_depth,
            max_file_count=archive_max_file_count,
            max_size_bytes=archive_max_size_bytes,
            max_uncompressed_size_bytes=archive_max_uncompressed_size_bytes,
            result_adapter_factory=_result_adapter_factory,
        )

    async def get_skills(self, context: SkillsSourceContext) -> list[Skill]:
        """Discover and return skills from the MCP server.

        Uses ``skills/list`` when the Skills extension is both registered on the
        Client and advertised by the server. Otherwise reads ``skill://index.json``,
        parses it, dispatches each entry to the handler for its ``type``
        (``skill-md`` or ``archive``), and returns the aggregated skill list.

        Args:
            context: Contextual information about the agent and session
                requesting skills. Accepted for the source contract; this
                source returns the same server-provided skills regardless of
                context.

        Returns:
            A list of discovered :class:`Skill` instances.

        Raises:
            TimeoutError: If fetching the complete ``skills/list`` catalog exceeds
                *mcp_skill_discovery_timeout*.
        """
        mark_feature_used(FeatureIndex.CORE_MCP_SKILLS_SOURCE)
        connection = self._connection_provider()
        skills_client = connection.skills_extension()
        if skills_client is not None and connection.client is not None:
            client = connection.client
            listed = self._listed
            if (
                listed is not None
                and listed[0] is client
                and any(isinstance(skill, _ListedMCPSkill) and skill.needs_refresh for skill in listed[1])
            ):
                listed_skills = await self._refresh_marked_skills(listed[1])
            else:
                listed_skills = await self._get_listed_skills(client)
            self._listed = (client, listed_skills)
            return list(listed_skills)

        # Deprecated compatibility fallback; remove with ClientSession support in vNext.
        self._listed = None
        # Reuse the connection that was checked for Skills so discovery stays on one server.
        index = await self._try_read_index(connection)

        skill_md_entries: list[_McpSkillIndexEntry] = []
        archive_entries: list[_McpSkillIndexEntry] = []
        if index is not None:
            for entry in index.skills:
                entry_type = (entry.type or "").strip().lower()
                if entry_type == self._SKILL_MD_TYPE:
                    skill_md_entries.append(entry)
                elif entry_type == self._ARCHIVE_TYPE:
                    archive_entries.append(entry)
                else:
                    logger.debug(
                        "Skipping entry '%s': unsupported type '%s'",
                        entry.name or "(unnamed)",
                        entry.type or "(none)",
                    )

        skills: list[Skill] = []
        for entry in skill_md_entries:
            result = self._try_create_skill(entry)
            if result is not None:
                skills.append(result)
                logger.info("Loaded MCP skill: %s", result.frontmatter.name)
            else:
                logger.debug(
                    "Skipping skill index entry '%s'",
                    entry.name or "(unnamed)",
                )

        # Always invoke the archive loader (even with no archive entries) so the
        # dispatch mirrors the skill-md path; it simply returns an empty list.
        skills.extend(await self._archive_loader.load(archive_entries, context, connection=connection))

        logger.info("Successfully loaded %d skills from MCP server", len(skills))
        return skills

    @staticmethod
    async def _refresh_marked_skills(listed: list[Skill]) -> list[Skill]:
        """Return a new list with each marked skill replaced by its ``skills/get`` descriptor.

        Like .NET, only marked skills are fetched, skills the server no longer serves are
        removed, and previously returned lists and skill objects stay unchanged. Any failure
        propagates before the remembered list changes, so the next call retries.
        """
        updated: list[Skill] = []
        for skill in listed:
            if isinstance(skill, _ListedMCPSkill) and skill.needs_refresh:
                replacement = await skill.fetch_replacement()
                if replacement is not None:
                    updated.append(replacement)
            else:
                updated.append(skill)
        return updated

    async def _get_listed_skills(self, client: Client) -> list[Skill]:
        """List skills through the negotiated extension without falling back to the legacy index."""
        try:
            advertised_skills = await self._list_skills_pages(client)
        except Exception as ex:
            _log_mcp_exception(
                logging.WARNING,
                ex,
                "skills/list failed on an MCP server that advertises the Skills extension: %s",
                ex,
                redacted_message="skills/list failed on an MCP server that advertises the Skills extension",
                sensitive_exc_info=True,
            )
            raise

        server_info = client.server_info
        server_name = self._server_label or (server_info.name if server_info is not None else None)

        skills: dict[tuple[str, str], _ListedMCPSkill] = {}
        for advertised_skill in advertised_skills:
            try:
                skill = _ListedMCPSkill(
                    advertised_skill,
                    server_name=server_name,
                    client=client,
                    max_skill_resources=self._max_skill_resources,
                    max_skill_size_bytes=self._max_skill_size_bytes,
                    refresh_timeout=self._mcp_skill_discovery_timeout,
                    _result_adapter_factory=self._result_adapter_factory,
                    _current_client=lambda: self._connection_provider().client,
                )
            except Exception as ex:
                _log_mcp_exception(
                    logging.WARNING,
                    ex,
                    "skills/list returned a non-conformant skill '%s': %s",
                    advertised_skill.uri,
                    ex,
                    redacted_message="skills/list returned a non-conformant skill",
                    sensitive_exc_info=True,
                )
                raise
            identity = (skill.frontmatter.name.lower(), skill.skill_uri)
            if identity in skills:
                continue
            skills[identity] = skill
            logger.info("Loaded MCP skill: %s", skill.frontmatter.name)

        self._assign_selection_aliases(skills.values())
        for skill in skills.values():
            skill._relist = self._relist_skills  # pyright: ignore[reportPrivateUsage]
        logger.info("Successfully listed %d skills from MCP server", len(skills))
        return list(skills.values())

    async def _relist_skills(self) -> list[Skill]:
        """List skills again on the connection this source uses now."""
        return await self.get_skills(SkillsSourceContext(agent=cast("SupportsAgentRun", None)))

    @staticmethod
    def _assign_selection_aliases(skills: Collection[_ListedMCPSkill]) -> None:
        name_counts = Counter(skill.frontmatter.name.lower() for skill in skills)
        candidates: list[tuple[_ListedMCPSkill, list[str], list[str]]] = []
        for skill in skills:
            if name_counts[skill.frontmatter.name.lower()] == 1:
                continue
            uri = urlsplit(skill.skill_uri)
            path = uri.path
            if uri.scheme == "skill":
                path = f"{uri.netloc}{path}"
            parts = path.removesuffix("/SKILL.md").strip("/").split("/")[::-1]
            candidates.append((skill, parts, [part.lower() for part in parts]))

        # With path segments ordered from right to left, the longest shared suffix is with a neighbor.
        candidates.sort(key=lambda candidate: candidate[2])
        for index, (skill, parts, keys) in enumerate(candidates):
            width = 2
            for neighbor in (index - 1, index + 1):
                if 0 <= neighbor < len(candidates):
                    pairs = zip(keys, candidates[neighbor][2], strict=False)
                    shared = sum(1 for _ in takewhile(lambda pair: pair[0] == pair[1], pairs))
                    width = max(width, shared + 1)
            skill.selection_alias = "/".join(reversed(parts[:width])) if width <= len(parts) else skill.skill_uri

    async def _list_skills_pages(self, client: Client) -> list[MCPListedSkill]:
        """Fetch the complete skills catalog within the discovery budgets.

        Like MCP tool and prompt discovery, the fetch stops and raises once the server needs more
        than 100 pages or returns more than ``max_discovery_items`` entries, without publishing a
        partial catalog. The overall timeout bounds the whole fetch; none of these limit the size
        of one server response.
        """
        timeout_scope = asyncio.timeout(self._mcp_skill_discovery_timeout)
        try:
            async with timeout_scope:
                return await _list_mcp_skills(
                    client, max_pages=_DEFAULT_MCP_DISCOVERY_MAX_PAGES, max_items=self._max_discovery_items
                )
        except TimeoutError as ex:
            if not timeout_scope.expired():
                raise
            timeout = self._mcp_skill_discovery_timeout
            raise TimeoutError(f"MCP skills discovery exceeded mcp_skill_discovery_timeout={timeout} seconds.") from ex

    async def _try_read_index(self, connection: _MCPConnection) -> _McpSkillIndex | None:
        """Attempt to read and parse the deprecated ``skill://index.json`` from the MCP server.

        Args:
            connection: The connection selected for this discovery pass.

        Returns:
            A parsed :class:`_McpSkillIndex`, or ``None`` if the index is
            absent, empty, or malformed.
        """
        try:
            result = await connection.read_resource(self._INDEX_URI)
        except Exception as ex:
            if _is_mcp_resource_not_found(ex):
                logger.debug("No skill://index.json resource available on MCP server: %s", ex)
                return None
            logger.warning("Failed to read skill://index.json from MCP server.", exc_info=True)
            raise

        index_text = _mcp_join_text(result)
        if not index_text:
            logger.debug("skill://index.json on MCP server returned empty/non-text contents")
            return None

        try:
            return _parse_mcp_skill_index(index_text)
        except (json.JSONDecodeError, ValueError):
            logger.warning("Failed to parse skill://index.json JSON document.", exc_info=True)
            return None

    def _current_connection_source(self) -> Client | ClientSession:
        connection = self._connection_provider()
        if connection.client is not None:
            return connection.client
        if connection.session is not None:
            return connection.session
        raise RuntimeError("MCP connection has neither a Client nor a ClientSession.")

    def _try_create_skill(self, entry: _McpSkillIndexEntry) -> MCPSkill | None:
        """Attempt to create an :class:`MCPSkill` from a ``skill-md`` index entry.

        The caller has already dispatched the entry to this handler by its
        ``type``; this method validates the remaining required fields.

        Args:
            entry: A single ``skill-md`` entry from the skill index.

        Returns:
            An :class:`MCPSkill` if the entry is valid, or ``None`` if the
            entry should be skipped.
        """
        if not entry.name or not entry.name.strip():
            logger.debug("Skipping entry: missing required 'name' field")
            return None

        if not entry.description or not entry.description.strip():
            logger.debug("Skipping entry '%s': missing required 'description' field", entry.name)
            return None

        if not entry.url or not entry.url.strip():
            logger.debug("Skipping entry '%s': missing required 'url' field", entry.name)
            return None

        try:
            fm = SkillFrontmatter(name=entry.name, description=entry.description)
        except ValueError as ex:
            logger.debug("Skipping entry '%s': invalid metadata: %s", entry.name, ex)
            return None

        return MCPSkill(
            frontmatter=fm,
            skill_md_uri=entry.url,
            session_provider=self._current_connection_source,
            _result_adapter_factory=self._result_adapter_factory,
        )


# endregion
