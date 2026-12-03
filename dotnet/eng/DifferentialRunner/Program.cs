// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Linq;
using System.Text;
using System.Text.Json;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

Console.InputEncoding = Encoding.UTF8;
Console.OutputEncoding = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);

JsonSerializerOptions jsonOptions = new(JsonSerializerDefaults.Web);
while (Console.ReadLine() is { } line)
{
    var input = JsonSerializer.Deserialize<Scenario>(line, jsonOptions) ?? throw new JsonException();
    AgentResponse response = input.Messages
        .SelectMany((message, index) => message.Chunks.Select(chunk =>
            new AgentResponseUpdate(new ChatRole(message.Role), chunk)
            {
                AgentId = input.AgentId,
                ResponseId = input.ResponseId,
                MessageId = FormattableString.Invariant($"message-{index}"),
            }))
        .ToAgentResponse();

    Console.WriteLine(JsonSerializer.Serialize(new
    {
        response.AgentId,
        response.ResponseId,
        Messages = response.Messages.Select(message => new
        {
            message.MessageId,
            Role = message.Role.Value,
            message.Text,
        }),
    }, jsonOptions));
}

#pragma warning disable CA1812 // These protocol types are instantiated by JsonSerializer.
internal sealed record Scenario(string AgentId, string ResponseId, InputMessage[] Messages);

internal sealed record InputMessage(string Role, string[] Chunks);
#pragma warning restore CA1812
