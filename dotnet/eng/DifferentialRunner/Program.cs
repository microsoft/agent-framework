// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Text;
using System.Text.Json;
using DifferentialRunner;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

Console.InputEncoding = Encoding.UTF8;
Console.OutputEncoding = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);

JsonSerializerOptions jsonOptions = new(JsonSerializerDefaults.Web);
while (Console.ReadLine() is { } line)
{
    using JsonDocument document = JsonDocument.Parse(line);
    JsonElement scenario = document.RootElement.GetProperty("scenario");
    object result = document.RootElement.GetProperty("operation").GetString() switch
    {
        "agent_response" => AggregateResponse(scenario.Deserialize<Scenario>(jsonOptions) ?? throw new JsonException()),
        "declarative_workflow" => await WorkflowRunner.RunAsync(
            scenario.GetProperty("yaml").GetString() ?? throw new JsonException(),
            scenario.GetProperty("input").GetString() ?? throw new JsonException()).ConfigureAwait(false),
        _ => throw new JsonException("Unknown differential operation."),
    };
    Console.WriteLine(JsonSerializer.Serialize(result, jsonOptions));
}

static object AggregateResponse(Scenario input)
{
    AgentResponse response = input.Messages
        .SelectMany((message, index) => message.Chunks.Select(chunk =>
            new AgentResponseUpdate(new ChatRole(message.Role), chunk)
            {
                AgentId = input.AgentId,
                ResponseId = input.ResponseId,
                MessageId = FormattableString.Invariant($"message-{index}"),
            }))
        .ToAgentResponse();

    return new
    {
        response.AgentId,
        response.ResponseId,
        Messages = response.Messages.Select(message => new
        {
            message.MessageId,
            Role = message.Role.Value,
            message.Text,
        }),
    };
}

#pragma warning disable CA1812 // These protocol types are instantiated by JsonSerializer.
internal sealed record Scenario(string AgentId, string ResponseId, InputMessage[] Messages);

internal sealed record InputMessage(string Role, string[] Chunks);
#pragma warning restore CA1812
