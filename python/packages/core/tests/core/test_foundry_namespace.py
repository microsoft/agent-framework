# Copyright (c) Microsoft. All rights reserved.

import pytest

import agent_framework.azure as azure
import agent_framework.foundry as foundry

_foundry = pytest.importorskip("agent_framework_foundry")
_foundry_hosting = pytest.importorskip("agent_framework_foundry_hosting")
_foundry_hosting_responses = pytest.importorskip("agent_framework_foundry_hosting_responses")
_foundry_hosting_a2a = pytest.importorskip("agent_framework_foundry_hosting_a2a")
_foundry_local = pytest.importorskip("agent_framework_foundry_local")

FoundryChatClient = _foundry.FoundryChatClient
FoundryMemoryProvider = _foundry.FoundryMemoryProvider
FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY = _foundry.FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY
FoundryAgentSessionStore = _foundry_hosting.FoundryAgentSessionStore
FoundryRequestScope = _foundry_hosting.FoundryRequestScope
ResponsesHostServer = _foundry_hosting_responses.ResponsesHostServer
A2AHostServer = _foundry_hosting_a2a.A2AHostServer
FoundryToolbox = _foundry.FoundryToolbox
FoundryLocalClient = _foundry_local.FoundryLocalClient


def test_foundry_namespace_exposes_cloud_and_local_symbols() -> None:
    assert foundry.FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY is FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY
    assert foundry.FoundryChatClient is FoundryChatClient
    assert foundry.FoundryMemoryProvider is FoundryMemoryProvider
    assert foundry.FoundryAgentSessionStore is FoundryAgentSessionStore
    assert foundry.FoundryRequestScope is FoundryRequestScope
    assert foundry.ResponsesHostServer is ResponsesHostServer
    assert foundry.A2AHostServer is A2AHostServer
    assert foundry.FoundryToolbox is FoundryToolbox
    assert foundry.FoundryLocalClient is FoundryLocalClient
    assert "FoundryChatClient" in dir(foundry)
    assert "FOUNDRY_HOSTED_AGENT_SESSION_ID_KEY" in dir(foundry)
    assert "FoundryLocalClient" in dir(foundry)
    assert "FoundryAgentSessionStore" in dir(foundry)
    assert "FoundryRequestScope" in dir(foundry)
    assert "ResponsesHostServer" in dir(foundry)


def test_azure_namespace_no_longer_exposes_foundry_symbols() -> None:
    assert "FoundryChatClient" not in dir(azure)
    assert "FoundryLocalClient" not in dir(azure)

    with pytest.raises(AttributeError, match="Module `azure` has no attribute FoundryChatClient\\."):
        _ = azure.FoundryChatClient  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
