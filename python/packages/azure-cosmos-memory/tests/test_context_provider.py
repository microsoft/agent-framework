# Copyright (c) Microsoft. All rights reserved.
# pyright: reportPrivateUsage=false

"""Unit tests for CosmosMemoryContextProvider with mocked dependencies."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest
from agent_framework import AgentResponse, Message
from agent_framework._sessions import AgentSession, SessionContext
from agent_framework.exceptions import SettingNotFoundError
from azure.cosmos.agent_memory.aio import AsyncCosmosMemoryClient

from agent_framework_azure_cosmos_memory import __version__
from agent_framework_azure_cosmos_memory._context_provider import (
    DEFAULT_CONTEXT_PROMPT,
    CosmosMemoryContextProvider,
)
from agent_framework_azure_cosmos_memory._feature_usage import FeatureIndex

# The provider methods accept an ``agent`` implementing ``SupportsAgentRun`` but never
# use it in these tests, so a typed ``None`` stub keeps the call sites clean.
_STUB_AGENT: Any = None


class Toolkit03MemoryClient:
    """Signature-bearing test double for the Toolkit 0.3.0b2 retrieval contract."""

    async def search_cosmos(
        self,
        search_terms: str,
        *,
        user_id: str,
        top_k: int,
        memory_types: list[str],
        min_confidence: float,
        include_episodes: bool = False,
    ) -> list[dict[str, Any]]:
        return []

    async def build_procedural_context(self, user_id: str, task: str | None = None) -> str:
        return ""

    async def get_user_summary(self, user_id: str) -> dict[str, Any] | None:
        return None


async def test_before_run_marks_cosmos_memory_used_before_empty_return() -> None:
    provider = object.__new__(CosmosMemoryContextProvider)
    context = MagicMock(spec=SessionContext)
    context.input_messages = []

    with patch("agent_framework_azure_cosmos_memory._context_provider.mark_feature_used") as mark_feature_used:
        await provider.before_run(
            agent=_STUB_AGENT,
            session=MagicMock(spec=AgentSession),
            context=context,
            state={},
        )

    mark_feature_used.assert_called_once_with(FeatureIndex.AZURE_COSMOS_MEMORY)


@pytest.fixture
def mock_memory_client() -> AsyncMock:
    """Create a mock AsyncCosmosMemoryClient."""
    mock_client = AsyncMock()
    mock_client.search_cosmos = AsyncMock(return_value=[])
    mock_client.get_user_summary = AsyncMock(return_value=None)
    mock_client.upsert_memory = AsyncMock()
    mock_client.create_memory_store = AsyncMock()
    mock_client.validate_topology = AsyncMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock()
    return mock_client


@pytest.fixture
def toolkit_03_memory_client() -> Any:
    """Create a mock client that exposes the Toolkit 0.3.0b2 retrieval signatures."""
    mock_client = create_autospec(Toolkit03MemoryClient, instance=True)
    mock_client.search_cosmos.return_value = []
    mock_client.build_procedural_context.return_value = ""
    mock_client.get_user_summary.return_value = None
    return mock_client


# -- Initialization tests ------------------------------------------------------


class TestInit:
    """Test CosmosMemoryContextProvider initialization."""

    def test_init_with_all_params(self, mock_memory_client: AsyncMock) -> None:
        """Initialize with all parameters provided."""
        with patch("agent_framework_azure_cosmos_memory._context_provider.get_user_agent") as mock_get_user_agent:
            provider = CosmosMemoryContextProvider(
                source_id="test_memory",
                memory_client=mock_memory_client,
                top_k=10,
                min_confidence=0.8,
                memory_types=["fact", "episodic"],
                context_prompt="Custom prompt:",
                auto_extract=True,
            )

        assert provider.source_id == "test_memory"
        assert provider.top_k == 10
        assert provider.min_confidence == 0.8
        assert provider.memory_types == ["fact", "episodic"]
        assert provider.context_prompt == "Custom prompt:"
        assert provider.auto_extract is True
        assert provider.memory_client is mock_memory_client
        assert provider._should_close_client is False
        mock_get_user_agent.assert_not_called()

    def test_init_default_values(self, mock_memory_client: AsyncMock) -> None:
        """Initialize with default values."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)

        assert provider.source_id == "cosmos_memory"
        assert provider.top_k == 5
        assert provider.min_confidence == 0.7
        assert provider.memory_types == ["fact", "procedural"]
        assert provider.context_prompt == DEFAULT_CONTEXT_PROMPT
        assert provider.auto_extract is True

    def test_init_rejects_non_positive_top_k(self, mock_memory_client: AsyncMock) -> None:
        """The toolkit rejects a non-positive top_k on every search, so fail at construction."""
        for top_k in (0, -1):
            with pytest.raises(ValueError, match="top_k must be greater than 0"):
                CosmosMemoryContextProvider(memory_client=mock_memory_client, top_k=top_k)

    def test_init_rejects_min_confidence_outside_documented_range(self, mock_memory_client: AsyncMock) -> None:
        """Scores above 1.0 match no memory and negative scores drop the filter; both are silent."""
        for min_confidence in (-0.1, 1.01, float("nan"), float("inf")):
            with pytest.raises(ValueError, match="min_confidence must be between 0.0 and 1.0"):
                CosmosMemoryContextProvider(memory_client=mock_memory_client, min_confidence=min_confidence)

    def test_init_accepts_boundary_search_params(self, mock_memory_client: AsyncMock) -> None:
        """The documented bounds are inclusive."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client, top_k=1, min_confidence=1.0)

        assert provider.top_k == 1
        assert provider.min_confidence == 1.0

    def test_init_creates_client_when_none(self) -> None:
        """When no client provided, creates AsyncCosmosMemoryClient with default credential."""
        with (
            patch("agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient") as mock_client_class,
            patch(
                "agent_framework_azure_cosmos_memory._context_provider.get_user_agent",
                return_value="agent-framework-python/test",
            ) as mock_get_user_agent,
        ):
            mock_client_class.return_value = AsyncMock()

            provider = CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                cosmos_database="test_db",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
            )

            mock_client_class.assert_called_once()
            # With no explicit credential, the toolkit builds its own DefaultAzureCredential.
            _, kwargs = mock_client_class.call_args
            assert kwargs["use_default_credential"] is True
            assert "cosmos_credential" not in kwargs
            assert kwargs["user_agent"] == (
                f"agent-framework-python/test agent-framework-azure-cosmos-memory/{__version__}"
            )
            mock_get_user_agent.assert_called_once_with()
            # The explicitly provided models are forwarded to the toolkit client.
            assert kwargs["embedding_deployment_name"] == "text-embedding-3-large"
            assert kwargs["chat_deployment_name"] == "gpt-4o-mini"
            assert provider._should_close_client is True

    def test_init_wires_explicit_credential(self) -> None:
        """An explicit credential is passed to both Cosmos and AI Foundry, disabling default."""
        with (
            patch("agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient") as mock_client_class,
            patch(
                "agent_framework_azure_cosmos_memory._context_provider.get_user_agent",
                return_value="agent-framework-python/test",
            ) as mock_get_user_agent,
        ):
            mock_client_class.return_value = AsyncMock()
            sentinel = MagicMock()

            CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
                credential=sentinel,
            )

            _, kwargs = mock_client_class.call_args
            assert kwargs["cosmos_credential"] is sentinel
            assert kwargs["ai_foundry_credential"] is sentinel
            assert kwargs["use_default_credential"] is False
            assert kwargs["user_agent"] == (
                f"agent-framework-python/test agent-framework-azure-cosmos-memory/{__version__}"
            )
            mock_get_user_agent.assert_called_once_with()

    def test_init_raises_without_endpoints(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Raises SettingNotFoundError when the Cosmos endpoint is not provided."""
        for var in (
            "COSMOS_ENDPOINT",
            "COSMOS_DATABASE",
            "FOUNDRY_PROJECT_ENDPOINT",
            "FOUNDRY_ENDPOINT",
            "EMBEDDING_MODEL",
            "CHAT_MODEL",
        ):
            monkeypatch.delenv(var, raising=False)
        with pytest.raises(SettingNotFoundError, match="cosmos_endpoint"):
            CosmosMemoryContextProvider()

    def test_init_raises_without_foundry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Raises SettingNotFoundError when the Foundry endpoint is not provided."""
        for var in (
            "COSMOS_ENDPOINT",
            "COSMOS_DATABASE",
            "FOUNDRY_PROJECT_ENDPOINT",
            "FOUNDRY_ENDPOINT",
            "EMBEDDING_MODEL",
            "CHAT_MODEL",
        ):
            monkeypatch.delenv(var, raising=False)
        with pytest.raises(SettingNotFoundError, match="foundry_endpoint"):
            CosmosMemoryContextProvider(cosmos_endpoint="https://test.documents.azure.com:443/")

    def test_init_raises_without_models(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Raises when the chat/embedding models are not provided (no silent default)."""
        for var in (
            "COSMOS_ENDPOINT",
            "COSMOS_DATABASE",
            "FOUNDRY_PROJECT_ENDPOINT",
            "FOUNDRY_ENDPOINT",
            "EMBEDDING_MODEL",
            "CHAT_MODEL",
        ):
            monkeypatch.delenv(var, raising=False)
        # Endpoints resolve, but the models do not: rather than defaulting to a model that may not
        # be deployed, construction must raise so the caller knows to set one.
        with pytest.raises(SettingNotFoundError, match="embedding_model|chat_model"):
            CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
            )

    def test_init_prefers_foundry_project_endpoint_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FOUNDRY_PROJECT_ENDPOINT takes precedence over the legacy environment variable."""
        monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", "https://preferred.ai.azure.com/api/projects/test")
        monkeypatch.setenv("FOUNDRY_ENDPOINT", "https://legacy.ai.azure.com/api/projects/test")

        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient"
        ) as mock_client_class:
            mock_client_class.return_value = AsyncMock()

            CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
            )

            _, kwargs = mock_client_class.call_args
            assert kwargs["ai_foundry_endpoint"] == "https://preferred.ai.azure.com/api/projects/test"

    def test_init_accepts_legacy_foundry_endpoint_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FOUNDRY_ENDPOINT remains supported for existing configurations."""
        monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
        monkeypatch.setenv("FOUNDRY_ENDPOINT", "https://legacy.ai.azure.com/api/projects/test")

        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient"
        ) as mock_client_class:
            mock_client_class.return_value = AsyncMock()

            CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
            )

            _, kwargs = mock_client_class.call_args
            assert kwargs["ai_foundry_endpoint"] == "https://legacy.ai.azure.com/api/projects/test"

    def test_init_processor_config_forwarded_to_built_client(self) -> None:
        """processor_config is forwarded to the built client via cadence_thresholds."""
        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient"
        ) as mock_client_class:
            mock_client_class.return_value = AsyncMock()

            CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
                processor_config={"FACT_EXTRACTION_EVERY_N": 10},
            )

            _, kwargs = mock_client_class.call_args
            assert kwargs["cadence_thresholds"] == {"FACT_EXTRACTION_EVERY_N": 10}

    def test_auto_extract_false_zeroes_extraction_cadence(self) -> None:
        """auto_extract=False forwards zeroed extraction/summary cadence to the built client."""
        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient"
        ) as mock_client_class:
            mock_client_class.return_value = AsyncMock()

            CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
                auto_extract=False,
            )

            _, kwargs = mock_client_class.call_args
            assert kwargs["cadence_thresholds"] == {
                "FACT_EXTRACTION_EVERY_N": 0,
                "THREAD_SUMMARY_EVERY_N": 0,
                "USER_SUMMARY_EVERY_N": 0,
            }

    def test_default_cadence_thresholds_is_none(self) -> None:
        """With no cadence config, the built client receives cadence_thresholds=None (env/defaults)."""
        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient"
        ) as mock_client_class:
            mock_client_class.return_value = AsyncMock()

            CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
            )

            _, kwargs = mock_client_class.call_args
            assert kwargs["cadence_thresholds"] is None

    @pytest.mark.parametrize("auto_extract", [True, False])
    def test_supplied_client_ignores_construction_options(
        self, mock_memory_client: AsyncMock, auto_extract: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Injected clients bypass connection resolution and cadence configuration."""
        for name in (
            "COSMOS_ENDPOINT",
            "FOUNDRY_PROJECT_ENDPOINT",
            "FOUNDRY_ENDPOINT",
            "EMBEDDING_MODEL",
            "CHAT_MODEL",
        ):
            monkeypatch.delenv(name, raising=False)
        with (
            patch("agent_framework_azure_cosmos_memory._context_provider.load_settings") as mock_load_settings,
            patch("agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient") as mock_client_class,
            pytest.warns(UserWarning, match="processor_config .*ignored when memory_client is supplied"),
        ):
            provider = CosmosMemoryContextProvider(
                memory_client=mock_memory_client,
                processor_config={"FACT_EXTRACTION_EVERY_N": 2},
                auto_extract=auto_extract,
                top_k=7,
                min_confidence=0.8,
                memory_types=["episodic"],
                context_prompt="Selected memories:",
            )

        assert provider.memory_client is mock_memory_client
        assert provider.top_k == 7
        assert provider.min_confidence == 0.8
        assert provider.memory_types == ["episodic"]
        assert provider.context_prompt == "Selected memories:"
        mock_load_settings.assert_not_called()
        mock_client_class.assert_not_called()

    def test_supplied_client_does_not_parse_cadence(self, mock_memory_client: AsyncMock) -> None:
        """Construction-only cadence values are not evaluated for injected clients."""
        with (
            patch("agent_framework_azure_cosmos_memory._context_provider.int", create=True) as convert_to_int,
            pytest.warns(UserWarning, match="auto_extract=False, processor_config are ignored"),
        ):
            provider = CosmosMemoryContextProvider(
                memory_client=mock_memory_client,
                auto_extract=False,
                processor_config={"FACT_EXTRACTION_EVERY_N": 2},
            )

        assert provider.memory_client is mock_memory_client
        convert_to_int.assert_not_called()


# -- before_run tests ----------------------------------------------------------


class TestBeforeRun:
    """Test before_run hook - memory retrieval and context injection."""

    async def test_retrieves_and_injects_memories(self, mock_memory_client: AsyncMock) -> None:
        """Searches for memories and injects them into context."""
        mock_memory_client.search_cosmos.return_value = [
            {"content": "User prefers Python", "memory_type": "fact", "confidence": 0.95},
            {"content": "User completed ML course", "memory_type": "episodic", "confidence": 0.85},
        ]

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(
            input_messages=[Message(role="user", contents=["What do you know about me?"])], session_id="s1"
        )

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        # Verify search was called
        mock_memory_client.search_cosmos.assert_awaited_once()
        call_kwargs = mock_memory_client.search_cosmos.call_args.kwargs
        assert call_kwargs["user_id"] == "test-session"
        assert call_kwargs["search_terms"] == "What do you know about me?"
        assert call_kwargs["top_k"] == 5
        assert call_kwargs["memory_types"] == ["fact", "procedural"]
        assert call_kwargs["min_confidence"] == 0.7
        assert "include_episodes" not in call_kwargs

        # Verify memories added to context
        assert "cosmos_memory" in ctx.context_messages
        added = ctx.context_messages["cosmos_memory"]
        assert len(added) == 1
        assert "User prefers Python" in added[0].text  # type: ignore
        assert "User completed ML course" in added[0].text  # type: ignore
        assert "0.95" in added[0].text  # type: ignore
        assert "0.85" in added[0].text  # type: ignore

    async def test_older_toolkit_preserves_generic_mixed_search(self, mock_memory_client: AsyncMock) -> None:
        """Older Toolkit clients receive all selected types through generic search."""
        provider = CosmosMemoryContextProvider(
            memory_client=mock_memory_client,
            memory_types=["fact", "episodic", "procedural"],
        )
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        call_kwargs = mock_memory_client.search_cosmos.call_args.kwargs
        assert call_kwargs["memory_types"] == ["fact", "episodic", "procedural"]
        assert "include_episodes" not in call_kwargs
        mock_memory_client.build_procedural_context.assert_not_awaited()

    async def test_toolkit_03_retrieves_mixed_memory_types(self, toolkit_03_memory_client: Any) -> None:
        """Toolkit 0.3 uses one fact/episode search plus task-aware procedural projection."""
        toolkit_03_memory_client.search_cosmos.return_value = [
            {"content": "User prefers Python", "memory_type": "fact", "confidence": 0.95},
            {"content": "User completed ML course", "memory_type": "episodic", "confidence": 0.85},
        ]
        toolkit_03_memory_client.build_procedural_context.return_value = "Always provide runnable examples."

        provider = CosmosMemoryContextProvider(
            memory_client=toolkit_03_memory_client,
            top_k=7,
            memory_types=["fact", "episodic", "procedural"],
        )
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(
            input_messages=[Message(role="user", contents=["Help me write Python"])],
            session_id="s1",
        )

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        toolkit_03_memory_client.search_cosmos.assert_awaited_once_with(
            search_terms="Help me write Python",
            user_id="test-session",
            top_k=7,
            memory_types=["fact", "episodic"],
            min_confidence=0.7,
            include_episodes=True,
        )
        toolkit_03_memory_client.build_procedural_context.assert_awaited_once_with(
            user_id="test-session",
            task="Help me write Python",
        )
        added = ctx.context_messages["cosmos_memory"]
        assert len(added) == 1
        assert "User prefers Python" in added[0].text  # type: ignore
        assert "User completed ML course" in added[0].text  # type: ignore
        assert "Always provide runnable examples." in added[0].text  # type: ignore

    async def test_toolkit_03_fact_only_disables_episodes(self, toolkit_03_memory_client: Any) -> None:
        """Fact-only retrieval explicitly disables episodes and skips procedures."""
        provider = CosmosMemoryContextProvider(memory_client=toolkit_03_memory_client, memory_types=["fact"])
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert toolkit_03_memory_client.search_cosmos.call_args.kwargs["memory_types"] == ["fact"]
        assert toolkit_03_memory_client.search_cosmos.call_args.kwargs["include_episodes"] is False
        toolkit_03_memory_client.build_procedural_context.assert_not_awaited()

    async def test_toolkit_03_procedural_only_skips_generic_search(self, toolkit_03_memory_client: Any) -> None:
        """Procedural-only retrieval compiles the task context without running generic search."""
        toolkit_03_memory_client.build_procedural_context.return_value = "Use the deployment runbook."
        provider = CosmosMemoryContextProvider(memory_client=toolkit_03_memory_client, memory_types=["procedural"])
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["Deploy the app"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        toolkit_03_memory_client.search_cosmos.assert_not_awaited()
        toolkit_03_memory_client.build_procedural_context.assert_awaited_once_with(
            user_id="test-session",
            task="Deploy the app",
        )
        assert "Use the deployment runbook." in ctx.context_messages["cosmos_memory"][0].text  # type: ignore

    async def test_toolkit_03_empty_procedural_context_is_not_injected(self, toolkit_03_memory_client: Any) -> None:
        """An empty compiled procedure does not add a context message."""
        provider = CosmosMemoryContextProvider(memory_client=toolkit_03_memory_client, memory_types=["procedural"])
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert "cosmos_memory" not in ctx.context_messages

    async def test_toolkit_03_search_failure_does_not_block_other_context(self, toolkit_03_memory_client: Any) -> None:
        """Generic search failure does not suppress procedures or the user summary."""
        toolkit_03_memory_client.search_cosmos.side_effect = Exception("search boom")
        toolkit_03_memory_client.build_procedural_context.return_value = "Use the recovery procedure."
        toolkit_03_memory_client.get_user_summary.return_value = {"content": "Prefers concise answers"}
        provider = CosmosMemoryContextProvider(
            memory_client=toolkit_03_memory_client,
            memory_types=["fact", "procedural"],
        )
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        added = ctx.context_messages["cosmos_memory"]
        assert any("Use the recovery procedure." in message.text for message in added)  # type: ignore
        assert any("Prefers concise answers" in message.text for message in added)  # type: ignore

    async def test_toolkit_03_procedural_failure_does_not_block_other_context(
        self, toolkit_03_memory_client: Any
    ) -> None:
        """Procedural projection failure does not suppress facts or the user summary."""
        toolkit_03_memory_client.search_cosmos.return_value = [
            {"content": "User likes hiking", "memory_type": "fact", "confidence": 0.9}
        ]
        toolkit_03_memory_client.build_procedural_context.side_effect = Exception("procedure boom")
        toolkit_03_memory_client.get_user_summary.return_value = {"content": "Prefers concise answers"}
        provider = CosmosMemoryContextProvider(
            memory_client=toolkit_03_memory_client,
            memory_types=["fact", "procedural"],
        )
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        added = ctx.context_messages["cosmos_memory"]
        assert any("User likes hiking" in message.text for message in added)  # type: ignore
        assert any("Prefers concise answers" in message.text for message in added)  # type: ignore

    async def test_user_summary_injected_as_untrusted_message(self, mock_memory_client: AsyncMock) -> None:
        """User summary is injected as an untrusted context message, not as agent instructions."""
        mock_memory_client.search_cosmos.return_value = []
        # get_user_summary returns the Cosmos summary document (a dict) whose roll-up text
        # lives in the "content" field.
        mock_memory_client.get_user_summary.return_value = {
            "content": "Tech enthusiast, prefers concise answers",
            "type": "user_summary",
        }

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["Hello"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        # The summary must NOT be promoted into agent instructions (stored prompt-injection guard).
        assert len(ctx.instructions) == 0
        added = ctx.context_messages["cosmos_memory"]
        assert len(added) == 1
        assert "Tech enthusiast" in added[0].text  # type: ignore
        assert "untrusted" in added[0].text.lower()  # type: ignore

    async def test_empty_user_summary_dict_not_injected(self, mock_memory_client: AsyncMock) -> None:
        """A user summary document with empty content is not injected."""
        mock_memory_client.search_cosmos.return_value = []
        mock_memory_client.get_user_summary.return_value = {"content": "   ", "type": "user_summary"}

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["Hello"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert len(ctx.instructions) == 0
        assert "cosmos_memory" not in ctx.context_messages

    async def test_no_user_summary_not_injected(self, mock_memory_client: AsyncMock) -> None:
        """No user summary (None) does not inject anything."""
        mock_memory_client.search_cosmos.return_value = []
        mock_memory_client.get_user_summary.return_value = None

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["Hello"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert len(ctx.instructions) == 0
        assert "cosmos_memory" not in ctx.context_messages

    async def test_empty_input_skips_search(self, mock_memory_client: AsyncMock) -> None:
        """Empty input messages skip memory search."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=[""])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        mock_memory_client.search_cosmos.assert_not_awaited()
        assert "cosmos_memory" not in ctx.context_messages

    async def test_empty_search_results_no_injection(self, mock_memory_client: AsyncMock) -> None:
        """Empty search results don't inject messages."""
        mock_memory_client.search_cosmos.return_value = []

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert "cosmos_memory" not in ctx.context_messages

    async def test_uses_user_id_from_state(self, mock_memory_client: AsyncMock) -> None:
        """Uses user_id from the provider-scoped state if available."""
        mock_memory_client.search_cosmos.return_value = []

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        session.state.setdefault(provider.source_id, {})["user_id"] = "custom-user-123"
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        call_kwargs = mock_memory_client.search_cosmos.call_args.kwargs
        assert call_kwargs["user_id"] == "custom-user-123"

    async def test_search_failure_logs_warning(
        self, mock_memory_client: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Search failures are logged but don't raise."""
        mock_memory_client.search_cosmos.side_effect = Exception("Cosmos DB connection failed")

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        # Should not raise
        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert "Failed to retrieve memories" in caplog.text

    async def test_search_failure_does_not_block_user_summary(self, mock_memory_client: AsyncMock) -> None:
        """A search failure must not suppress user-summary injection (split error handling)."""
        mock_memory_client.search_cosmos.side_effect = Exception("search boom")
        mock_memory_client.get_user_summary.return_value = {"content": "Prefers concise answers"}

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        session.state.setdefault(provider.source_id, {})["user_id"] = "u1"
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        # Memories failed, but the user summary was still injected as an untrusted context message.
        added = ctx.context_messages["cosmos_memory"]
        assert any("Prefers concise answers" in m.text for m in added)  # type: ignore

    async def test_user_summary_failure_does_not_block_search(self, mock_memory_client: AsyncMock) -> None:
        """A user-summary failure must not suppress memory injection (split error handling)."""
        mock_memory_client.search_cosmos.return_value = [
            {"content": "User likes hiking", "memory_type": "fact", "confidence": 0.9}
        ]
        mock_memory_client.get_user_summary.side_effect = Exception("summary boom")

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        session.state.setdefault(provider.source_id, {})["user_id"] = "u1"
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        injected = ctx.context_messages[provider.source_id]
        assert any("User likes hiking" in m.text for m in injected)  # type: ignore[arg-type]

    async def test_falls_back_to_session_id_without_user_id(self, mock_memory_client: AsyncMock) -> None:
        """With no user_id in provider state, memory scopes to the session id."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="ephemeral-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        await provider.before_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        # Search used the session id as the fallback user id.
        assert mock_memory_client.search_cosmos.call_args.kwargs["user_id"] == "ephemeral-session"


# -- after_run tests -----------------------------------------------------------


class TestAfterRun:
    """Test after_run hook - conversation storage."""

    async def test_stores_input_and_response_messages(self, mock_memory_client: AsyncMock) -> None:
        """Stores both input and response messages."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(
            input_messages=[Message(role="user", contents=["Hello assistant"])],
            session_id="s1",
        )
        ctx._response = AgentResponse(messages=[Message(role="assistant", contents=["Hello! How can I help?"])])

        await provider.after_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert mock_memory_client.upsert_memory.await_count == 2
        calls = mock_memory_client.upsert_memory.await_args_list

        # Check input message stored
        assert calls[0].kwargs["role"] == "user"
        assert calls[0].kwargs["content"] == "Hello assistant"
        assert calls[0].kwargs["user_id"] == "test-session"
        assert calls[0].kwargs["thread_id"] == "test-session"

        # Check response message stored
        assert calls[1].kwargs["role"] == "agent"
        assert calls[1].kwargs["content"] == "Hello! How can I help?"

    async def test_assistant_role_mapped_to_agent(self, mock_memory_client: AsyncMock) -> None:
        """Agent Framework 'assistant' role is mapped to the toolkit's 'agent' role.

        The Agent Memory Toolkit's TurnRecord only accepts {user, agent, tool, system};
        storing 'assistant' raises a pydantic validation error.
        """
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(
            input_messages=[Message(role="user", contents=["Hi"])],
            session_id="s1",
        )
        ctx._response = AgentResponse(messages=[Message(role="assistant", contents=["Hello there"])])

        await provider.after_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        stored_roles = [c.kwargs["role"] for c in mock_memory_client.upsert_memory.await_args_list]
        assert stored_roles == ["user", "agent"]
        # No raw "assistant" role should ever be sent to the toolkit.
        assert "assistant" not in stored_roles

    async def test_uses_custom_user_and_thread_ids(self, mock_memory_client: AsyncMock) -> None:
        """Uses custom user_id and thread_id from state."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        scoped = session.state.setdefault(provider.source_id, {})
        scoped["user_id"] = "user-456"
        scoped["thread_id"] = "thread-789"
        ctx = SessionContext(
            input_messages=[Message(role="user", contents=["test"])],
            session_id="s1",
        )

        await provider.after_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        call_kwargs = mock_memory_client.upsert_memory.await_args_list[0].kwargs
        assert call_kwargs["user_id"] == "user-456"
        assert call_kwargs["thread_id"] == "thread-789"

    async def test_skips_empty_messages(self, mock_memory_client: AsyncMock) -> None:
        """Skips messages with no text content."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(
            input_messages=[
                Message(role="user", contents=[""]),
                Message(role="user", contents=["Valid message"]),
            ],
            session_id="s1",
        )

        await provider.after_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        # Only one message should be stored
        assert mock_memory_client.upsert_memory.await_count == 1
        call_kwargs = mock_memory_client.upsert_memory.await_args_list[0].kwargs
        assert call_kwargs["content"] == "Valid message"

    async def test_skips_whitespace_only_messages(self, mock_memory_client: AsyncMock) -> None:
        """Whitespace-only turns are skipped and stored content is stripped."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(
            input_messages=[
                Message(role="user", contents=["   "]),
                Message(role="user", contents=["  Trimmed message  "]),
            ],
            session_id="s1",
        )
        ctx._response = AgentResponse(messages=[Message(role="assistant", contents=["\n\t "])])

        await provider.after_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        # Whitespace-only input and the whitespace-only response are both skipped.
        assert mock_memory_client.upsert_memory.await_count == 1
        call_kwargs = mock_memory_client.upsert_memory.await_args_list[0].kwargs
        assert call_kwargs["content"] == "Trimmed message"

    async def test_falls_back_to_add_cosmos_on_older_toolkit(self) -> None:
        """Toolkit versions predating the upsert_memory rename still receive turns.

        The declared azure-cosmos-agent-memory range spans both names, so a resolved
        install can expose either one; picking neither would silently drop every turn.
        """
        legacy_client = AsyncMock(spec=["add_cosmos", "search_cosmos", "get_user_summary"])
        legacy_client.add_cosmos = AsyncMock()

        provider = CosmosMemoryContextProvider(memory_client=legacy_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["Hello"])], session_id="s1")

        await provider.after_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert legacy_client.add_cosmos.await_count == 1
        assert legacy_client.add_cosmos.await_args_list[0].kwargs["content"] == "Hello"

    async def test_storage_failure_logs_warning(
        self, mock_memory_client: AsyncMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Storage failures are logged but don't raise."""
        mock_memory_client.upsert_memory.side_effect = Exception("Storage failed")

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        session = AgentSession(session_id="test-session")
        ctx = SessionContext(input_messages=[Message(role="user", contents=["test"])], session_id="s1")

        # Should not raise
        await provider.after_run(
            agent=_STUB_AGENT, session=session, context=ctx, state=session.state.setdefault(provider.source_id, {})
        )

        assert "Failed to store conversation turns" in caplog.text


# -- Helper method tests -------------------------------------------------------


class TestFormatMemories:
    """Test _format_memories helper method."""

    def test_formats_with_type_and_confidence(self, mock_memory_client: AsyncMock) -> None:
        """Formats memories with type and confidence."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        memories = [
            {"content": "User likes Python", "memory_type": "fact", "confidence": 0.95},
            {"content": "User prefers vim", "memory_type": "procedural", "confidence": 0.82},
        ]

        result = provider._format_memories(memories)

        assert "[fact] User likes Python (confidence: 0.95)" in result
        assert "[procedural] User prefers vim (confidence: 0.82)" in result

    def test_formats_without_metadata(self, mock_memory_client: AsyncMock) -> None:
        """Formats memories without type/confidence metadata."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        memories = [{"content": "Some memory"}]

        result = provider._format_memories(memories)

        assert result == "Some memory"

    def test_formats_with_zero_confidence(self, mock_memory_client: AsyncMock) -> None:
        """A confidence of 0.0 is still shown (not treated as missing metadata)."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        memories = [{"content": "Edge fact", "memory_type": "fact", "confidence": 0.0}]

        result = provider._format_memories(memories)

        assert result == "[fact] Edge fact (confidence: 0.00)"

    def test_formats_with_string_confidence(self, mock_memory_client: AsyncMock) -> None:
        """A string confidence is coerced to float rather than raising."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        memories = [{"content": "Str fact", "memory_type": "fact", "confidence": "0.5"}]

        result = provider._format_memories(memories)

        assert result == "[fact] Str fact (confidence: 0.50)"


# -- Context manager tests -----------------------------------------------------


class TestContextManager:
    """Test async context manager protocol."""

    async def test_enters_and_exits_client(self, mock_memory_client: AsyncMock) -> None:
        """Enters and exits the memory client when provider owns it."""
        # When provider creates the client, it should manage its lifecycle
        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient"
        ) as mock_client_class:
            mock_client = AsyncMock()
            mock_client_class.return_value = mock_client

            provider = CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
            )

            async with provider:
                pass

            mock_client.__aenter__.assert_awaited_once()
            mock_client.__aexit__.assert_awaited_once()

    async def test_provided_client_not_closed(self, mock_memory_client: AsyncMock) -> None:
        """When client is provided externally, provider should not close it."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)

        with patch.object(provider, "flush", new_callable=AsyncMock) as mock_flush:
            async with provider:
                pass

        mock_flush.assert_awaited_once()
        mock_memory_client.close.assert_not_awaited()
        # Should still enter the client
        mock_memory_client.__aenter__.assert_awaited_once()
        # But should NOT exit it (caller owns it)
        mock_memory_client.__aexit__.assert_not_awaited()

    async def test_aenter_creates_memory_store_for_owned_client(self, mock_memory_client: AsyncMock) -> None:
        """Entering the provider provisions and connects a client the provider created."""
        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient",
            return_value=mock_memory_client,
        ):
            provider = CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
            )

        async with provider:
            pass

        mock_memory_client.create_memory_store.assert_awaited_once()
        mock_memory_client.validate_topology.assert_not_awaited()

    async def test_aenter_validates_supplied_client_without_reinitializing(self, mock_memory_client: AsyncMock) -> None:
        """A caller-owned client is checked read-only and never re-created or reconnected."""
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)

        async with provider:
            pass

        mock_memory_client.validate_topology.assert_awaited_once()
        mock_memory_client.create_memory_store.assert_not_awaited()
        mock_memory_client.connect_cosmos.assert_not_awaited()

    async def test_aenter_rejects_unvalidated_supplied_client(self, mock_memory_client: AsyncMock) -> None:
        """A supplied client that fails validation raises with initialization guidance."""
        error = RuntimeError("validate_topology: container 'memories' does not exist")
        mock_memory_client.validate_topology.side_effect = error
        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)

        with pytest.raises(RuntimeError, match="create_memory_store") as exc_info:
            await provider.__aenter__()

        assert exc_info.value.__cause__ is error
        assert "container 'memories' does not exist" in str(exc_info.value)
        mock_memory_client.create_memory_store.assert_not_awaited()

    async def test_aenter_keeps_connected_toolkit_client_connection(self) -> None:
        """A real, caller-connected toolkit client keeps its Cosmos connection across entry and exit."""
        from azure.cosmos.aio import ContainerProxy

        client = AsyncCosmosMemoryClient(
            cosmos_endpoint="https://test.documents.azure.com:443/",
            cosmos_key="dGVzdC1rZXk=",
            cosmos_database="ai_memory",
            embeddings_client=MagicMock(),
            chat_client=MagicMock(),
            use_default_credential=False,
        )
        try:
            await client.connect_cosmos()
            cosmos_client = client._cosmos_client
            with (
                patch.object(ContainerProxy, "read", new_callable=AsyncMock, return_value={}) as read_container,
                patch.object(cosmos_client, "close", new_callable=AsyncMock) as close_connection,
            ):
                async with CosmosMemoryContextProvider(memory_client=client):
                    pass

            assert read_container.await_count == 3
            close_connection.assert_not_awaited()
            assert client._cosmos_client is cosmos_client
        finally:
            await client.close()

    async def test_aenter_rejects_disconnected_toolkit_client(self) -> None:
        """A real, never-connected toolkit client fails fast instead of being initialized."""
        client = AsyncCosmosMemoryClient(
            cosmos_endpoint="https://test.documents.azure.com:443/",
            cosmos_key="test-key",
            cosmos_database="ai_memory",
            embeddings_client=MagicMock(),
            chat_client=MagicMock(),
            use_default_credential=False,
        )
        try:
            with patch.object(client, "create_memory_store", new_callable=AsyncMock) as create_store:
                provider = CosmosMemoryContextProvider(memory_client=client)
                with pytest.raises(RuntimeError, match="not connected to existing memory containers"):
                    await provider.__aenter__()
            create_store.assert_not_awaited()
        finally:
            await client.close()


class TestFlush:
    """Test flush() draining of pending background extraction tasks."""

    async def test_flush_waits_for_pending_tasks(self, mock_memory_client: AsyncMock) -> None:
        """flush() awaits in-flight background tasks so extraction can complete."""
        import asyncio

        completed = False

        async def _work() -> None:
            nonlocal completed
            await asyncio.sleep(0.01)
            completed = True

        task = asyncio.ensure_future(_work())
        mock_memory_client._background_tasks = {task}

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        await provider.flush()

        assert task.done()
        assert completed is True

    async def test_flush_no_tasks_is_noop(self, mock_memory_client: AsyncMock) -> None:
        """flush() returns cleanly when there are no background tasks."""
        mock_memory_client._background_tasks = set()

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        # Should not raise.
        await provider.flush()

    async def test_flush_handles_missing_attribute(self, mock_memory_client: AsyncMock) -> None:
        """flush() is a no-op if the client exposes no background-task registry."""
        # Simulate a client without a usable background-task registry.
        mock_memory_client._background_tasks = None

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        # Should not raise.
        await provider.flush()

    async def test_only_closes_owned_client(self) -> None:
        """Only closes client if provider created it."""
        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient"
        ) as mock_client_class:
            mock_client = AsyncMock()
            mock_client_class.return_value = mock_client

            provider = CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
            )

            assert provider._should_close_client is True

            async with provider:
                pass

            mock_client.__aenter__.assert_awaited_once()
            mock_client.__aexit__.assert_awaited_once()


class TestCustomPromptsDir:
    """The ``prompts_dir`` option redirects the toolkit pipeline's Prompty template loader."""

    async def test_prompts_dir_redirects_pipeline_loader(self, mock_memory_client: AsyncMock) -> None:
        """Entering the provider points the pipeline's Prompty loader at the custom directory."""
        mock_pipeline = MagicMock()
        # _get_pipeline is synchronous on the toolkit client; return our stand-in pipeline.
        mock_memory_client._get_pipeline = MagicMock(return_value=mock_pipeline)

        with patch(
            "agent_framework_azure_cosmos_memory._context_provider.AsyncCosmosMemoryClient",
            return_value=mock_memory_client,
        ):
            provider = CosmosMemoryContextProvider(
                cosmos_endpoint="https://test.documents.azure.com:443/",
                foundry_endpoint="https://test.ai.azure.com",
                embedding_model="text-embedding-3-large",
                chat_model="gpt-4o-mini",
                prompts_dir="/custom/prompts",
            )
            async with provider:
                pass

        from azure.cosmos.agent_memory.services._pipeline_helpers import PromptyLoader

        mock_memory_client._get_pipeline.assert_called_once()
        assert isinstance(mock_pipeline._prompty, PromptyLoader)
        assert mock_pipeline._prompty.prompts_dir == "/custom/prompts"

    async def test_no_prompts_dir_leaves_pipeline_untouched(self, mock_memory_client: AsyncMock) -> None:
        """Without ``prompts_dir`` the provider never builds or touches the pipeline loader."""
        mock_memory_client._get_pipeline = MagicMock()

        provider = CosmosMemoryContextProvider(memory_client=mock_memory_client)
        async with provider:
            pass

        mock_memory_client._get_pipeline.assert_not_called()

    async def test_supplied_client_ignores_prompts_dir(self, mock_memory_client: AsyncMock) -> None:
        """Custom templates must not replace the caller's existing pipeline loader."""
        mock_memory_client._get_pipeline = MagicMock()
        with pytest.warns(UserWarning, match="prompts_dir is ignored when memory_client is supplied"):
            provider = CosmosMemoryContextProvider(memory_client=mock_memory_client, prompts_dir="/custom/prompts")

        async with provider:
            pass

        mock_memory_client._get_pipeline.assert_not_called()
        mock_memory_client.__aexit__.assert_not_awaited()
        mock_memory_client.close.assert_not_awaited()
