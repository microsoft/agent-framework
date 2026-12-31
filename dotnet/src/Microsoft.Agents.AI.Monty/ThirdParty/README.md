# Third-party notices

The NuGet package ships the provider, a build-time installer, and filesystem bridge source.
It does not ship the native executables. The installer copies these notices alongside them:

- `Monty.LICENSE` — the [Monty 1.7.0 protocol](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-proto/proto/monty/v1/monty.proto) and MIT-licensed crate sources.
- `MontyRuntime.LICENSE` — the complete [upstream runtime license](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-runtime/LICENSE)
  (MIT, Python-2.0.1, and Apache-2.0), checked against the selected release archive.
- `Microsoft.AgentFramework.LICENSE` — the managed provider and native integration code.
- `Google.Protobuf.LICENSE` — the managed protobuf runtime linked by this package.
- `MontyFsBridge.THIRD-PARTY-NOTICES.txt` — dependencies of the bridge in `native/fs-bridge/Cargo.lock`.
- `MontyRuntime.THIRD-PARTY-NOTICES.txt` — dependencies of the published `monty-runtime` 1.7.0
  crate with its locked, default `standalone` features. Source for the unmodified MPL-2.0
  component `colored` 3.1.1 is available from [crates.io](https://crates.io/api/v1/crates/colored/3.1.1/download).

The installer also preserves `monty-runtime.cyclonedx.json` from the platform archive.
The upstream inventory includes optional dependency edges (for example `monty-proto`'s
`python` and `grpc` features) outside the [standalone build](https://github.com/pydantic/monty/blob/v1.7.0/crates/monty-runtime/Cargo.toml).
The notices cover the union of the locked Cargo build graphs for macOS and Linux (glibc),
on x64 and Arm64, not every optional feature of the upstream workspace.

Regenerate from the repository root when changing the runtime, bridge lockfile, targets or
features. Review any new licenses and compare the generated inventory with `cargo tree --locked`
and the selected archive's SBOM. Preserve the notices and applicable source information when
redistributing the executables.

```bash
cargo install cargo-about --version 0.9.2 --locked --features cli
dotnet/src/Microsoft.Agents.AI.Monty/ThirdParty/generate-notices.sh
```
