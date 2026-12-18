// Copyright (c) Microsoft. All rights reserved.

using System.ClientModel.Primitives;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Runtime.CompilerServices;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Foundry;

/// <summary>
/// Pipeline policy that stamps <c>x-client-*</c> headers from the current
/// <see cref="ClientHeadersScope"/> onto outbound OpenAI Responses requests.
/// </summary>
/// <remarks>
/// <para>
/// Registered once per <see cref="OpenAIRequestPolicies"/> instance via the MEAI 10.9.0
/// extension hook. Headers are written using <see cref="PipelineRequestHeaders.Set(string, string)"/>
/// so per-call values overwrite anything stamped earlier in the pipeline (for example by static
/// pipeline policies registered on the underlying client). This also makes accidental double
/// registration value-stable.
/// </para>
/// </remarks>
internal sealed class ClientHeadersPolicy : PipelinePolicy
{
    public static ClientHeadersPolicy Instance { get; } = new ClientHeadersPolicy();

    private ClientHeadersPolicy()
    {
    }

    public override void Process(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
    {
        Stamp(message);
        ProcessNext(message, pipeline, currentIndex);
    }

    public override ValueTask ProcessAsync(PipelineMessage message, IReadOnlyList<PipelinePolicy> pipeline, int currentIndex)
    {
        Stamp(message);
        return ProcessNextAsync(message, pipeline, currentIndex);
    }

    private static void Stamp(PipelineMessage message)
    {
        var headers = ClientHeadersScope.Current;
        if (headers is null || headers.Count == 0)
        {
            return;
        }

        // Validate the entire snapshot before mutating the request so invalid input cannot
        // leave a partially stamped header set behind.
        foreach (var kvp in headers)
        {
            ClientHeaderValidation.Validate(kvp.Key, kvp.Value);
        }

        foreach (var kvp in headers)
        {
            // Per-call wins: Set overwrites any same-name header previously stamped by other policies.
            message.Request.Headers.Set(kvp.Key, kvp.Value);
        }
    }
}

/// <summary>
/// Tracks <see cref="PipelinePolicy"/> instances registered on an <see cref="OpenAIRequestPolicies"/>
/// instance using a <see cref="ConditionalWeakTable{TKey, TValue}"/> so duplicate registrations are
/// skipped in a trim- and AOT-safe manner without private reflection.
/// </summary>
/// <remarks>
/// MEAI 10.9.0's <see cref="OpenAIRequestPolicies"/> does not publicly expose its registered policies.
/// Because Foundry's internal singleton policies (<see cref="ClientHeadersPolicy"/>,
/// <see cref="UserIdentityPolicy"/>, <see cref="HostedSessionIdCapturePolicy"/>, and
/// <see cref="ServedModelPolicy"/>) are registered exclusively through this helper, tracking per-instance
/// registrations in a <see cref="ConditionalWeakTable{TKey, TValue}"/> deduplicates registrations
/// without leaking <see cref="OpenAIRequestPolicies"/> instances or depending on internal SDK fields.
/// </remarks>
[Experimental(DiagnosticIds.Experiments.AIOpenAIRequestPolicies)]
internal static class OpenAIRequestPoliciesRegistry
{
    private static readonly ConditionalWeakTable<OpenAIRequestPolicies, RegisteredPolicies> s_registered = new();

    /// <summary>
    /// Returns <see langword="true"/> if <paramref name="policy"/> has been registered on
    /// <paramref name="policies"/> via this registry.
    /// </summary>
    public static bool ContainsPolicy(OpenAIRequestPolicies policies, PipelinePolicy policy)
    {
        if (policies is null || policy is null)
        {
            return false;
        }

        return s_registered.TryGetValue(policies, out RegisteredPolicies? registered)
            && registered.Contains(policy);
    }

    /// <summary>
    /// Registers <paramref name="policy"/> on <paramref name="policies"/> if not already registered
    /// via this registry.
    /// </summary>
    /// <returns>
    /// <see langword="true"/> if <c>AddPolicy</c> was called on this invocation; <see langword="false"/>
    /// when the policy was already registered and the call was skipped.
    /// </returns>
    public static bool AddPolicyIfMissing(OpenAIRequestPolicies policies, PipelinePolicy policy, PipelinePosition position = PipelinePosition.PerCall)
    {
        _ = Throw.IfNull(policies);
        _ = Throw.IfNull(policy);

        RegisteredPolicies registered = s_registered.GetOrCreateValue(policies);
        return registered.TryAdd(policies, policy, position);
    }

    private sealed class RegisteredPolicies
    {
        private readonly List<PipelinePolicy> _policies = [];

        public bool Contains(PipelinePolicy policy)
        {
            lock (this._policies)
            {
                for (int i = 0; i < this._policies.Count; i++)
                {
                    if (ReferenceEquals(this._policies[i], policy))
                    {
                        return true;
                    }
                }

                return false;
            }
        }

        public bool TryAdd(OpenAIRequestPolicies target, PipelinePolicy policy, PipelinePosition position)
        {
            lock (this._policies)
            {
                for (int i = 0; i < this._policies.Count; i++)
                {
                    if (ReferenceEquals(this._policies[i], policy))
                    {
                        return false;
                    }
                }

                // Call AddPolicy before recording so a failure leaves the policy untracked and retryable.
                target.AddPolicy(policy, position);
                this._policies.Add(policy);
                return true;
            }
        }
    }
}
