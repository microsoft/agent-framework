# OpenAIDecisions

A shared internal copy of `OpenAIDecisionClient` (`namespace Microsoft.Extensions.AI`) proposed for
`Microsoft.Extensions.AI.OpenAI` in [dotnet/extensions#7957](https://github.com/dotnet/extensions/pull/7957) at commit
`3bbb83549b684e4e7fce973ec64b9818116ba7ad`.

## Source

| Proposal | Pull request | Commit | File |
|---|---|---|---|
| OpenAI `IDecisionClient` adapter | [dotnet/extensions#7957](https://github.com/dotnet/extensions/pull/7957) | `3bbb83549b684e4e7fce973ec64b9818116ba7ad` | `src/Libraries/Microsoft.Extensions.AI.OpenAI/OpenAIDecisionClient.cs` |

## Placement and Sharing

Injected as internal source into both `Microsoft.Agents.AI.OpenAI` and `Microsoft.Agents.AI.Foundry` via
`<InjectSharedOpenAIDecisions>true</InjectSharedOpenAIDecisions>` in `dotnet/eng/MSBuild/Shared.props`, keeping
`Microsoft.Agents.AI.Foundry` independent of `Microsoft.Agents.AI.OpenAI` while sharing one adapter implementation:

- `Microsoft.Agents.AI.OpenAI` exposes `Microsoft.Extensions.AI.OpenAIDecisionClientExtensions.AsIDecisionClient(this DecisionsClient, string? = null)`.
- `Microsoft.Agents.AI.Foundry` exposes `Azure.AI.Extensions.OpenAI.ProjectDecisionsClientExtensions.AsIDecisionClient<TDecisionsClient>(this TDecisionsClient, string? = null) where TDecisionsClient : DecisionsClient`
  so `projectClient.GetProjectOpenAIClient().GetDecisionsClient().AsIDecisionClient(...)` works with Foundry alone (normalizing Foundry's
  `/api/projects/<project>/openai/v1` endpoint to `/openai/v1` while Foundry does not route project-scoped `/decisions`), while overload
  resolution unambiguously prefers the non-generic OpenAI extension when both packages are referenced.

## When Microsoft.Extensions.AI.OpenAI ships the adapter

1. Update `Microsoft.Extensions.AI.OpenAI` in `dotnet/Directory.Packages.props` (together with `Microsoft.Extensions.AI.Abstractions` and
   `Microsoft.Extensions.AI` when Layer 1 and Layer 2 ship).
2. Remove `dotnet/src/Shared/OpenAIDecisions/`, remove `InjectSharedOpenAIDecisions` from `dotnet/eng/MSBuild/Shared.props`,
   `Microsoft.Agents.AI.OpenAI.csproj`, and `Microsoft.Agents.AI.Foundry.csproj`.
3. Remove `OpenAIDecisionClientExtensions` from `Microsoft.Agents.AI.OpenAI` (and its entries in `PublicAPI/*/PublicAPI.Unshipped.txt`),
   and remove `ProjectDecisionsClientExtensions` from `Microsoft.Agents.AI.Foundry` once Foundry routes
   `/api/projects/<project>/openai/v1/decisions` or `Azure.AI.Extensions.OpenAI` overrides `GetDecisionsClient()`.
