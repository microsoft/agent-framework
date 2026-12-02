// Copyright (c) Microsoft. All rights reserved.

using Microsoft.AspNetCore.Http;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// ASP.NET Core extension methods for creating and inspecting <see cref="AgentIsolationContext"/> instances.
/// </summary>
public static class AgentIsolationContextAspNetCoreExtensions
{
    /// <summary>
    /// Creates an <see cref="AgentIsolationContext"/> populated from the specified <see cref="HttpContext"/>.
    /// </summary>
    /// <param name="httpContext">The ASP.NET Core <see cref="HttpContext"/> for the current request.</param>
    /// <returns>
    /// An <see cref="AgentIsolationContext"/> carrying <see cref="HttpContext.User"/>,
    /// <see cref="HttpContext.RequestServices"/>, and <paramref name="httpContext"/> as its raw representation.
    /// </returns>
    /// <exception cref="System.ArgumentNullException"><paramref name="httpContext"/> is <see langword="null"/>.</exception>
    public static AgentIsolationContext ToAgentIsolationContext(this HttpContext httpContext)
    {
        _ = Throw.IfNull(httpContext);

        return new AgentIsolationContext(
            user: httpContext.User,
            services: httpContext.RequestServices,
            rawRepresentation: httpContext);
    }

    /// <summary>
    /// Retrieves the ASP.NET Core <see cref="HttpContext"/> carried by <paramref name="context"/>, if any.
    /// </summary>
    /// <param name="context">The isolation context to inspect.</param>
    /// <returns>
    /// The <see cref="HttpContext"/> associated with <paramref name="context"/>, or <see langword="null"/>
    /// when the context did not originate from an ASP.NET Core request.
    /// </returns>
    /// <exception cref="System.ArgumentNullException"><paramref name="context"/> is <see langword="null"/>.</exception>
    public static HttpContext? GetHttpContext(this AgentIsolationContext context)
    {
        _ = Throw.IfNull(context);

        return context.GetService<HttpContext>();
    }
}
