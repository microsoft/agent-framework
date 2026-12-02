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


def get_restored_packages(cache: Path) -> dict[str, set[str]]:
    packages: dict[str, set[str]] = {}
    for path in sorted(cache.glob("*/*/.nupkg.metadata")):
        package, version, _ = path.relative_to(cache).parts
        source = json.loads(path.read_text(encoding="utf-8-sig")).get("source")
        if source != NUGET_SOURCE:
            raise ValueError(f"{package} {version}: unexpected or missing package source; cannot verify publish age")
        packages.setdefault(package, set()).add(version)
    if not packages:
        raise ValueError(f"No restored NuGet packages found in {cache}")
    return packages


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


def check_package(registration_base: str, package: str, versions: set[str], cutoff: datetime) -> list[str]:
    problems = []
    remaining = set(versions)
    index = fetch_json(f"{registration_base.rstrip('/')}/{quote(package, safe='')}/index.json")
    for page in reversed(index["items"]):
        entries = page["items"] if "items" in page else fetch_json(page["@id"])["items"]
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
                    published = fetch_json(metadata["@id"])["created"]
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
        problems.append(f"{package} {version}: exact version not found in nuget.org registration metadata")
    return problems


def main() -> int:
    try:
        cutoff = datetime.now(UTC) - MINIMUM_AGE
        packages = get_restored_packages(Path(os.environ["NUGET_PACKAGES"]))
        registration_base = get_registration_base()
        with ThreadPoolExecutor(max_workers=12) as executor:
            checks = {
                package: executor.submit(check_package, registration_base, package, versions, cutoff)
                for package, versions in packages.items()
            }
            problems = []
            for package, check in checks.items():
                try:
                    problems.extend(check.result())
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    problems.append(
                        f"{package} {', '.join(sorted(packages[package]))}: could not verify publish age: {exc}"
                    )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"NuGet package age check could not run: {exc}", file=sys.stderr)
        return 1

    if problems:
        print("NuGet packages must be published at least 7 days before CI can use them:", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    print(f"Verified the publish age of {sum(map(len, packages.values()))} restored NuGet package versions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
