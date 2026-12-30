#!/usr/bin/env bash
# Copyright (c) Microsoft. All rights reserved.
#
# Provision the native assets at build time. Nothing is downloaded by the .NET provider.
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 || -z "$1" || ( $# -eq 2 && "$2" != --worker-only ) ]]; then
    echo "Usage: bash install.sh <application-native-directory> [--worker-only]" >&2
    exit 2
fi

out="$1"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
version=1.7.0
case "$(uname -s)-$(uname -m)" in
    Linux-x86_64)
        platform=manylinux_2_28_x86_64
        location=fa/b7/220a5bdc710f76ada52396bcb04f75d92a53f8f1cf0d15bfae38ed67128f
        sha=e7636925b62abb56d411ca49c9be243858e2725c70658d8bd8bd87414901024a ;;
    Linux-aarch64)
        platform=manylinux_2_28_aarch64
        location=0c/10/709dd1372bb6a9e38c8e9289aed9b2942e6d2fb52b3a919881cbe810b82b
        sha=061c3fc7a3a66726571b467c76aca4b0994b075332d6ce3915e6f79739df3580 ;;
    Darwin-x86_64)
        platform=macosx_10_12_x86_64
        location=95/51/a61f65ad1c775d381ca9301809606de83942d0965322b0e9cd827dc508fd
        sha=ebc0d9ece29d99917a2754b48c7ba3ec746011403ab1dc2bd073527c38f8c1fd ;;
    Darwin-arm64)
        platform=macosx_11_0_arm64
        location=1b/ef/f5162238aabab7c44b19062bd44de18da8be1a610b6408a260f5fe436bb1
        sha=206a7533bdb1743f6ac1d55dd608dbaca509da7d0c865a9ebc0ea3244d2ca112 ;;
    *)
        echo "The Monty installer supports Linux (glibc 2.28+) and macOS on x64 and Arm64." >&2
        exit 1 ;;
esac

work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
archive="$work/runtime.whl"
if [[ -n "${MONTY_RUNTIME_WHEEL:-}" ]]; then
    cp -- "$MONTY_RUNTIME_WHEEL" "$archive"
else
    curl --fail --silent --show-error --location --proto '=https' --retry 3 \
        "https://files.pythonhosted.org/packages/$location/pydantic_monty_runtime-$version-py3-none-$platform.whl" \
        -o "$archive"
fi
if command -v sha256sum >/dev/null; then
    printf '%s  %s\n' "$sha" "$archive" | sha256sum -c -
else
    printf '%s  %s\n' "$sha" "$archive" | shasum -a 256 -c -
fi

# The wheel is a ZIP archive. Extract only the native Rust executable and distribution metadata.
unzip -p "$archive" '*/scripts/monty' > "$work/monty"
unzip -p "$archive" '*/licenses/LICENSE' > "$work/MontyRuntime.LICENSE"
unzip -p "$archive" '*/sboms/monty-runtime.cyclonedx.json' > "$work/monty-runtime.cyclonedx.json"
licenses="$here/../licenses"
if [[ ! -d "$licenses" ]]; then
    licenses="$here/../ThirdParty"
fi
cmp "$work/MontyRuntime.LICENSE" "$licenses/MontyRuntime.LICENSE"
chmod 0555 "$work/monty"
"$work/monty" --version

mkdir -p "$out/licenses"
if [[ "${2:-}" != --worker-only ]]; then
    target="${CARGO_TARGET_DIR:-$work/target}"
    cargo build --locked --release --manifest-path "$here/fs-bridge/Cargo.toml" --target-dir "$target"
    install -m 0555 "$target/release/agent-framework-monty-fs-bridge" "$out/agent-framework-monty-fs-bridge"
fi

install -m 0555 "$work/monty" "$out/monty"
install -m 0444 "$licenses/README.md" "$licenses"/*.LICENSE "$licenses"/*THIRD-PARTY-NOTICES.txt "$out/licenses/"
install -m 0444 "$work/monty-runtime.cyclonedx.json" "$out/licenses/"
