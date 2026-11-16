# Copyright (c) Microsoft. All rights reserved.

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

SAMPLES = Path(__file__).parents[4] / "samples"
HOSTED = SAMPLES / "04-hosting" / "foundry-hosted-agents"


@pytest.mark.parametrize(
    ("sample", "protocol", "entry_point"),
    [
        (HOSTED / "invocations" / "basic", "invocations", "main.py"),
        (HOSTED / "invocations" / "break_glass", "invocations", "main.py"),
        (HOSTED / "invocations" / "telegram", "invocations", "main.py"),
        (HOSTED / "responses" / "azure_search_rag", "responses", "main.py"),
        (HOSTED / "responses" / "basic", "responses", "main.py"),
        (HOSTED / "responses" / "custom_storage", "responses", "main.py"),
        (HOSTED / "responses" / "declarative_customer_support", "responses", "main.py"),
        (HOSTED / "responses" / "files", "responses", "main.py"),
        (HOSTED / "responses" / "foundry_memory", "responses", "main.py"),
        (HOSTED / "responses" / "foundry_toolbox", "responses", "main.py"),
        (HOSTED / "responses" / "foundry_toolbox_mcp_skills", "responses", "main.py"),
        (HOSTED / "responses" / "mcp", "responses", "main.py"),
        (HOSTED / "responses" / "monty_codeact", "responses", "main.py"),
        (HOSTED / "responses" / "observability", "responses", "main.py"),
        (HOSTED / "responses" / "resilient_long_running_workflow", "responses", "main.py"),
        (HOSTED / "responses" / "steerable_long_running_agent", "responses", "main.py"),
        (HOSTED / "responses" / "tools", "responses", "main.py"),
        (HOSTED / "responses" / "workflows", "responses", "main.py"),
        (SAMPLES / "04-hosting" / "container" / "hyperlight_codeact", "responses", "main.py"),
        (
            SAMPLES / "02-agents" / "harness" / "build_your_own_claw" / "claw_step04_production_ready",
            "responses",
            "hosted.py",
        ),
    ],
)
def test_hosted_agent_uses_a_self_contained_azure_project(sample: Path, protocol: str, entry_point: str) -> None:
    config = yaml.safe_load((sample / "azure.yaml").read_text(encoding="utf-8"))
    services = config["services"]
    projects = {name: service for name, service in services.items() if service["host"] == "azure.ai.project"}
    agents = [service for service in services.values() if service["host"] == "azure.ai.agent"]

    assert len(projects) == 1
    assert len(agents) == 1
    agent = agents[0]
    assert next(iter(projects)) in agent["uses"]
    assert agent["kind"] == "hosted"
    assert agent["protocols"] == [{"protocol": protocol, "version": "2.0.0"}]
    assert agent["env"]["PYTHONNOUSERSITE"] == "1"
    assert "FOUNDRY_PROJECT_ENDPOINT" not in agent["env"]

    source = (sample / agent["project"]).resolve()
    assert source.is_relative_to(sample.resolve())
    assert (source / entry_point).is_file()
    if "codeConfiguration" in agent:
        assert agent["codeConfiguration"]["entryPoint"] == entry_point
    else:
        assert (source / "Dockerfile").is_file()
        assert agent["docker"]["remoteBuild"] is True
        assert agent["startupCommand"].endswith(entry_point)

    assert not (sample / "agent.manifest.yaml").exists()
    assert not (sample / "agent.yaml").exists()

    if sample.name == "resilient_long_running_workflow":
        assert "AZURE_AI_MODEL_DEPLOYMENT_NAME" not in agent["env"]
        assert not next(iter(projects.values())).get("deployments")
    else:
        assert agent["env"]["AZURE_AI_MODEL_DEPLOYMENT_NAME"] == "${AZURE_AI_MODEL_DEPLOYMENT_NAME}"

    if sample.name == "claw_step04_production_ready":
        assert agent["env"]["TOOLBOX_MCP_SERVER_URL"] == "${TOOLBOX_MCP_SERVER_URL:-}"
        assert agent["env"]["PURVIEW_CLIENT_APP_ID"] == "${PURVIEW_CLIENT_APP_ID:-}"


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ("azure_search_rag", ("AZURE_SEARCH_ENDPOINT", "AZURE_SEARCH_INDEX_NAME")),
        ("custom_storage", ("AZURE_COSMOS_ENDPOINT", "COSMOS_DATABASE_NAME", "COSMOS_CONTAINER_NAME")),
        ("foundry_memory", ("MEMORY_STORE_NAME",)),
        ("foundry_toolbox_mcp_skills", ("TOOLBOX_ENDPOINT",)),
        ("mcp", ("GITHUB_PAT",)),
    ],
)
def test_hosted_agent_passes_sample_specific_configuration(sample: str, expected: tuple[str, ...]) -> None:
    config = yaml.safe_load((HOSTED / "responses" / sample / "azure.yaml").read_text(encoding="utf-8"))
    agent = next(service for service in config["services"].values() if service["host"] == "azure.ai.agent")

    for name in expected:
        assert agent["env"][name] == f"${{{name}}}"


def test_files_sample_deploys_its_toolbox_before_the_agent() -> None:
    config = yaml.safe_load((HOSTED / "responses" / "files" / "azure.yaml").read_text(encoding="utf-8"))
    services = config["services"]
    toolbox = services["agent-tools"]
    agent = next(service for service in services.values() if service["host"] == "azure.ai.agent")

    assert toolbox["host"] == "azure.ai.toolbox"
    assert {tool["type"] for tool in toolbox["tools"]} == {"web_search", "code_interpreter"}
    assert "agent-tools" in agent["uses"]
    assert agent["env"]["TOOLBOX_NAME"] == "agent-tools"


def test_toolbox_sample_wires_the_managed_toolbox_endpoint() -> None:
    config = yaml.safe_load((HOSTED / "responses" / "foundry_toolbox" / "azure.yaml").read_text(encoding="utf-8"))
    services = config["services"]
    toolbox = services["agent-tools"]
    agent = next(service for service in services.values() if service["host"] == "azure.ai.agent")

    assert toolbox["host"] == "azure.ai.toolbox"
    assert {"ghmcppat", "langmcpconn", "foundrymcpconn"} <= set(toolbox["uses"])
    assert "agent-tools" in agent["uses"]
    assert agent["env"]["TOOLBOX_ENDPOINT"] == "${TOOLBOX_AGENT_TOOLS_MCP_ENDPOINT}"


@pytest.mark.skipif(shutil.which("git") is None, reason="Git is required to evaluate azd ignore rules")
@pytest.mark.parametrize(
    ("sample", "required_files"),
    [
        (
            "foundry_toolbox",
            (
                Path(".env.example"),
                Path("toolbox.yaml"),
                Path("scripts") / "list-foundry-connectors.sh",
                Path("scripts") / "list-foundry-connectors.ps1",
            ),
        ),
        (
            "foundry_toolbox_mcp_skills",
            (
                Path(".env.example"),
                Path("toolbox.yaml"),
                Path("skills") / "support-style" / "SKILL.md",
                Path("skills") / "escalation-policy" / "SKILL.md",
            ),
        ),
    ],
)
def test_toolbox_template_includes_setup_files(tmp_path: Path, sample: str, required_files: tuple[Path, ...]) -> None:
    source = HOSTED / "responses" / sample
    for path in required_files:
        assert (source / path).is_file()
    files = (Path(".env"), *required_files)
    for path in files:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
    (tmp_path / ".gitignore").write_text((source / ".azdignore").read_text(encoding="utf-8"), encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", "--template="], cwd=tmp_path, check=True, timeout=30)
    result = subprocess.run(
        ["git", "-c", "core.excludesfile=", "check-ignore", "--no-index", "--", *files],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [".env"]
