# Copyright (c) Microsoft. All rights reserved.

# ruff:file-ignore[implicit-namespace-package, undocumented-public-class, undocumented-public-method]

from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "check_nuget_package_age.py"
SPEC = importlib.util.spec_from_file_location("check_nuget_package_age", SCRIPT_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"Unable to load {SCRIPT_PATH}")
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class NuGetPackageAgeTests(unittest.TestCase):
    def test_exact_cutoff_passes_but_newer_transitive_version_fails(self) -> None:
        cutoff = datetime(2026, 6, 1, tzinfo=UTC)
        registration = "https://api.nuget.org/registration"
        responses = {
            f"{registration}/example/index.json": {
                "items": [
                    {"items": [{"catalogEntry": {"version": "1.0.0", "published": cutoff.isoformat()}}]},
                    {"@id": f"{registration}/page.json"},
                ]
            },
            f"{registration}/page.json": {
                "items": [
                    {
                        "catalogEntry": {
                            "version": "2.0.0-Preview+build",
                            "published": (cutoff + timedelta(seconds=1)).isoformat(),
                        }
                    }
                ]
            },
        }
        with patch.object(checker, "fetch_json", side_effect=responses.__getitem__):
            problems, warnings = checker.check_package(registration, "example", {"1.0.0", "2.0.0-preview"}, cutoff)
        self.assertEqual(len(problems), 1)
        self.assertIn("example 2.0.0-preview", problems[0])
        self.assertIn("eligible at 2026-06-08T00:00:01+00:00", problems[0])
        self.assertEqual(warnings, [])

    def test_unlisted_package_uses_actual_creation_date(self) -> None:
        cutoff = datetime(2026, 6, 1, tzinfo=UTC)
        registration = "https://api.nuget.org/registration"
        catalog = "https://api.nuget.org/catalog/package.json"
        metadata = {"version": "1.0.0", "listed": False, "published": "1900-01-01T00:00:00Z", "@id": catalog}
        responses = {
            f"{registration}/example/index.json": {"items": [{"items": [{"catalogEntry": metadata}]}]},
            catalog: {"created": "2026-06-02T00:00:00Z"},
        }
        with patch.object(checker, "fetch_json", side_effect=responses.__getitem__):
            problems, warnings = checker.check_package(registration, "example", {"1.0.0", "3.0.0"}, cutoff)
        self.assertIn("example 1.0.0: published 2026-06-02", problems[0])
        self.assertEqual(len(problems), 1)
        self.assertIn("example 3.0.0: exact version not found", warnings[0])

    def test_gate_reads_restore_cache_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            leaf = cache / "transitive" / "1.0.0" / ".nupkg.metadata"
            leaf.parent.mkdir(parents=True)
            leaf.write_text(json.dumps({"source": checker.NUGET_SOURCE}), encoding="utf-8")
            service_index = {
                "resources": [{"@type": "RegistrationsBaseUrl/3.6.0", "@id": "https://api.nuget.org/registration/"}]
            }
            with (
                patch.dict("os.environ", {"NUGET_PACKAGES": directory}),
                patch.object(checker, "fetch_json", side_effect=[service_index, URLError("unavailable")]),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                self.assertEqual(checker.main(), 1)
            self.assertIn("transitive 1.0.0: could not verify publish age", stderr.getvalue())

            old_metadata = {
                "items": [{"items": [{"catalogEntry": {"version": "1.0.0", "published": "2000-01-01T00:00:00Z"}}]}]
            }
            with (
                patch.dict("os.environ", {"NUGET_PACKAGES": directory}),
                patch.object(checker, "fetch_json", side_effect=[service_index, old_metadata]),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                self.assertEqual(checker.main(), 0)
            self.assertIn("1 of 1 restored NuGet package versions", stdout.getvalue())

            leaf.write_text(json.dumps({"source": "https://other.invalid/feed"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unexpected package source"):
                checker.get_restored_packages(cache)

    def test_missing_metadata_warns_without_hiding_young_packages(self) -> None:
        registration = "https://api.nuget.org/registration"
        service_index = {"resources": [{"@type": "RegistrationsBaseUrl/3.6.0", "@id": registration}]}
        # A missing package registration and a version without a timestamp are distinct from feed failures.
        missing_url = f"{registration}/missing-registration/index.json"
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            for package in ("missing-file", "missing-source", "missing-registration", "mixed"):
                leaf = cache / package / "1.0.0" / ".nupkg.metadata"
                leaf.parent.mkdir(parents=True)
                if package != "missing-file":
                    metadata = {} if package == "missing-source" else {"source": checker.NUGET_SOURCE}
                    leaf.write_text(json.dumps(metadata), encoding="utf-8")
            mixed_version = cache / "mixed" / "2.0.0" / ".nupkg.metadata"
            mixed_version.parent.mkdir()
            mixed_version.write_text(json.dumps({"source": checker.NUGET_SOURCE}), encoding="utf-8")

            for published, expected_exit in (("2000-01-01T00:00:00Z", 0), (datetime.now(UTC).isoformat(), 1)):
                with self.subTest(published=published):
                    responses = {
                        checker.NUGET_SOURCE: service_index,
                        f"{registration}/mixed/index.json": {
                            "items": [
                                {
                                    "items": [
                                        {"catalogEntry": {"version": "1.0.0"}},
                                        {"catalogEntry": {"version": "2.0.0", "published": published}},
                                    ]
                                }
                            ]
                        },
                    }

                    def fetch(url: str, responses: dict = responses) -> dict:
                        if url == missing_url:
                            raise HTTPError(url, 404, "Not Found", None, None)
                        return responses[url]

                    with (
                        patch.dict("os.environ", {"NUGET_PACKAGES": directory}),
                        patch.object(checker, "fetch_json", side_effect=fetch),
                        redirect_stdout(io.StringIO()) as stdout,
                        redirect_stderr(io.StringIO()) as stderr,
                    ):
                        self.assertEqual(checker.main(), expected_exit)
                    for package in ("missing-file", "missing-source", "missing-registration", "mixed"):
                        self.assertIn(f"::warning::{package} 1.0.0:", stdout.getvalue())
                    if expected_exit:
                        self.assertIn("mixed 2.0.0: published", stderr.getvalue())
                    else:
                        self.assertIn("1 of 5 restored NuGet package versions", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
