// Copyright (c) Microsoft. All rights reserved.

using System.IO;
using System.IO.Compression;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Logging.Abstractions;

namespace Microsoft.Agents.AI.DevUI.UnitTests;

/// <summary>Tests the content negotiation used when serving the embedded DevUI.</summary>
public sealed class DevUIMiddlewareTests
{
    /// <summary>The DevUI serves the same document compressed only when the request accepts gzip.</summary>
    [Theory]
    [InlineData(null, false)]
    [InlineData("br, identity", false)]
    [InlineData("gzip;q=0, br", false)]
    [InlineData("gzip", true)]
    [InlineData("br, GZIP;q=0.5", true)]
    public async Task HandleRequestAsync_NegotiatesCompressionAndPreservesContentAsync(string? acceptEncoding, bool compress)
    {
        // Arrange
        DevUIMiddleware middleware = new(NullLogger<DevUIMiddleware>.Instance, "/devui");
        DefaultHttpContext baseline = new();
        DefaultHttpContext request = new();
        baseline.Request.Path = request.Request.Path = "/devui/";
        request.Request.Headers.AcceptEncoding = acceptEncoding;
        using MemoryStream plainBody = new();
        using MemoryStream servedBody = new();
        baseline.Response.Body = plainBody;
        request.Response.Body = servedBody;

        // Act
        await middleware.HandleRequestAsync(baseline);
        await middleware.HandleRequestAsync(request);

        // Assert
        Assert.Equal(StatusCodes.Status200OK, baseline.Response.StatusCode);
        Assert.Equal(StatusCodes.Status200OK, request.Response.StatusCode);
        Assert.NotEmpty(plainBody.ToArray());
        Assert.Equal(compress ? "gzip" : "", request.Response.Headers.ContentEncoding.ToString());
        Assert.Equal(servedBody.Length, request.Response.ContentLength);
        if (compress)
        {
            Assert.True(servedBody.Length < plainBody.Length, "Compressed HTML should be smaller than the original.");
            servedBody.Position = 0;
            using GZipStream gzip = new(servedBody, CompressionMode.Decompress);
            using MemoryStream decodedBody = new();
            await gzip.CopyToAsync(decodedBody);
            Assert.Equal(plainBody.ToArray(), decodedBody.ToArray());
        }
        else
        {
            Assert.Equal(plainBody.ToArray(), servedBody.ToArray());
        }
    }
}
