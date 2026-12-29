#!/usr/bin/env bash

set -euo pipefail

readonly cargo_about_version="0.9.2"
readonly monty_runtime_version="1.7.0"
targets=(--target x86_64-unknown-linux-gnu --target aarch64-unknown-linux-gnu
         --target x86_64-apple-darwin --target aarch64-apple-darwin)

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
package_dir="$(cd "$script_dir/.." && pwd)"
bridge_manifest="$package_dir/native/fs-bridge/Cargo.toml"

if ! command -v cargo-about >/dev/null 2>&1; then
    echo "cargo-about $cargo_about_version is required." >&2
    echo "Install it with: cargo install cargo-about --version $cargo_about_version --locked --features cli" >&2
    exit 1
fi

actual_version="$(cargo about --version | awk '{print $2}')"
if [[ "$actual_version" != "$cargo_about_version" ]]; then
    echo "cargo-about $cargo_about_version is required; found $actual_version." >&2
    exit 1
fi

generate() {
    cargo about generate --locked --fail "${targets[@]}" \
        --config "$script_dir/about.toml" --manifest-path "$1" "$script_dir/about.hbs" \
        | awk '
            { sub(/[[:blank:]]+$/, "") }
            /^$/ { blanks = blanks "\n"; next }
            { printf "%s%s\n", blanks, $0; blanks = "" }
        ' > "$script_dir/$2.THIRD-PARTY-NOTICES.txt"
}

cp "$package_dir/../../../LICENSE" "$script_dir/Microsoft.AgentFramework.LICENSE"
generate "$bridge_manifest" MontyFsBridge

cargo info "monty-runtime@$monty_runtime_version" --registry crates-io >/dev/null
runtime_dir="$(
    find "${CARGO_HOME:-$HOME/.cargo}/registry/src" \
        -maxdepth 3 \
        -type d \
        -name "monty-runtime-$monty_runtime_version" \
        -print \
        | head -n 1
)"

if [[ -z "$runtime_dir" ]]; then
    echo "Could not locate the downloaded monty-runtime $monty_runtime_version crate." >&2
    exit 1
fi

generate "$runtime_dir/Cargo.toml" MontyRuntime
