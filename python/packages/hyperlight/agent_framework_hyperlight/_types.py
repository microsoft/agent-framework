# Copyright (c) Microsoft. All rights reserved.

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple, TypeAlias


class FileMount(NamedTuple):
    """Map a host file or directory into the sandbox input tree."""

    host_path: str | Path
    mount_path: str


FileMountHostPath: TypeAlias = str | Path
FileMountInput: TypeAlias = str | tuple[FileMountHostPath, str] | FileMount


class AllowedDomain(NamedTuple):
    """Allow requests to a host or HTTP(S) URL, optionally restricted by HTTP method.

    Bare hosts use HTTPS. A URL may include a port and a case-sensitive path prefix.
    """

    target: str
    methods: tuple[str, ...] | None = None


AllowedDomainInput: TypeAlias = str | tuple[str, str | Sequence[str]] | AllowedDomain
