# Copyright (c) Microsoft. All rights reserved.

"""Foundry integration namespace for optional Agent Framework connectors.

This module lazily re-exports objects from:
- ``agent-framework-anthropic``
- ``agent-framework-azure-contentunderstanding``
- ``agent-framework-foundry``
- ``agent-framework-foundry-hosting``
- ``agent-framework-foundry-local``
"""

from __future__ import annotations

import importlib
from typing import Any

_IMPORTS: dict[str, tuple[str, str]] = {
    "AnalysisSection": ("agent_framework_azure_contentunderstanding", "agent-framework-azure-contentunderstanding"),
    "AnthropicFoundryClient": ("agent_framework_anthropic", "agent-framework-anthropic"),
    "ContentUnderstandingContextProvider": (
        "agent_framework_azure_contentunderstanding",
        "agent-framework-azure-contentunderstanding",
    ),
    "DocumentStatus": ("agent_framework_azure_contentunderstanding", "agent-framework-azure-contentunderstanding"),
    "FileSearchBackend": ("agent_framework_azure_contentunderstanding", "agent-framework-azure-contentunderstanding"),
    "FileSearchConfig": ("agent_framework_azure_contentunderstanding", "agent-framework-azure-contentunderstanding"),
    "FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryAgent": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryAgentOptions": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryChatClient": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryChatOptions": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryEmbeddingClient": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryEmbeddingOptions": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryEmbeddingSettings": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryEvals": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryMemoryProvider": ("agent_framework_foundry", "agent-framework-foundry"),
    "FoundryAgentSessionStore": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "StoreProvider": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "AgentSessionConflictError": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "AgentSessionStoreProvider": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "ParsedHostedAgentRequest": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "CheckpointStoreProvider": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "FoundryCheckpointStore": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "ContextScopedStoreProvider": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "FoundryRequestScope": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "FoundryToolbox": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "DEFAULT_OAUTH_CONSENT_ORIGINS": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "INVOCATIONS_ALLOWED_REQUEST_FIELDS": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "RESPONSES_ALLOWED_REQUEST_FIELDS": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "FoundryLocalChatOptions": ("agent_framework_foundry_local", "agent-framework-foundry-local"),
    "FoundryLocalClient": ("agent_framework_foundry_local", "agent-framework-foundry-local"),
    "FoundryLocalSettings": ("agent_framework_foundry_local", "agent-framework-foundry-local"),
    "GeneratedEvaluatorRef": ("agent_framework_foundry", "agent-framework-foundry"),
    "RawAnthropicFoundryClient": ("agent_framework_anthropic", "agent-framework-anthropic"),
    "RawFoundryAgent": ("agent_framework_foundry", "agent-framework-foundry"),
    "RawFoundryAgentChatClient": ("agent_framework_foundry", "agent-framework-foundry"),
    "RawFoundryChatClient": ("agent_framework_foundry", "agent-framework-foundry"),
    "RawFoundryEmbeddingClient": ("agent_framework_foundry", "agent-framework-foundry"),
    "InvocationsHostServer": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "InvocationsWorkflowHostServer": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "InvalidHostedRequest": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "ResponsesHostServer": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "ResponsesRequest": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "ResponsesWorkflowHostServer": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "WorkflowSource": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "WorkflowTurn": ("agent_framework_foundry_hosting", "agent-framework-foundry-hosting"),
    "evaluate_foundry_target": ("agent_framework_foundry", "agent-framework-foundry"),
    "evaluate_traces": ("agent_framework_foundry", "agent-framework-foundry"),
    "to_prompt_agent": ("agent_framework_foundry", "agent-framework-foundry"),
}


def __getattr__(name: str) -> Any:
    if name in _IMPORTS:
        import_path, package_name = _IMPORTS[name]
        try:
            return getattr(importlib.import_module(import_path), name)
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                f"The package {package_name} is required to use `{name}`. "
                f"Please use `pip install {package_name}`, or update your requirements.txt or pyproject.toml file."
            ) from exc
    raise AttributeError(f"Module `foundry` has no attribute {name}.")


def __dir__() -> list[str]:
    return list(_IMPORTS.keys())
