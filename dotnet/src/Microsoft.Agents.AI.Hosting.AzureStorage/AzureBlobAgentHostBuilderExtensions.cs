// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Diagnostics.CodeAnalysis;
using Azure.Storage.Blobs;
using Microsoft.Agents.AI.Hosting.AzureStorage;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.Shared.DiagnosticIds;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Provides hosted agent registration extensions for Azure Blob Storage session persistence.
/// </summary>
public static class AzureBlobAgentHostBuilderExtensions
{
    /// <summary>
    /// Configures a hosted agent to persist sessions in an Azure Blob Storage container.
    /// </summary>
    /// <param name="builder">The agent host builder to configure.</param>
    /// <param name="containerClient">The Blob container client used to store sessions.</param>
    /// <param name="options">Optional session store configuration.</param>
    /// <param name="configureIsolation">
    /// An optional callback that changes the isolation settings of this agent's session store.
    /// By default, the caller's isolation key is added to every session key and is required.
    /// </param>
    /// <returns>The supplied <paramref name="builder"/>.</returns>
    /// <remarks>
    /// By default, isolation requires an <see cref="AgentIsolationKeyProvider"/> that
    /// supplies a trusted caller key. See <see cref="AgentSessionIsolationOptions"/>. Blob Storage credentials authorize the host's storage access, not the
    /// caller's access to a session. The host must separately authenticate and authorize its callers.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithAzureBlobSessionStore(
        this IAgentHostBuilder builder,
        BlobContainerClient containerClient,
        AzureBlobAgentSessionStoreOptions? options = null,
        Action<AgentSessionIsolationOptions>? configureIsolation = null)
    {
        Throw.IfNull(builder);
        Throw.IfNull(containerClient);

        return builder.WithAzureBlobSessionStore(
            (_, _) => containerClient,
            options,
            ServiceLifetime.Singleton,
            configureIsolation);
    }

    /// <summary>
    /// Configures a hosted agent to persist sessions in an Azure Blob Storage container supplied by a factory.
    /// </summary>
    /// <param name="builder">The agent host builder to configure.</param>
    /// <param name="createBlobContainerClient">
    /// A factory that receives the service provider and stable hosted agent registration name.
    /// </param>
    /// <param name="options">Optional session store configuration.</param>
    /// <param name="lifetime">The dependency injection lifetime of the registered session store.</param>
    /// <param name="configureIsolation">
    /// An optional callback that changes the isolation settings of this agent's session store.
    /// By default, the caller's isolation key is added to every session key and is required.
    /// </param>
    /// <returns>The supplied <paramref name="builder"/>.</returns>
    /// <remarks>
    /// By default, isolation requires an <see cref="AgentIsolationKeyProvider"/> that
    /// supplies a trusted caller key. See <see cref="AgentSessionIsolationOptions"/>. Blob Storage credentials authorize the host's storage access, not the
    /// caller's access to a session. The host must separately authenticate and authorize its callers.
    /// </remarks>
    [Experimental(DiagnosticIds.Experiments.AgentsAIExperiments)]
    public static IAgentHostBuilder WithAzureBlobSessionStore(
        this IAgentHostBuilder builder,
        Func<IServiceProvider, string, BlobContainerClient> createBlobContainerClient,
        AzureBlobAgentSessionStoreOptions? options = null,
        ServiceLifetime lifetime = ServiceLifetime.Singleton,
        Action<AgentSessionIsolationOptions>? configureIsolation = null)
    {
        Throw.IfNull(builder);
        Throw.IfNull(createBlobContainerClient);

        return builder.WithSessionStore(
            (serviceProvider, agentName) =>
            {
                BlobContainerClient containerClient =
                    Throw.IfNull(createBlobContainerClient(serviceProvider, agentName));
                return new AzureBlobAgentSessionStore(
                    containerClient,
                    options,
                    serviceProvider.GetService<ILoggerFactory>());
            },
            lifetime,
            configureIsolation);
    }
}
