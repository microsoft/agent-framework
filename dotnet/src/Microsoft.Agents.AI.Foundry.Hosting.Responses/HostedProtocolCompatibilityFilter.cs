// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Buffers;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.Logging;
using Microsoft.Shared.Diagnostics;
using OpenAI.Responses;

namespace Microsoft.Agents.AI.Foundry.Hosting;

/// <summary>
/// Rejects an unsupported hosted Responses protocol before the request enters AgentServer's
/// resilient task boundary.
/// </summary>
internal sealed partial class HostedProtocolCompatibilityFilter : IEndpointFilter
{
    private const string ErrorSourceHeaderName = "x-platform-error-source";
    private const string UpstreamErrorSource = "upstream";

    private readonly bool _isHosted;
    private readonly ILogger<HostedProtocolCompatibilityFilter> _logger;

    internal HostedProtocolCompatibilityFilter(
        IConfiguration configuration,
        ILogger<HostedProtocolCompatibilityFilter> logger)
    {
        _ = Throw.IfNull(configuration);
        this._logger = Throw.IfNull(logger);
        this._isHosted = !string.IsNullOrEmpty(
            configuration[ServiceCollectionExtensions.FoundryHostingEnvironmentKey]);
    }

    /// <inheritdoc/>
    public ValueTask<object?> InvokeAsync(
        EndpointFilterInvocationContext context,
        EndpointFilterDelegate next)
    {
        _ = Throw.IfNull(context);
        _ = Throw.IfNull(next);

        HttpRequest request = context.HttpContext.Request;
        if (!IsCreateResponseRequest(request))
        {
            return next(context);
        }

        string? callId = request.Headers.TryGetValue(HostedProtocolCompatibility.CallIdHeaderName, out var values)
            ? values.ToString()
            : null;
        var unsupportedProtocolError =
            HostedProtocolCompatibility.GetUnsupportedProtocolError(this._isHosted, callId);
        if (unsupportedProtocolError is null)
        {
            return next(context);
        }

        LogUnsupportedResponsesProtocol(this._logger);

        string responseJson = SerializeApiErrorResponse(unsupportedProtocolError.Error);
        context.HttpContext.Response.Headers[ErrorSourceHeaderName] = UpstreamErrorSource;
        return ValueTask.FromResult<object?>(
            Results.Text(
                responseJson,
                contentType: "application/json",
                contentEncoding: Encoding.UTF8,
                statusCode: unsupportedProtocolError.StatusCode));
    }

    private static string SerializeApiErrorResponse(ResponseError error)
    {
        var buffer = new ArrayBufferWriter<byte>();
        using (var writer = new Utf8JsonWriter(buffer))
        {
            writer.WriteStartObject();
            writer.WriteStartObject("error"u8);
            writer.WriteString("type"u8, "server_error"u8);
            writer.WriteString("code"u8, error.Code.ToString());
            writer.WriteString("message"u8, error.Message);
            writer.WriteEndObject();
            writer.WriteEndObject();
        }

        return Encoding.UTF8.GetString(buffer.WrittenSpan);
    }

    private static bool IsCreateResponseRequest(HttpRequest request)
        => HttpMethods.IsPost(request.Method) &&
            request.Path.Value?.EndsWith("/responses", StringComparison.OrdinalIgnoreCase) is true;

    [LoggerMessage(LogLevel.Error, "Hosted container served unsupported Responses protocol 1.0.0 (no x-agent-foundry-call-id header); this image requires protocol 2.0.0.", EventId = 0)]
    private static partial void LogUnsupportedResponsesProtocol(ILogger logger);
}
