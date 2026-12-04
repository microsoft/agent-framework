// Copyright (c) Microsoft. All rights reserved.

using Microsoft.Extensions.Hosting;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

internal sealed class WorkflowHostBuilder : IWorkflowHostBuilder
{
    public string Name { get; }
    public IHostApplicationBuilder HostApplicationBuilder { get; }

    public WorkflowHostBuilder(string name, IHostApplicationBuilder hostApplicationBuilder)
    {
        this.Name = Throw.IfNullOrEmpty(name);
        this.HostApplicationBuilder = Throw.IfNull(hostApplicationBuilder);
    }
}
