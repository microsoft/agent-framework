# Copyright (c) Microsoft. All rights reserved.

from collections.abc import Iterator
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from scripts.dependencies.tests._dev_index import JsonIndexHandler, create_index


@pytest.fixture
def dev_pin_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, str]]:
    index_root = tmp_path / "index"
    create_index(index_root)
    handler = partial(JsonIndexHandler, directory=str(index_root))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    for name in (
        "DEPENDENCY_RELEASE_CUTOFF",
        "UV_EXCLUDE_NEWER",
        "UV_DEFAULT_INDEX",
        "UV_INDEX",
        "UV_INDEX_URL",
        "UV_EXTRA_INDEX_URL",
        "UV_CONFIG_FILE",
        "UV_OFFLINE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text(f"""
[project]
name = "fixture-workspace"
version = "1.0.0"
requires-python = ">=3.11"
dependencies = []

[dependency-groups]
dev = ["fixture-package==1.0.0"]

[tool.uv]
package = false
preview-features = ["index-exclude-newer"]

[[tool.uv.index]]
name = "pypi"
url = "{base_url}/pypi"
default = true
exclude-newer = "7 days"

[tool.uv.workspace]
members = []
""")
    (workspace / "tooling").mkdir()
    try:
        yield workspace, base_url
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
