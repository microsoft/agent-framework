# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


def _run_without(blocked: tuple[str, ...], body: str) -> None:
    code = "import sys\n" + "".join(f"sys.modules[{name!r}] = None\n" for name in blocked) + textwrap.dedent(body)
    subprocess.run([sys.executable, "-I", "-c", code], check=True)


def test_toolbox_runs_without_agentserver_or_foundry_hosting() -> None:
    _run_without(
        ("azure.ai.agentserver.core", "agent_framework_foundry_hosting"),
        """
        import json

        from mcp import MCPError

        from agent_framework_foundry import FoundryToolbox
        from agent_framework_foundry._toolbox_context import (
            consent_requirements_from_error,
            get_request_context,
            reset_request_context,
            set_request_context,
            FoundryAgentRequestContext,
        )

        assert FoundryToolbox.__name__ == "FoundryToolbox"
        assert get_request_context().platform_headers() == {}
        assert get_request_context().user_id is None
        token = set_request_context(FoundryAgentRequestContext(user_id="user"))
        assert get_request_context().user_id == "user"
        reset_request_context(token)
        assert get_request_context().user_id is None

        payload = {"errors": [{"name": "learn", "type": "mcp", "error": {"code": "CONSENT_REQUIRED", "message": "https://logic-apis-westus.consent.azure-apim.net/login"}}]}
        assert consent_requirements_from_error(MCPError(-32006, json.dumps(payload))) is None
        """,
    )


def test_broken_optional_integration_is_not_reported_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_framework_foundry._toolbox_context import _import_optional

    (tmp_path / "broken_integration.py").write_text("import missing_transitive_dependency\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))

    assert _import_optional("absent_integration", frozenset({"absent_integration"})) is None
    with pytest.raises(ModuleNotFoundError) as error:
        _import_optional("broken_integration", frozenset({"broken_integration"}))
    assert error.value.name == "missing_transitive_dependency"
