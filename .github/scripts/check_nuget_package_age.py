# Copyright (c) Microsoft. All rights reserved.

"""Check the publish age of packages in a dedicated NuGet solution restore cache."""

from __future__ import annotations

import gzip
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

NUGET_SOURCE = "https://api.nuget.org/v3/index.json"
MINIMUM_AGE = timedelta(days=7)


def fetch_json(url: str) -> dict:
    for attempt in range(3):
        try:
            with urlopen(url, timeout=15) as response:
                data = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return json.loads(data)
        except HTTPError as exc:
            if attempt == 2 or (exc.code != 429 and exc.code < 500):
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def get_restored_packages(cache: Path) -> tuple[dict[str, set[str]], list[str]]:
    packages: dict[str, set[str]] = {}
    warnings = []
    for leaf in sorted(cache.glob("*/*")):
        if not leaf.is_dir():
            continue
        package, version = leaf.relative_to(cache).parts
        try:
            source = json.loads((leaf / ".nupkg.metadata").read_text(encoding="utf-8-sig")).get("source")
        except FileNotFoundError:
            source = None
        if source is None or source == "":
            warnings.append(f"{package} {version}: missing restore source metadata; cannot verify publish age")
            continue
        if source != NUGET_SOURCE:
            raise ValueError(f"{package} {version}: unexpected package source; cannot verify publish age")
        packages.setdefault(package, set()).add(version)
    if not packages and not warnings:
        raise ValueError(f"No restored NuGet packages found in {cache}")
    return packages, warnings


def get_registration_base() -> str:
    for resource in fetch_json(NUGET_SOURCE)["resources"]:
        if resource["@type"] == "RegistrationsBaseUrl/3.6.0":
            return resource["@id"]
    raise ValueError("nuget.org did not advertise SemVer 2 package registration metadata")


def parse_timestamp(value: str) -> datetime:
    date = datetime.fromisoformat(value)
    if date.tzinfo is None or date.year <= 1900:
        raise ValueError("NuGet did not supply a valid publication timestamp")
    return date


def fetch_package_metadata(url: str) -> dict | None:
    try:
        return fetch_json(url)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return None


def check_package(
    registration_base: str, package: str, versions: set[str], cutoff: datetime
) -> tuple[list[str], list[str]]:
    problems = []
    warnings = []
    remaining = set(versions)
    index = fetch_package_metadata(f"{registration_base.rstrip('/')}/{quote(package, safe='')}/index.json")
    for page in reversed(index["items"] if index is not None else []):
        if "items" not in page:
            page = fetch_package_metadata(page["@id"])
            if page is None:
                continue
        entries = page["items"]
        for entry in entries:
            metadata = entry["catalogEntry"]
            version = metadata["version"].split("+", 1)[0].lower()
            if version not in remaining:
                continue
            remaining.remove(version)
            try:
                published = metadata.get("published") or ""
                # NuGet uses a year-1900 sentinel for unlisted packages.
                if not published or metadata.get("listed") is False or published.startswith("1900-"):
                    catalog = fetch_package_metadata(metadata["@id"]) if "@id" in metadata else None
                    published = catalog.get("created") if catalog is not None else None
                if not published:
                    warnings.append(f"{package} {version}: missing publication timestamp")
                    continue
                published_at = parse_timestamp(published)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                problems.append(f"{package} {version}: could not verify publish age: {exc}")
                continue
            if published_at > cutoff:
                eligible_at = (published_at + MINIMUM_AGE).astimezone(UTC).isoformat()
                problems.append(f"{package} {version}: published {published}; eligible at {eligible_at}")
        if not remaining:
            break
    for version in sorted(remaining):
        warnings.append(f"{package} {version}: exact version not found in nuget.org registration metadata")
    return problems, warnings


def main() -> int:
    try:
        cutoff = datetime.now(UTC) - MINIMUM_AGE
        packages, warnings = get_restored_packages(Path(os.environ["NUGET_PACKAGES"]))
        restored_count = sum(map(len, packages.values())) + len(warnings)
        registration_base = get_registration_base() if packages else ""
        with ThreadPoolExecutor(max_workers=12) as executor:
            checks = {
                package: executor.submit(check_package, registration_base, package, versions, cutoff)
                for package, versions in packages.items()
            }
            problems = []
            for package, check in checks.items():
                try:
                    package_problems, package_warnings = check.result()
                    problems.extend(package_problems)
                    warnings.extend(package_warnings)
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    problems.append(
                        f"{package} {', '.join(sorted(packages[package]))}: could not verify publish age: {exc}"
                    )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"NuGet package age check could not run: {exc}", file=sys.stderr)
        return 1

    for warning in warnings:
        message = warning.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::warning::{message}", flush=True)
    if problems:
        print("NuGet packages must be published at least 7 days before CI can use them:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    print(
        f"Verified the publish age of {restored_count - len(warnings)} of {restored_count} restored NuGet package versions."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
