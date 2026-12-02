// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Security.Claims;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Carries explicit caller and request context passed to <see cref="AgentIsolationKeyProvider"/>
/// when resolving an isolation key for agent-owned resources.
/// </summary>
/// <remarks>
/// <para>
/// Passing context explicitly avoids ambient-context dependencies such as <c>IHttpContextAccessor</c>.
/// HTTP hosts populate <see cref="User"/>, <see cref="Services"/>, and <see cref="RawRepresentation"/>
/// directly from the incoming request before any detached background execution begins.
/// Non-HTTP hosts can populate <see cref="User"/>, <see cref="Services"/>, <see cref="RawRepresentation"/>,
/// or <see cref="AdditionalProperties"/> with their own transport identity and metadata.
/// </para>
/// </remarks>
public sealed class AgentIsolationContext
{
    /// <summary>
    /// Gets an empty <see cref="AgentIsolationContext"/> carrying no caller or request data.
    /// </summary>
    public static AgentIsolationContext Empty { get; } = new();

    /// <summary>
    /// Initializes a new instance of the <see cref="AgentIsolationContext"/> class.
    /// </summary>
    /// <param name="user">The caller principal associated with the current request or operation, if available.</param>
    /// <param name="services">The request- or operation-scoped service provider, if available.</param>
    /// <param name="rawRepresentation">
    /// The underlying transport- or host-specific context object (for example, an ASP.NET Core <c>HttpContext</c>), if available.
    /// </param>
    /// <param name="additionalProperties">
    /// Optional host- or transport-defined properties associated with the current request or operation.
    /// </param>
    public AgentIsolationContext(
        ClaimsPrincipal? user = null,
        IServiceProvider? services = null,
        object? rawRepresentation = null,
        IReadOnlyDictionary<string, object?>? additionalProperties = null)
    {
        this.User = user;
        this.Services = services;
        this.RawRepresentation = rawRepresentation;
        this.AdditionalProperties = additionalProperties;
    }

    /// <summary>
    /// Gets the caller principal associated with the current request or operation, if available.
    /// </summary>
    public ClaimsPrincipal? User { get; }

    /// <summary>
    /// Gets the service provider scoped to the current request or operation, if available.
    /// </summary>
    public IServiceProvider? Services { get; }

    /// <summary>
    /// Gets the underlying transport- or host-specific context object, if available.
    /// </summary>
    public object? RawRepresentation { get; }

    /// <summary>
    /// Gets optional host- or transport-defined properties associated with the current request or operation.
    /// </summary>
    public IReadOnlyDictionary<string, object?>? AdditionalProperties { get; }

    /// <summary>
    /// Retrieves a context object of the requested type, if available.
    /// </summary>
    /// <param name="serviceType">The type of context object to retrieve.</param>
    /// <returns>The requested object, or <see langword="null"/> if not available.</returns>
    /// <exception cref="ArgumentNullException"><paramref name="serviceType"/> is <see langword="null"/>.</exception>
    public object? GetService(Type serviceType)
    {
        _ = Throw.IfNull(serviceType);

        if (serviceType == typeof(AgentIsolationContext))
        {
            return this;
        }

        if (this.User is not null && serviceType.IsInstanceOfType(this.User))
        {
            return this.User;
        }

        if (this.RawRepresentation is not null && serviceType.IsInstanceOfType(this.RawRepresentation))
        {
            return this.RawRepresentation;
        }

        if (this.Services is not null && serviceType.IsInstanceOfType(this.Services))
        {
            return this.Services;
        }

        return null;
    }

    /// <summary>
    /// Retrieves a context object of type <typeparamref name="TService"/>, if available.
    /// </summary>
    /// <typeparam name="TService">The type of context object to retrieve.</typeparam>
    /// <returns>The requested object, or the default value of <typeparamref name="TService"/> if not available.</returns>
    public TService? GetService<TService>()
        => this.GetService(typeof(TService)) is TService service ? service : default;
}
