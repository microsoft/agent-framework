// Copyright (c) Microsoft. All rights reserved.

using Microsoft.Extensions.DependencyInjection;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

internal sealed class AgentHostBuilder : IAgentHostBuilder
{
    public string Name { get; }
    public IServiceCollection Services { get; }

    public AgentHostBuilder(string name, IServiceCollection services)
    {
        this.Name = Throw.IfNullOrEmpty(name);
        this.Services = Throw.IfNull(services);
    }
}
