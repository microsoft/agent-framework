# Copyright (c) Microsoft. All rights reserved.

"""Build a small, local package index for development-pin tests."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler
from pathlib import Path
from zipfile import ZipFile


class JsonIndexHandler(SimpleHTTPRequestHandler):
    """Serve Simple API JSON and wheel files from a temporary directory."""

    extensions_map = {**SimpleHTTPRequestHandler.extensions_map, ".json": "application/vnd.pypi.simple.v1+json"}

    def do_GET(self) -> None:
        if self.path.endswith("/"):
            self.path += "index.json"
        super().do_GET()

    def log_message(self, format: str, *args: object) -> None:
        pass


def create_index(directory: Path) -> None:
    files_dir = directory / "files"
    files_dir.mkdir(parents=True)
    packages = {
        "fixture-package": [
            ("1.0.0", 30, ">=3.11", "py3-none-any"),
            ("1.5.0", 10, ">=3.11", "py3-none-any"),
            ("2.0.0", 1, ">=3.11", "py3-none-any"),
        ],
        "split-package": [
            ("1.0.0", 30, ">=3.11", "py3-none-any"),
            ("2.0.0", 10, ">=3.12", "py3-none-any"),
        ],
        "artifact-package": [
            ("1.0.0", 30, ">=3.11", "py3-none-any"),
            ("2.0.0", 10, ">=3.11", "cp313-cp313-win_amd64"),
            ("2.0.0", 1, ">=3.11", "py3-none-any"),
        ],
        "preview-package": [
            ("1.0.0a1", 30, ">=3.11", "py3-none-any"),
            ("1.0.0b1", 10, ">=3.11", "py3-none-any"),
        ],
    }
    for package, releases in packages.items():
        normalized = package.replace("-", "_")
        files = []
        for version, age, python_requirement, tag in releases:
            filename = f"{normalized}-{version}-{tag}.whl"
            wheel = files_dir / filename
            dist_info = f"{normalized}-{version}.dist-info"
            extra = "Provides-Extra: special\n" if package == "fixture-package" else ""
            if package == "fixture-package" and version == "1.5.0":
                extra += 'Requires-Dist: fixture-missing==1.0; extra == "special"\n'
            with ZipFile(wheel, "w") as archive:
                archive.writestr(f"{normalized}/__init__.py", "")
                archive.writestr(
                    f"{dist_info}/METADATA",
                    f"Metadata-Version: 2.3\nName: {package}\nVersion: {version}\n"
                    f"Requires-Python: {python_requirement}\n{extra}\n",
                )
                archive.writestr(
                    f"{dist_info}/WHEEL",
                    f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: {tag}\n",
                )
                archive.writestr(f"{dist_info}/RECORD", "")
            files.append({
                "filename": filename,
                "url": f"/files/{filename}",
                "hashes": {"sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()},
                "requires-python": python_requirement,
                "upload-time": (datetime.now(timezone.utc) - timedelta(days=age)).isoformat(),
            })

        for index_name in ("pypi", "proxy"):
            package_dir = directory / index_name / package
            package_dir.mkdir(parents=True)
            (package_dir / "index.json").write_text(
                json.dumps({"meta": {"api-version": "1.0"}, "name": package, "files": files})
            )
