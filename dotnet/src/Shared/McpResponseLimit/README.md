# MCP Response Limit

HTTP message handler utilities that bound decoded response bodies and Server-Sent Events (SSE)
events before an MCP HTTP transport buffers or parses them.

Provides `McpResponseLimitHandler`, an internal `HttpMessageHandler` that wraps an inner
`HttpMessageHandler` pipeline and enforces:

- `maxResponseBodyBytes`: maximum decoded byte count for non-SSE HTTP responses (including error
  responses), rejecting oversized `Content-Length` headers immediately and aborting streaming reads
  at the first excess byte with `HttpRequestException`.
- `maxSseEventBytes`: maximum decoded byte count for an individual SSE event on a successful
  `text/event-stream` response, resetting at each empty line and aborting oversized events with
  `InvalidDataException`.

Place `McpResponseLimitHandler` as the outermost handler in the MCP `HttpClient` pipeline so it
measures decoded response data after any primary-handler decompression. Set
`disposeInnerHandler: true` when the wrapper owns its inner handler pipeline, or leave it `false`
when wrapping a factory-owned handler pipeline.

To use this in your project, add the following to your `.csproj` file:

```xml
<PropertyGroup>
  <InjectSharedMcpResponseLimit>true</InjectSharedMcpResponseLimit>
</PropertyGroup>
```

This also depends on the shared Throw class, so `InjectSharedThrow` must also be enabled:

```xml
<PropertyGroup>
  <InjectSharedThrow>true</InjectSharedThrow>
</PropertyGroup>
```
