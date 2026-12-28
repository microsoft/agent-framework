// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Runtime.CompilerServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Extensions.AI;

#pragma warning disable OPENAI001, MEAI001, MAAI001, SCME0001

namespace Microsoft.Agents.AI.Foundry.UnitTests;

/// <summary>
/// Unit tests for <see cref="ServedModelPolicy"/>: the SCM pipeline policy that reads the
/// <c>x-ms-served-model</c> response header and writes it into the active
/// <see cref="ServedModelScope"/> box.
/// </summary>
/// <remarks>
/// Tests drive the policy through a real OpenAI ResponsesClient SCM pipeline against a mock
/// HTTP handler so the policy executes in its production configuration.
/// </remarks>
public sealed class ServedModelPolicyTests
{
    [Fact]
    public void Instance_IsSingleton()
    {
        Assert.Same(ServedModelPolicy.Instance, ServedModelPolicy.Instance);
    }

    [Fact]
    public async Task ProcessAsync_HeaderPresent_SetsModelIdOnResponseAsync()
    {
        // Arrange
        using var handler = new ServedModelTestHelpers.ServedModelHandler(ServedModelTestHelpers.MinimalResponseJson(), servedModel: "gpt-5-nano-2025-08-07");
        IChatClient chatClient = ServedModelTestHelpers.CreateChatClientWithPolicy(handler);

        // Act
        var response = await chatClient.GetResponseAsync("hi");

        // Assert
        Assert.Equal("gpt-5-nano-2025-08-07", response.ModelId);
    }

    [Fact]
    public async Task ProcessAsync_HeaderAbsent_PreservesModelIdFromBodyAsync()
    {
        // Arrange
        using var handler = new ServedModelTestHelpers.ServedModelHandler(ServedModelTestHelpers.MinimalResponseJson(), servedModel: null);
        IChatClient chatClient = ServedModelTestHelpers.CreateChatClientWithPolicy(handler);

        // Act
        var response = await chatClient.GetResponseAsync("hi");

        // Assert: ModelId is the deployment alias from the JSON body ("fake").
        Assert.Equal("fake", response.ModelId);
    }

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public async Task ProcessAsync_EmptyOrWhitespaceHeader_PreservesModelIdFromBodyAsync(string headerValue)
    {
        // Arrange
        using var handler = new ServedModelTestHelpers.ServedModelHandler(ServedModelTestHelpers.MinimalResponseJson(), servedModel: headerValue);
        IChatClient chatClient = ServedModelTestHelpers.CreateChatClientWithPolicy(handler);

        // Act
        var response = await chatClient.GetResponseAsync("hi");

        // Assert: empty/whitespace header is rejected by the policy, ModelId stays as "fake".
        Assert.Equal("fake", response.ModelId);
    }

    [Fact]
    public async Task ProcessAsync_HeaderWithSurroundingWhitespace_TrimsValueAsync()
    {
        // Arrange
        using var handler = new ServedModelTestHelpers.ServedModelHandler(ServedModelTestHelpers.MinimalResponseJson(), servedModel: "  gpt-5-nano-2025-08-07  ");
        IChatClient chatClient = ServedModelTestHelpers.CreateChatClientWithPolicy(handler);

        // Act
        var response = await chatClient.GetResponseAsync("hi");

        // Assert
        Assert.Equal("gpt-5-nano-2025-08-07", response.ModelId);
    }

    [Fact]
    public async Task GetStreamingResponseAsync_PreservesServedModelScopeAcrossYieldsAndConsumerScopeChangesAsync()
    {
        // Arrange
        var stream = new ChunkedProbingSseStream(
        [
            "event: response.created\n" +
            "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_s1\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"in_progress\",\"model\":\"fake\",\"output\":[]}}\n\n" +
            "event: response.output_item.added\n" +
            "data: {\"type\":\"response.output_item.added\",\"output_index\":0,\"item\":{\"id\":\"msg_1\",\"type\":\"message\",\"status\":\"in_progress\",\"role\":\"assistant\",\"content\":[]}}\n\n" +
            "event: response.content_part.added\n" +
            "data: {\"type\":\"response.content_part.added\",\"item_id\":\"msg_1\",\"output_index\":0,\"content_index\":0,\"part\":{\"type\":\"output_text\",\"text\":\"\",\"annotations\":[]}}\n\n" +
            "event: response.output_text.delta\n" +
            "data: {\"type\":\"response.output_text.delta\",\"item_id\":\"msg_1\",\"output_index\":0,\"content_index\":0,\"delta\":\"hello\"}\n\n",
            "event: response.output_text.delta\n" +
            "data: {\"type\":\"response.output_text.delta\",\"item_id\":\"msg_1\",\"output_index\":0,\"content_index\":0,\"delta\":\" world\"}\n\n" +
            "event: response.output_item.done\n" +
            "data: {\"type\":\"response.output_item.done\",\"output_index\":0,\"item\":{\"id\":\"msg_1\",\"type\":\"message\",\"status\":\"completed\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hello world\",\"annotations\":[]}]}}\n\n" +
            "event: response.completed\n" +
            "data: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_s1\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"completed\",\"model\":\"fake\",\"output\":[{\"id\":\"msg_1\",\"type\":\"message\",\"status\":\"completed\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hello world\",\"annotations\":[]}]}],\"usage\":{\"input_tokens\":1,\"output_tokens\":2,\"total_tokens\":3}}}\n\n",
        ]);
        using var handler = new StreamingServedModelHandler(stream, servedModel: "gpt-5-served-2026");
        IChatClient chatClient = ServedModelTestHelpers.CreateChatClientWithPolicy(handler);
        var consumerBox = new StrongBox<string?>("consumer-model");
        StrongBox<string?>? originalScope = ServedModelScope.Current;
        var observedModelIds = new List<string?>();
        int yielded = 0;

        try
        {
            // Act
            await foreach (ChatResponseUpdate update in chatClient.GetStreamingResponseAsync("hi"))
            {
                observedModelIds.Add(update.ModelId);
                yielded++;
                if (yielded == 1)
                {
                    // Mutate consumer ExecutionContext between yields; subsequent MoveNextAsync
                    // calls must still run under FoundryChatClient's own ServedModelScope box.
                    ServedModelScope.Current = consumerBox;
                }
                else
                {
                    Assert.Same(consumerBox, ServedModelScope.Current);
                }
            }

            // Assert
            Assert.True(observedModelIds.Count >= 2);
            Assert.All(observedModelIds, static modelId => Assert.Equal("gpt-5-served-2026", modelId));
            Assert.True(stream.ReadScopes.Count >= 2);
            Assert.All(stream.ReadScopes, scope =>
            {
                Assert.NotNull(scope);
                Assert.NotSame(consumerBox, scope);
                Assert.Equal("gpt-5-served-2026", scope!.Value);
            });
            Assert.Same(consumerBox, ServedModelScope.Current);
            Assert.Equal("consumer-model", consumerBox.Value);
        }
        finally
        {
            ServedModelScope.Current = originalScope;
        }
    }

    [Fact]
    public async Task GetStreamingResponseAsync_EarlyConsumerBreak_DisposesUnderStreamScopeWithoutClobberingConsumerScopeAsync()
    {
        // Arrange
        var stream = new ChunkedProbingSseStream(
        [
            "event: response.created\n" +
            "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_s2\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"in_progress\",\"model\":\"fake\",\"output\":[]}}\n\n" +
            "event: response.output_text.delta\n" +
            "data: {\"type\":\"response.output_text.delta\",\"item_id\":\"msg_1\",\"output_index\":0,\"content_index\":0,\"delta\":\"hello\"}\n\n",
            "event: response.completed\n" +
            "data: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_s2\",\"object\":\"response\",\"created_at\":1700000000,\"status\":\"completed\",\"model\":\"fake\",\"output\":[]}}\n\n",
        ]);
        using var handler = new StreamingServedModelHandler(stream, servedModel: "gpt-5-served-early");
        IChatClient chatClient = ServedModelTestHelpers.CreateChatClientWithPolicy(handler);
        var initialConsumerBox = new StrongBox<string?>("initial-consumer");
        var updatedConsumerBox = new StrongBox<string?>("updated-consumer");
        StrongBox<string?>? originalScope = ServedModelScope.Current;

        try
        {
            ServedModelScope.Current = initialConsumerBox;

            // Act
            await foreach (ChatResponseUpdate update in chatClient.GetStreamingResponseAsync("hi"))
            {
                Assert.Equal("gpt-5-served-early", update.ModelId);
                Assert.Same(initialConsumerBox, ServedModelScope.Current);
                // Switch consumer scope right before early break so disposal must neither observe
                // updatedConsumerBox nor clobber it back to initialConsumerBox.
                ServedModelScope.Current = updatedConsumerBox;
                break;
            }

            // Assert
            Assert.NotNull(stream.DisposedScope);
            Assert.NotSame(initialConsumerBox, stream.DisposedScope);
            Assert.NotSame(updatedConsumerBox, stream.DisposedScope);
            Assert.Equal("gpt-5-served-early", stream.DisposedScope!.Value);
            Assert.Same(updatedConsumerBox, ServedModelScope.Current);
            Assert.Equal("updated-consumer", updatedConsumerBox.Value);
        }
        finally
        {
            ServedModelScope.Current = originalScope;
        }
    }

    private sealed class StreamingServedModelHandler(Stream contentStream, string servedModel) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            var response = new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StreamContent(contentStream),
                RequestMessage = request,
            };
            response.Content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("text/event-stream");
            response.Headers.Add(ServedModelPolicy.ServedModelHeader, servedModel);
            return Task.FromResult(response);
        }
    }

    private sealed class ChunkedProbingSseStream : Stream
    {
        private readonly byte[][] _chunks;
        private int _chunkIndex;
        private int _offset;

        public ChunkedProbingSseStream(string[] sseChunks)
        {
            this._chunks = new byte[sseChunks.Length][];
            for (int i = 0; i < sseChunks.Length; i++)
            {
                this._chunks[i] = Encoding.UTF8.GetBytes(sseChunks[i]);
            }
        }

        public List<StrongBox<string?>?> ReadScopes { get; } = [];

        public StrongBox<string?>? DisposedScope { get; private set; }

        public override bool CanRead => true;

        public override bool CanSeek => false;

        public override bool CanWrite => false;

        public override long Length => throw new NotSupportedException();

        public override long Position
        {
            get => throw new NotSupportedException();
            set => throw new NotSupportedException();
        }

        public override void Flush()
        {
        }

        public override int Read(byte[] buffer, int offset, int count)
        {
            this.ReadScopes.Add(ServedModelScope.Current);
            if (this._chunkIndex >= this._chunks.Length)
            {
                return 0;
            }

            byte[] current = this._chunks[this._chunkIndex];
            int remaining = current.Length - this._offset;
            int toCopy = Math.Min(count, remaining);
            Buffer.BlockCopy(current, this._offset, buffer, offset, toCopy);
            this._offset += toCopy;
            if (this._offset >= current.Length)
            {
                this._chunkIndex++;
                this._offset = 0;
            }

            return toCopy;
        }

        public override async Task<int> ReadAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken)
        {
            await Task.Yield();
            return this.Read(buffer, offset, count);
        }

#if NET
        public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            await Task.Yield();
            this.ReadScopes.Add(ServedModelScope.Current);
            if (this._chunkIndex >= this._chunks.Length)
            {
                return 0;
            }

            byte[] current = this._chunks[this._chunkIndex];
            int remaining = current.Length - this._offset;
            int toCopy = Math.Min(buffer.Length, remaining);
            current.AsSpan(this._offset, toCopy).CopyTo(buffer.Span);
            this._offset += toCopy;
            if (this._offset >= current.Length)
            {
                this._chunkIndex++;
                this._offset = 0;
            }

            return toCopy;
        }

        public override ValueTask DisposeAsync()
        {
            this.DisposedScope ??= ServedModelScope.Current;
            return base.DisposeAsync();
        }
#endif

        protected override void Dispose(bool disposing)
        {
            this.DisposedScope ??= ServedModelScope.Current;
            base.Dispose(disposing);
        }

        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();

        public override void SetLength(long value) => throw new NotSupportedException();

        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }
}
