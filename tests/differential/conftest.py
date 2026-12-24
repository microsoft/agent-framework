# Copyright (c) Microsoft. All rights reserved.

import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis.database import DirectoryBasedExampleDatabase

ROOT = Path(__file__).resolve().parents[2]
DOTNET = ROOT / "dotnet"
RUNNER = DOTNET / "eng" / "DifferentialRunner"
settings.register_profile(
    "differential",
    database=DirectoryBasedExampleDatabase(Path(__file__).with_name(".hypothesis") / "examples"),
)


@pytest.fixture(scope="session")
def dotnet_exchange() -> Iterator[Callable[[str, object], object]]:
    """Build the checkout's .NET adapter and reuse it across examples."""
    build = subprocess.run(
        ["dotnet", "build", str(RUNNER), "--configuration", "Release", "--tl:off"],
        cwd=DOTNET,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if build.returncode:
        pytest.fail(f".NET differential adapter build failed:\n{build.stdout}\n{build.stderr}", pytrace=False)

    with subprocess.Popen(
        ["dotnet", str(RUNNER / "bin" / "Release" / "net11.0" / "DifferentialRunner.dll")],
        cwd=DOTNET,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
    ) as process:
        assert process.stdin is not None
        assert process.stdout is not None
        stdin, stdout = process.stdin, process.stdout

        def run(operation: str, scenario: object) -> object:
            stdin.write(json.dumps({"operation": operation, "scenario": scenario}) + "\n")
            stdin.flush()
            line = stdout.readline()
            if not line:
                pytest.fail(f".NET adapter exited without a response for {scenario!r} (exit {process.wait()})")
            return json.loads(line)

        try:
            yield run
        finally:
            stdin.close()
            try:
                returncode = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                pytest.fail(".NET adapter did not exit after its input was closed")
            if returncode:
                pytest.fail(f".NET adapter exited with code {returncode}")
