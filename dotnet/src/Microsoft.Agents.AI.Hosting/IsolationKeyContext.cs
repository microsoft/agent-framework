// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Security.Claims;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Carries explicit caller and request context passed to <see cref="IsolationKeyProvider"/>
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
public sealed class IsolationKeyContext
{
    /// <summary>
    /// Gets an empty <see cref="IsolationKeyContext"/> carrying no caller or request data.
    /// </summary>
    public static IsolationKeyContext Empty { get; } = new();

    /// <summary>
    /// Initializes a new instance of the <see cref="IsolationKeyContext"/> class.
    /// </summary>
    /// <param name="user">The caller principal associated with the current request or operation, if available.</param>
    /// <param name="services">The request- or operation-scoped service provider, if available.</param>
    /// <param name="rawRepresentation">
    /// The underlying transport- or host-specific context object (for example, an ASP.NET Core <c>HttpContext</c>), if available.
    /// </param>
    /// <param name="additionalProperties">
    /// Optional host- or transport-defined properties associated with the current request or operation.
    /// </param>
    public IsolationKeyContext(
        ClaimsPrincipal? user = null,
        IServiceProvider? services = null,
        object? rawRepresentation = null,
        AdditionalPropertiesDictionary? additionalProperties = null)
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
    public AdditionalPropertiesDictionary? AdditionalProperties { get; }
}
