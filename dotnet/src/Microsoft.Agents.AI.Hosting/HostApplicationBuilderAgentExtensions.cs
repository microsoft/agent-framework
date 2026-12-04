// Copyright (c) Microsoft. All rights reserved.

using System;
using Microsoft.Extensions.AI;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Shared.Diagnostics;

namespace Microsoft.Agents.AI.Hosting;

/// <summary>
/// Provides extension methods for registering AI agents in a host application builder.
/// </summary>
public static class HostApplicationBuilderAgentExtensions
{
    /// <summary>
    /// Registers a <see cref="ChatClientAgent"/> with the specified name and instructions, resolving the chat client from dependency injection.
    /// </summary>
    /// <param name="builder">The host application builder to configure.</param>
    /// <param name="name">The name of the agent.</param>
    /// <param name="instructions">The instructions for the agent.</param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    /// <exception cref="ArgumentNullException">Thrown when <paramref name="builder"/> or <paramref name="name"/> is null.</exception>
    /// <remarks>
    /// To configure the agent further, for example with tools, use <see cref="AddAIAgent(IHostApplicationBuilder, string, Func{IServiceProvider, string, AIAgent}, ServiceLifetime)"/>
    /// and create the agent in the factory.
    /// </remarks>
    public static IAgentHostBuilder AddChatClientAgent(this IHostApplicationBuilder builder, string name, string? instructions, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        Throw.IfNull(builder);
        Throw.IfNullOrEmpty(name);
        return builder.Services.AddChatClientAgent(name, instructions, lifetime);
    }

    /// <summary>
    /// Registers a <see cref="ChatClientAgent"/> with the specified name, instructions, and chat client instance.
    /// </summary>
    /// <param name="builder">The host application builder to configure.</param>
    /// <param name="name">The name of the agent.</param>
    /// <param name="instructions">The instructions for the agent.</param>
    /// <param name="chatClient">The chat client which the agent will use for inference.</param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    /// <exception cref="ArgumentNullException">Thrown when <paramref name="builder"/> or <paramref name="name"/> is null.</exception>
    /// <remarks>
    /// To configure the agent further, for example with tools, use <see cref="AddAIAgent(IHostApplicationBuilder, string, Func{IServiceProvider, string, AIAgent}, ServiceLifetime)"/>
    /// and create the agent in the factory.
    /// </remarks>
    public static IAgentHostBuilder AddChatClientAgent(this IHostApplicationBuilder builder, string name, string? instructions, IChatClient chatClient, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        Throw.IfNull(builder);
        Throw.IfNullOrEmpty(name);
        return builder.Services.AddChatClientAgent(name, instructions, chatClient, lifetime);
    }

    /// <summary>
    /// Registers a <see cref="ChatClientAgent"/> with the specified name, instructions, and description, using a chat client resolved by an optional service key.
    /// </summary>
    /// <param name="builder">The host application builder to configure.</param>
    /// <param name="name">The name of the agent.</param>
    /// <param name="instructions">The instructions for the agent.</param>
    /// <param name="description">A description of the agent.</param>
    /// <param name="chatClientServiceKey">The key to use when resolving the chat client from the service provider. If null, a non-keyed service will be resolved.</param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    /// <exception cref="ArgumentNullException">Thrown when <paramref name="builder"/> or <paramref name="name"/> is null.</exception>
    /// <remarks>
    /// To configure the agent further, for example with tools, use <see cref="AddAIAgent(IHostApplicationBuilder, string, Func{IServiceProvider, string, AIAgent}, ServiceLifetime)"/>
    /// and create the agent in the factory.
    /// </remarks>
    public static IAgentHostBuilder AddChatClientAgent(this IHostApplicationBuilder builder, string name, string? instructions, string? description, object? chatClientServiceKey, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        Throw.IfNull(builder);
        Throw.IfNullOrEmpty(name);
        return builder.Services.AddChatClientAgent(name, instructions, description, chatClientServiceKey, lifetime);
    }

    /// <summary>
    /// Registers a <see cref="ChatClientAgent"/> with the specified name and instructions, using a chat client resolved by an optional service key.
    /// </summary>
    /// <param name="builder">The host application builder to configure.</param>
    /// <param name="name">The name of the agent.</param>
    /// <param name="instructions">The instructions for the agent.</param>
    /// <param name="chatClientServiceKey">The key to use when resolving the chat client from the service provider. If null, a non-keyed service will be resolved.</param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    /// <exception cref="ArgumentNullException">Thrown when <paramref name="builder"/> or <paramref name="name"/> is null.</exception>
    /// <remarks>
    /// To configure the agent further, for example with tools, use <see cref="AddAIAgent(IHostApplicationBuilder, string, Func{IServiceProvider, string, AIAgent}, ServiceLifetime)"/>
    /// and create the agent in the factory.
    /// </remarks>
    public static IAgentHostBuilder AddChatClientAgent(this IHostApplicationBuilder builder, string name, string? instructions, object? chatClientServiceKey, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        Throw.IfNull(builder);
        Throw.IfNullOrEmpty(name);
        return builder.Services.AddChatClientAgent(name, instructions, chatClientServiceKey, lifetime);
    }

    /// <summary>
    /// Registers an AI agent created by a custom factory delegate.
    /// </summary>
    /// <param name="builder">The host application builder to configure.</param>
    /// <param name="name">The name of the agent.</param>
    /// <param name="createAgentDelegate">A factory delegate that creates the AI agent instance, including its tools. The delegate receives the service provider and agent name as parameters.</param>
    /// <param name="lifetime">The DI service lifetime for the agent registration. Defaults to <see cref="ServiceLifetime.Singleton"/>.</param>
    /// <returns>An <see cref="IAgentHostBuilder"/> for configuring how the agent is hosted.</returns>
    /// <exception cref="ArgumentNullException">Thrown when <paramref name="builder"/>, <paramref name="name"/>, or <paramref name="createAgentDelegate"/> is null.</exception>
    /// <exception cref="ArgumentException">Thrown when <paramref name="name"/> is empty.</exception>
    /// <exception cref="InvalidOperationException">Thrown when the agent factory delegate returns null or an invalid AI agent instance.</exception>
    public static IAgentHostBuilder AddAIAgent(this IHostApplicationBuilder builder, string name, Func<IServiceProvider, string, AIAgent> createAgentDelegate, ServiceLifetime lifetime = ServiceLifetime.Singleton)
    {
        Throw.IfNull(builder);
        return builder.Services.AddAIAgent(name, createAgentDelegate, lifetime);
    }
}
