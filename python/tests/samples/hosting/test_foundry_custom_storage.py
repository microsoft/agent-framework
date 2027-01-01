# Copyright (c) Microsoft. All rights reserved.

"""Tests for fail-closed Cosmos policy validation in the custom storage sample."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import pytest

_SAMPLE_PATH = (
    Path(__file__).parents[3]
    / "samples"
    / "04-hosting"
    / "foundry-hosted-agents"
    / "responses"
    / "custom_storage"
    / "main.py"
)

cosmos_package = ModuleType("azure.cosmos")
cosmos_package.__path__ = []
cosmos_aio = ModuleType("azure.cosmos.aio")
cosmos_aio.ContainerProxy = type("ContainerProxy", (), {})
cosmos_aio.CosmosClient = type("CosmosClient", (), {})
cosmos_exceptions = ModuleType("azure.cosmos.exceptions")
cosmos_exceptions.CosmosHttpResponseError = type("CosmosHttpResponseError", (Exception,), {})
cosmos_exceptions.CosmosResourceNotFoundError = type("CosmosResourceNotFoundError", (Exception,), {})
cosmos_package.aio = cosmos_aio
cosmos_package.exceptions = cosmos_exceptions

spec = importlib.util.spec_from_file_location("foundry_custom_storage_main", _SAMPLE_PATH)
assert spec is not None
assert spec.loader is not None
sample_module = importlib.util.module_from_spec(spec)
with pytest.MonkeyPatch.context() as module_patch:
    module_patch.setitem(sys.modules, "azure.cosmos", cosmos_package)
    module_patch.setitem(sys.modules, "azure.cosmos.aio", cosmos_aio)
    module_patch.setitem(sys.modules, "azure.cosmos.exceptions", cosmos_exceptions)
    spec.loader.exec_module(sample_module)
    azure_namespace = sys.modules.get("azure")
    if azure_namespace and getattr(azure_namespace, "cosmos", None) is cosmos_package:
        del azure_namespace.cosmos


@pytest.mark.parametrize("operation", ["get", "set"])
async def test_invalid_container_policy_fails_before_session_io(operation: str) -> None:
    container = MagicMock()
    container.read_item = AsyncMock()
    container.create_item = AsyncMock()
    policy_check = AsyncMock(
        side_effect=lambda: sample_module._validate_container_properties({
            "partitionKey": {"paths": ["/scope_key"]},
            "defaultTtl": None,
        })
    )
    scope = MagicMock()
    scope.is_hosted = True
    scope.session_id = "sandbox"
    scope.user_id = "user"
    scope.call_id = "call"
    scope.storage_key = "user:sandbox"
    store = sample_module.CosmosSessionStore(
        container=container,
        scope=scope,
        ensure_container_policy=policy_check,
    )

    with pytest.raises(RuntimeError, match="positive default time to live"):
        if operation == "get":
            await store.get("response")
        else:
            await store.set("response", sample_module.AgentSession(session_id="session"))

    policy_check.assert_awaited_once()
    container.read_item.assert_not_awaited()
    container.create_item.assert_not_awaited()
