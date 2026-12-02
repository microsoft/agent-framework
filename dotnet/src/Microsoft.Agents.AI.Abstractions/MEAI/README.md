# MEAI

A copy of the Layer 1 provider-neutral decision abstractions proposed for `Microsoft.Extensions.AI.Abstractions`:
`IDecisionClient`, `DecisionRequest`, `DecisionResponse`, Binary, Choice, and Score questions and answers,
`UnansweredDecisionAnswer`, `DecisionOptions`, `DecisionClientMetadata`, and `DecisionClientExtensions`. Decision models
(Jev, Azure OpenAI Decisions, and others) answer typed questions about a state or content items with probabilities,
instead of writing text.

The Layer 2 typed decision APIs (`DecisionDefinition<TResult>`, `DecisionResponse<TResult>`,
`DecisionEnumDefinition<TEnum>`, `DecisionAnswerSet`, `DecisionUnansweredException`, `DecisionClientTypedExtensions`,
and `DecisionBindingExtensions`) live in `Microsoft.Agents.AI/MEAI/`, matching the upstream split between
`Microsoft.Extensions.AI.Abstractions` and `Microsoft.Extensions.AI`.

The types are public, in the `Microsoft.Extensions.AI` namespace, and marked `[Experimental("MEAI001")]`, exactly as
proposed, although they ship in these Agent Framework packages. Code written against them today, such as provider
clients and samples, is the code that will compile against the shipped API. This follows how Agent Framework shipped
proposed MEAI types before they were released (#279, #426), and deleted them once MEAI shipped them (#427, #676).

## Source

| Proposal | Pull request | Commit | Target package |
|---|---|---|---|
| Layer 1: provider-neutral decision abstractions | [dotnet/extensions#7795](https://github.com/dotnet/extensions/pull/7795) | `77484f38675ea81041012e5ea477acbf3f0164d8` | `Microsoft.Agents.AI.Abstractions` (`MEAI/`) |
| Layer 2: decision interoperability (`DecisionDefinition<TResult>`, `Bind`, `AsAIFunction`) | [dotnet/extensions#7796](https://github.com/dotnet/extensions/pull/7796) | `a554adbd36673968f15a1b73c772888dd592fdb9` | `Microsoft.Agents.AI` (`MEAI/`) |

The Layer 1 files are `src/Libraries/Microsoft.Extensions.AI.Abstractions/Decisions/*.cs` at the `#7795` commit, and the
Layer 2 files are `src/Libraries/Microsoft.Extensions.AI/Decisions/*.cs` at the `#7796` commit, without changes.
`.editorconfig` keeps the upstream style and API shape from failing the build. The packages inject
`src/Shared/DiagnosticIds` and `src/Shared/Throw`, which provide the helpers the upstream code uses, and the polyfills
that the upstream code relies on for .NET Standard 2.0 and .NET Framework.

Not copied: the upstream tests, the upstream READMEs, and the registration of the decision types in
`AIJsonUtilities.DefaultOptions`. Serializing the decision types therefore uses reflection-based metadata unless callers
provide their own source-generated `JsonSerializerOptions`.

## Placement

The copy mirrors where MEAI places each layer upstream:

- Layer 1 abstractions live in `Microsoft.Agents.AI.Abstractions`, which every provider package depends on.
- Layer 2 typed helpers live in `Microsoft.Agents.AI`, which references `Microsoft.Agents.AI.Abstractions` and
  `Microsoft.Extensions.AI`.

Each public type must live in only one package, because duplicating a public type in a second package would make it
ambiguous (CS0433) for an application that references both. When upstream changes, copy the new files over these ones
and update the `PublicAPI/*/PublicAPI.Unshipped.txt` files in both packages. Each re-sync can break code that uses the
types, which their `MEAI001` diagnostic allows.

## When Microsoft.Extensions.AI ships the API

1. Update `Microsoft.Extensions.AI.Abstractions` and `Microsoft.Extensions.AI` in `Directory.Packages.props`. From that
   version on, the copied types conflict with the shipped ones, so the next steps go in the same change and the same
   release.
2. Delete both `MEAI/` folders (`Microsoft.Agents.AI.Abstractions/MEAI` and `Microsoft.Agents.AI/MEAI`) and their entries
   in `PublicAPI/*/PublicAPI.Unshipped.txt` (or `PublicAPI.Shipped.txt`, once a release has shipped them).
3. Add `[assembly: TypeForwardedTo(typeof(...))]` in `Microsoft.Agents.AI.Abstractions` (forwarding Layer 1 types to
   `Microsoft.Extensions.AI.Abstractions`) and `Microsoft.Agents.AI` (forwarding Layer 2 types to
   `Microsoft.Extensions.AI`), so applications compiled against these packages keep loading the types from MEAI. Suppress
   any package validation difference between these copies and the shipped shapes in `CompatibilitySuppressions.xml`.
4. Fix any difference between this copy and the shipped API in the packages that use it, such as
   `Microsoft.Agents.AI.OpenAI`, `Microsoft.Agents.AI.Foundry`, and the samples.
