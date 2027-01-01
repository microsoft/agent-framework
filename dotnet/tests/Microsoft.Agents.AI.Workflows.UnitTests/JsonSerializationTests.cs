// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Linq.Expressions;
using System.Text.Json;
using System.Text.Json.Serialization.Metadata;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Agents.AI.Workflows.Checkpointing;
using Microsoft.Agents.AI.Workflows.Execution;
using Microsoft.Agents.AI.Workflows.Specialized;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.Workflows.UnitTests;

public class JsonSerializationTests
{
    /// <summary>Checkpoint payloads supplied as objects can be restored using their runtime type.</summary>
    [Fact]
    public void JsonMarshaller_RuntimeTypeRoundTripsRegisteredCheckpointPayload()
    {
        // Arrange
        JsonMarshaller marshaller = new(TestCustomSerializedJsonOptions);
        object payload = new TestJsonSerializable { Id = 17, Name = "checkpoint" };
        Type type = typeof(TestJsonSerializable);

        // Act
        JsonElement element = marshaller.Marshal(payload, type);
        object restored = marshaller.Marshal(type, element);

        // Assert
        Assert.Equal(payload, Assert.IsType<TestJsonSerializable>(restored));
    }

    /// <summary>A null stored payload is not treated as a restored checkpoint value.</summary>
    [Fact]
    public void JsonMarshaller_RejectsNullCheckpointPayloadForEitherReadPath()
    {
        // Arrange
        JsonMarshaller marshaller = new(TestCustomSerializedJsonOptions);
        using JsonDocument document = JsonDocument.Parse("null");

        // Act
        var typed = Assert.Throws<InvalidOperationException>(() => marshaller.Marshal<TestJsonSerializable>(document.RootElement));
        var runtime = Assert.Throws<InvalidOperationException>(() => marshaller.Marshal(typeof(TestJsonSerializable), document.RootElement));

        // Assert
        Assert.Contains(nameof(TestJsonSerializable), typed.Message, StringComparison.Ordinal);
        Assert.Equal(typed.Message, runtime.Message);
    }

    /// <summary>Checkpoint property names keep escaped delimiters distinct from scope and key separators.</summary>
    [Fact]
    public void JsonMarshaller_RoundTripsNamedScopeKeyContainingDelimiters()
    {
        // Arrange
        ScopeKey scoped = new("reader|writer", "batch|one", "draft|final");
        Dictionary<ScopeKey, PortableValue> state = new()
        {
            [scoped] = new("scoped copy"),
        };
        JsonMarshaller marshaller = new();

        // Act
        JsonElement element = marshaller.Marshal(state);
        var restored = marshaller.Marshal<Dictionary<ScopeKey, PortableValue>>(element);

        // Assert
        Assert.Single(restored);
        Assert.Equal("scoped copy", Assert.Contains(scoped, restored).As<string>());
    }

    /// <summary>Corrupt checkpoint state fails with the offending serialized key.</summary>
    [Fact]
    public void JsonMarshaller_ReportsInvalidStateDictionaryKey()
    {
        // Arrange
        JsonMarshaller marshaller = new();
        using JsonDocument document = JsonDocument.Parse("""{"unstructured-key":null}""");

        // Act
        var error = Assert.Throws<JsonException>(() => marshaller.Marshal<Dictionary<ScopeKey, PortableValue>>(document.RootElement));

        // Assert
        Assert.Contains("Invalid ScopeKey property name format", error.Message, StringComparison.Ordinal);
        Assert.Contains("unstructured-key", error.Message, StringComparison.Ordinal);
    }

    private static JsonSerializerOptions TestCustomSerializedJsonOptions
    {
        get
        {
            JsonSerializerOptions options = new(TestJsonContext.Default.Options);
            options.MakeReadOnly();

            return options;
        }
    }

    private static int s_nextEdgeId;

    private static EdgeId TakeEdgeId() => new(Interlocked.Increment(ref s_nextEdgeId));

    internal static T RunJsonRoundtrip<T>(T value, JsonSerializerOptions? externalOptions = null, Expression<Func<T, bool>>? predicate = null)
    {
        JsonMarshaller marshaller = new(externalOptions);

        JsonElement element = marshaller.Marshal(value);
        T deserialized = marshaller.Marshal<T>(element);

        if (deserialized is not null)
        {
            if (predicate is not null)
            {
                AssertMatches(deserialized, predicate);
            }

            return deserialized;
        }

        Debug.Fail($"Could not roundtrip type '{typeof(T).Name}'. JSON = '{element}'.");
        throw new NotSupportedException($"Could not roundtrip type '{typeof(T).Name}'.");
    }

    private static void AssertMatches<T>(T actual, Expression<Func<T, bool>> predicate)
        => Assert.True(predicate.Compile()(actual));

    private static void AssertMessageEqual(object expected, object actual)
    {
        object? normalizedActual = actual is PortableValue portableValue && expected is not PortableValue
            ? portableValue.AsType(expected.GetType())
            : actual;

        Assert.Equivalent(expected, normalizedActual);
    }

    [Fact]
    public void Test_EdgeConnection_JsonRoundtrip()
    {
        EdgeConnection connection = new(["Source1", "Source2"], ["Sink1", "Sink2"]);
        RunJsonRoundtrip(connection, predicate: connection.CreateValidator());
    }

    [Fact]
    public void Test_TypeId_JsonRoundtrip()
    {
        TypeId type = new(typeof(Type));
        RunJsonRoundtrip(type, predicate: CreateValidator());

        Expression<Func<TypeId, bool>> CreateValidator()
        {
            return deserialized => deserialized.AssemblyName == type.AssemblyName &&
                                   deserialized.TypeName == type.TypeName &&
                                   deserialized.IsMatch<Type>();
        }
    }

    [Fact]
    public void Test_ExecutorInfo_JsonRoundtrip()
    {
        ExecutorInfo executorInfo = new(new(typeof(ForwardMessageExecutor<string>)), "ForwardString");
        RunJsonRoundtrip(executorInfo, predicate: CreateValidator());

        Expression<Func<ExecutorInfo, bool>> CreateValidator()
        {
            return deserialized => deserialized.ExecutorId == executorInfo.ExecutorId &&
                                   // Rely on the TypeId test to probe TypeId serialization - just validate that we got a functional TypeId
                                   deserialized.ExecutorType.IsMatch<ForwardMessageExecutor<string>>();
        }
    }

    private static RequestPort TestPort => RequestPort.Create<string, int>("StringToInt");
    private static RequestPortInfo TestPortInfo => TestPort.ToPortInfo();

    [Fact]
    public void Test_RequestPortInfo_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestPortInfo, predicate: TestPort.CreatePortInfoValidator());
    }

    private static DirectEdgeInfo TestDirectEdgeInfo_NoCondition => new(new("SourceExecutor", "TargetExecutor", TakeEdgeId(), condition: null));
    private static DirectEdgeInfo TestDirectEdgeInfo_Condition => new(new("SourceExecutor", "TargetExecutor", TakeEdgeId(), condition: msg => msg is not null));

    [Fact]
    public void Test_DirectEdgeInfo_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestDirectEdgeInfo_NoCondition, predicate: TestDirectEdgeInfo_NoCondition.CreateValidator());
        RunJsonRoundtrip(TestDirectEdgeInfo_Condition, predicate: TestDirectEdgeInfo_Condition.CreateValidator());
    }

    private static FanOutEdgeInfo TestFanOutEdgeInfo_NoAssigner => new(new("SourceExecutor", ["TargetExecutor1", "TargetExecutor2"], TakeEdgeId(), assigner: null));
    private static FanOutEdgeInfo TestFanOutEdgeInfo_Assigner => new(new("SourceExecutor", ["TargetExecutor1", "TargetExecutor2"], TakeEdgeId(), assigner: (msg, count) => []));

    [Fact]
    public void Test_FanOutEdgeInfo_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestFanOutEdgeInfo_NoAssigner, predicate: TestFanOutEdgeInfo_NoAssigner.CreateValidator());
        RunJsonRoundtrip(TestFanOutEdgeInfo_Assigner, predicate: TestFanOutEdgeInfo_Assigner.CreateValidator());
    }

    private static FanInEdgeData TestFanInEdgeData => new(["SourceExecutor1", "SourceExecutor2"], "TargetExecutor", TakeEdgeId(), null);
    private static FanInEdgeInfo TestFanInEdgeInfo => new(TestFanInEdgeData);

    [Fact]
    public void Test_FanInEdgeInfo_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestFanInEdgeInfo, predicate: TestFanInEdgeInfo.CreateValidator());
    }

    private static EdgeInfo TestEdgeInfo_DirectNoCondition { get; } = TestDirectEdgeInfo_NoCondition;
    private static EdgeInfo TestEdgeInfo_DirectCondition { get; } = TestDirectEdgeInfo_Condition;
    private static EdgeInfo TestEdgeInfo_FanOutNoAssigner { get; } = TestFanOutEdgeInfo_NoAssigner;
    private static EdgeInfo TestEdgeInfo_FanOutAssigner { get; } = TestFanOutEdgeInfo_Assigner;
    private static EdgeInfo TestEdgeInfo_FanIn { get; } = TestFanInEdgeInfo;

    [Fact]
    public void Test_EdgeInfoPolymorphism_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestEdgeInfo_DirectNoCondition, predicate: TestEdgeInfo_DirectNoCondition.CreatePolyValidator());
        RunJsonRoundtrip(TestEdgeInfo_DirectCondition, predicate: TestEdgeInfo_DirectCondition.CreatePolyValidator());
        RunJsonRoundtrip(TestEdgeInfo_FanOutNoAssigner, predicate: TestEdgeInfo_FanOutNoAssigner.CreatePolyValidator());
        RunJsonRoundtrip(TestEdgeInfo_FanOutAssigner, predicate: TestEdgeInfo_FanOutAssigner.CreatePolyValidator());
        RunJsonRoundtrip(TestEdgeInfo_FanIn, predicate: TestEdgeInfo_FanIn.CreatePolyValidator());
    }

    private const string ForwardStringId = nameof(s_forwardString);
    private const string ForwardIntId = nameof(s_forwardInt);

    private static readonly ExecutorIdentity s_forwardString = new() { Id = ForwardStringId };
    private static readonly ExecutorIdentity s_forwardInt = new() { Id = ForwardIntId };

    private const string IntToStringId = nameof(IntToString);
    private const string StringToIntId = nameof(StringToInt);

    private static RequestPortInfo IntToString => RequestPort.Create<int, string>(IntToStringId).ToPortInfo();
    private static RequestPortInfo StringToInt => RequestPort.Create<string, int>(StringToIntId).ToPortInfo();

    private static Workflow CreateTestWorkflow()
    {
        ForwardMessageExecutor<string> forwardString = new(ForwardStringId);
        ForwardMessageExecutor<int> forwardInt = new(ForwardIntId);

        RequestPort stringToInt = RequestPort.Create<string, int>(StringToIntId);
        RequestPort intToString = RequestPort.Create<int, string>(IntToStringId);

        WorkflowBuilder builder = new(forwardString);
        builder.AddEdge(forwardString, stringToInt)
               .AddEdge(stringToInt, forwardInt)
               .AddEdge(forwardInt, intToString)
               .AddEdge(intToString, StreamingAggregators.Last<int>().BindAsExecutor("Aggregate"));

        return builder.Build();
    }

    internal static WorkflowInfo CreateTestWorkflowInfo()
    {
        Workflow testWorkflow = CreateTestWorkflow();
        return testWorkflow.ToWorkflowInfo();
    }

    private static void ValidateWorkflowInfo(WorkflowInfo actual, WorkflowInfo prototype)
    {
        ValidateExecutorDictionary(prototype.Executors, prototype.Edges, actual.Executors, actual.Edges);
        ValidateRequestPorts(prototype.RequestPorts, actual.RequestPorts);

        AssertMatches(actual.InputType!, prototype.InputType.CreateValidator());
        Assert.Equal(prototype.StartExecutorId, actual.StartExecutorId);

        Assert.Equal(prototype.OutputExecutorIds.Count, actual.OutputExecutorIds.Count);
        foreach (KeyValuePair<string, HashSet<OutputTag>> kvp in prototype.OutputExecutorIds)
        {
            HashSet<OutputTag> actualTags = Assert.Contains(kvp.Key, actual.OutputExecutorIds);
            Assert.Equivalent(kvp.Value, actualTags);
        }

        void ValidateExecutorDictionary(Dictionary<string, ExecutorInfo> expected,
                                        Dictionary<string, List<EdgeInfo>> expectedEdges,
                                        Dictionary<string, ExecutorInfo> actual,
                                        Dictionary<string, List<EdgeInfo>> actualEdges)
        {
            Assert.Equal(expected.Count, actual.Count);
            Assert.Equal(expectedEdges.Count, actualEdges.Count);

            foreach (string key in expected.Keys)
            {
                Assert.Contains(key, actual);

                ExecutorInfo actualValue = actual[key];
                ExecutorInfo expectedValue = expected[key];

                AssertMatches(actualValue, expectedValue.CreateValidator());

                if (expectedEdges.TryGetValue(key, out List<EdgeInfo>? expectedEdgeList))
                {
                    List<EdgeInfo> actualEdgeList = Assert.Contains(key, actualEdges);
                    ValidateExecutorEdges(expectedEdgeList, actualEdgeList);
                }
            }
        }

        void ValidateExecutorEdges(List<EdgeInfo> expected, List<EdgeInfo> actual)
        {
            Assert.Equal(expected.Count, actual.Count);
            foreach (EdgeInfo expectedEdge in expected)
            {
                Assert.Single(actual);
            }
        }

        void ValidateRequestPorts(HashSet<RequestPortInfo> expected, HashSet<RequestPortInfo> actual)
        {
            Assert.Equal(expected.Count, actual.Count);
            Assert.All(expected, item => Assert.Contains(item, actual));
        }
    }

    [Fact]
    public async Task Test_WorkflowInfo_JsonRoundtripAsync()
    {
        WorkflowInfo prototype = CreateTestWorkflowInfo();

        JsonMarshaller marshaller = new();

        JsonElement jsonElement = marshaller.Marshal(prototype);
        WorkflowInfo deserialized = marshaller.Marshal<WorkflowInfo>(jsonElement);

        ValidateWorkflowInfo(deserialized, prototype);
    }

    private static ExecutorIdentity TestIdentity => new() { Id = "Executor1" };

    [Fact]
    public void Test_ExecutorIdentity_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestIdentity, predicate: TestIdentity.CreateValidator());
        RunJsonRoundtrip(ExecutorIdentity.None, predicate: ExecutorIdentity.None.CreateValidator());
    }

    private static ScopeId TestScopeId_Private => new("Executor1", null);
    private static ScopeId TestScopeId_Public => new("Executor1", "Scope1");

    [Fact]
    public void Test_ScopeId_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestScopeId_Private, predicate: TestScopeId_Private.CreateValidator());
        RunJsonRoundtrip(TestScopeId_Public, predicate: TestScopeId_Public.CreateValidator());
    }

    private static ScopeKey TestScopeKey_Private => new(TestScopeId_Private, "Key1");
    private static ScopeKey TestScopeKey_Public => new(TestScopeId_Public, "Key1");

    [Fact]
    public void Test_ScopeKey_JsonRoundtrip()
    {
        RunJsonRoundtrip(TestScopeKey_Private, predicate: TestScopeKey_Private.CreateValidator());
        RunJsonRoundtrip(TestScopeKey_Public, predicate: TestScopeKey_Public.CreateValidator());
    }

    private static ExternalRequest TestExternalRequest => ExternalRequest.Create(TestPort, "Request1", "TestData");

    [Fact]
    public void SanityCheck_JsonTypeInfo()
    {
        JsonTypeInfo? info = WorkflowsJsonUtilities.JsonContext.Default.GetTypeInfo(typeof(string));
        Assert.NotNull(info);
    }

    [Fact]
    public void Test_PortableValue_JsonRoundtrip_BuiltInType()
    {
        PortableValue value = new("TestString");
        PortableValue result = RunJsonRoundtrip(value);

        Assert.Equivalent(value, result);

        // Also validate that we can extract the value as the correct type
        string? extracted = result.As<string>();

        Assert.Equal("TestString", extracted);

        // And that we can't extract it as an incorrect type
        Assert.False(result.Is<int>());
    }

    [Fact]
    public void Test_PortableValue_JsonRoundTrip_InternalType()
    {
        ChatMessage message = new(ChatRole.User, "Hello, world!");

        PortableValue value = new(message);
        PortableValue result = RunJsonRoundtrip(value);

        Assert.Equivalent(value, result);

        // Also validate that we can extract the value as the correct type
        ChatMessage? chatMessage = result.As<ChatMessage>();

        Assert.NotNull(chatMessage);
        Assert.Equal(ChatRole.User, chatMessage.Role);
        Assert.Equal("Hello, world!", chatMessage.Text);

        // And that we can't extract it as an incorrect type
        Assert.False(result.Is<int>());
    }

    [Fact]
    public void Test_PortableValue_JsonRoundTrip_CustomType()
    {
        TestJsonSerializable test = new() { Id = 42, Name = "Test" };

        PortableValue value = new(test);
        PortableValue result = RunJsonRoundtrip(value, TestCustomSerializedJsonOptions);

        Assert.Equivalent(value, result);

        // Also validate that we can extract the value as the correct type
        TestJsonSerializable? extracted = result.As<TestJsonSerializable>();

        Assert.NotNull(extracted);
        Assert.Equal(42, extracted.Id);
        Assert.Equal("Test", extracted.Name);

        // And that we can't extract it as an incorrect type
        Assert.False(result.Is<int>());
    }

    /// <summary>Checkpoint state can be saved again by a host that cannot deserialize its custom payload.</summary>
    [Fact]
    public void PortableValue_PreservesOpaquePayloadWhenResavedWithoutTypeMetadata()
    {
        // Arrange
        JsonMarshaller typedMarshaller = new(TestCustomSerializedJsonOptions);
        JsonMarshaller untypedMarshaller = new();
        TestJsonSerializable payload = new() { Id = 42, Name = "inventory" };
        JsonElement original = typedMarshaller.Marshal(new PortableValue(payload));

        // Act
        PortableValue opaque = untypedMarshaller.Marshal<PortableValue>(original);
        JsonElement resaved = untypedMarshaller.Marshal(opaque);
        PortableValue restored = typedMarshaller.Marshal<PortableValue>(resaved);

        // Assert
        Assert.False(opaque.IsDeserialized);
        Assert.True(JsonElement.DeepEquals(original, resaved));
        Assert.Equal(payload, restored.As<TestJsonSerializable>());
    }

    /// <summary>Independently restored checkpoint values compare by payload before either is materialized.</summary>
    [Theory]
    [InlineData("draft", true)]
    [InlineData("published", false)]
    public void PortableValue_ComparesIndependentlyRestoredPayloads(string secondName, bool expectedEqual)
    {
        // Arrange
        JsonMarshaller marshaller = new(TestCustomSerializedJsonOptions);
        PortableValue first = Restore("draft");
        PortableValue second = Restore(secondName);

        // Act
        bool equal = first == second;

        // Assert
        Assert.Equal(expectedEqual, equal);
        Assert.True(first.IsDelayedDeserialization);
        Assert.True(second.IsDelayedDeserialization);

        PortableValue Restore(string name)
        {
            JsonElement stored = marshaller.Marshal(new PortableValue(new TestJsonSerializable { Id = 17, Name = name }));
            return marshaller.Marshal<PortableValue>(stored);
        }
    }

    private static void ValidateExternalRequest(ExternalRequest actual, ExternalRequest expected)
    {
        bool isIdEqual = actual.RequestId == expected.RequestId;
        bool isPortEqual = actual.PortInfo == expected.PortInfo;
        bool isDataEqual = actual.Data == expected.Data;

        Assert.True(isIdEqual);
        Assert.True(isPortEqual);
        Assert.True(isDataEqual);
    }

    [Fact]
    public void Test_ExternalRequest_JsonRoundtrip()
    {
        ExternalRequest result = RunJsonRoundtrip(TestExternalRequest);
        ValidateExternalRequest(result, TestExternalRequest);
    }

    private static ExternalResponse TestExternalResponse => TestExternalRequest.CreateResponse(123);

    [Fact]
    public void Test_ExternalResponse_JsonRoundtrip()
    {
        ExternalResponse result = RunJsonRoundtrip(TestExternalResponse);

        bool isIdEqual = result.RequestId == TestExternalResponse.RequestId;
        bool isPortEqual = result.PortInfo == TestExternalResponse.PortInfo;
        bool isDataEqual = result.Data == TestExternalResponse.Data;

        Assert.True(isIdEqual);
        Assert.True(isPortEqual);
        Assert.True(isDataEqual);
    }

    [Fact]
    public void Test_PortableMessageEnvelope_JsonRoundtrip_BuiltInType()
    {
        const string Message = "TestMessage";

        MessageEnvelope envelope = new(Message, "Source1", new TypeId(typeof(object)), targetId: "Target1");
        PortableMessageEnvelope value = new(envelope);
        PortableMessageEnvelope result = RunJsonRoundtrip(value);

        bool isTypeEqual = result.MessageType == value.MessageType;
        bool isTargetEqual = result.TargetId == value.TargetId;
        bool isMessageEqual = result.Message == value.Message;

        Assert.True(isTypeEqual);
        Assert.True(isTargetEqual);
        Assert.True(isMessageEqual);

        MessageEnvelope reconstructed = result.ToMessageEnvelope();

        Assert.Equal(envelope.MessageType, reconstructed.MessageType);
        Assert.Equal(envelope.TargetId, reconstructed.TargetId);
        AssertMessageEqual(envelope.Message, reconstructed.Message);
    }

    [Fact]
    public void Test_PortableMessageEnvelope_JsonRoundtrip_InternalType()
    {
        ChatMessage message = new(ChatRole.User, "Hello, world!");

        MessageEnvelope envelope = new(message, "Source1", new TypeId(typeof(object)), targetId: "Target1");
        PortableMessageEnvelope value = new(envelope);
        PortableMessageEnvelope result = RunJsonRoundtrip(value);

        bool isTypeEqual = result.MessageType == value.MessageType;
        bool isTargetEqual = result.TargetId == value.TargetId;
        bool isMessageEqual = result.Message == value.Message;

        Assert.True(isTypeEqual);
        Assert.True(isTargetEqual);
        Assert.True(isMessageEqual);

        MessageEnvelope reconstructed = result.ToMessageEnvelope();

        Assert.Equal(envelope.MessageType, reconstructed.MessageType);
        Assert.Equal(envelope.TargetId, reconstructed.TargetId);

        // Unfortunately, ChatMessage does not contain an "equality" comparer, so we need to explicitly pull it out
        // Simulate what PortableValue does in .Equals()
        Type expectedType = envelope.Message.GetType();
        object? maybeReconstructedMessage = ((PortableValue)reconstructed.Message)!.AsType(expectedType);
        ChatMessage reconstructedMessage = Assert.IsType<ChatMessage>(maybeReconstructedMessage);
        AssertMatches(reconstructedMessage, message.CreateValidatorCheckingText());
    }

    [Fact]
    public void Test_PortableMessageEnvelope_JsonRoundtrip_AIAgentHostResponse()
    {
        AIAgentHostResponse message = new(
            "Source1",
            new AgentResponse(new ChatMessage(ChatRole.Assistant, "Hello from agent"))
            {
                FinishReason = ChatFinishReason.Length,
                ResponseId = "response-id",
                Usage = new UsageDetails { InputTokenCount = 10, OutputTokenCount = 2, TotalTokenCount = 12 },
            },
            [new ChatMessage(ChatRole.User, "Hello"), new ChatMessage(ChatRole.Assistant, "Hello from agent")],
            [new ChatMessage(ChatRole.Assistant, "Hello from agent")]);

        MessageEnvelope envelope = new(message, "Source1", new TypeId(typeof(AIAgentHostResponse)), targetId: "Target1");
        PortableMessageEnvelope value = new(envelope);
        PortableMessageEnvelope result = RunJsonRoundtrip(value);

        MessageEnvelope reconstructed = result.ToMessageEnvelope();
        AIAgentHostResponse? reconstructedMessage = ((PortableValue)reconstructed.Message).As<AIAgentHostResponse>();

        Assert.NotNull(reconstructedMessage);
        Assert.Equal(message.ExecutorId, reconstructedMessage.ExecutorId);
        Assert.Equal(message.AgentResponse.Text, reconstructedMessage.AgentResponse.Text);
        Assert.Equal(message.AgentResponse.FinishReason, reconstructedMessage.AgentResponse.FinishReason);
        Assert.Equal(message.AgentResponse.ResponseId, reconstructedMessage.AgentResponse.ResponseId);
        Assert.Equal(message.AgentResponse.Usage?.TotalTokenCount, reconstructedMessage.AgentResponse.Usage?.TotalTokenCount);
        Assert.Equal(message.CurrentTurnMessages.Select(m => m.Text), reconstructedMessage.CurrentTurnMessages.Select(m => m.Text));
        Assert.Equal(message.ForwardableMessages.Select(m => m.Text), reconstructedMessage.ForwardableMessages.Select(m => m.Text));
    }

    [Fact]
    public void Test_PortableMessageEnvelope_JsonRoundtrip_CustomType()
    {
        TestJsonSerializable message = new() { Id = 42, Name = "Test" };

        MessageEnvelope envelope = new(message, "Source1", new TypeId(typeof(object)), targetId: "Target1");
        PortableMessageEnvelope value = new(envelope);
        PortableMessageEnvelope result = RunJsonRoundtrip(value, TestCustomSerializedJsonOptions);

        bool isTypeEqual = result.MessageType == value.MessageType;
        bool isTargetEqual = result.TargetId == value.TargetId;
        bool isMessageEqual = result.Message == value.Message;

        Assert.True(isTypeEqual);
        Assert.True(isTargetEqual);
        Assert.True(isMessageEqual);

        MessageEnvelope reconstructed = result.ToMessageEnvelope();

        Assert.Equal(envelope.MessageType, reconstructed.MessageType);
        Assert.Equal(envelope.TargetId, reconstructed.TargetId);
        AssertMessageEqual(envelope.Message, reconstructed.Message);
    }

    private static RunnerStateData TestRunnerStateData
    {
        get
        {
            return new(
                [ForwardStringId, ForwardIntId],
                CreateQueuedMessages(),
                outstandingRequests: [TestExternalRequest]
            );

            static Dictionary<string, List<PortableMessageEnvelope>> CreateQueuedMessages()
            {
                Dictionary<string, List<PortableMessageEnvelope>> result = [];

                MessageEnvelope internalEnvelope = new("InternalMessage", "TestExecutor1");
                result.Add("TestExecutor2", [new(internalEnvelope)]);

                return result;
            }
        }
    }

    private static void ValidateRunnerStateData(RunnerStateData result, RunnerStateData prototype)
    {
        Assert.Collection(result.InstantiatedExecutors,
                          prototype.InstantiatedExecutors.Select(
                              prototype =>
                              (Action<string>)(actual => Assert.Equal(prototype, actual))).ToArray());

        Assert.Equal(prototype.QueuedMessages.Count, result.QueuedMessages.Count);
        foreach (string key in prototype.QueuedMessages.Keys)
        {
            Assert.Contains(key, result.QueuedMessages);

            List<PortableMessageEnvelope> actualList = result.QueuedMessages[key];
            List<PortableMessageEnvelope> expectedList = prototype.QueuedMessages[key];

            Assert.Equal(expectedList.Count, actualList.Count);
            for (int i = 0; i < expectedList.Count; i++)
            {
                PortableMessageEnvelope actual = actualList[i];
                PortableMessageEnvelope expected = expectedList[i];
                Assert.Equal(expected.MessageType, actual.MessageType);
                Assert.Equal(expected.TargetId, actual.TargetId);
                AssertMessageEqual(expected.Message, actual.Message);
            }
        }

        Assert.Equal(prototype.OutstandingRequests.Count, result.OutstandingRequests.Count);

        Assert.Collection(result.OutstandingRequests,
                          prototype.OutstandingRequests.Select(
                              expected =>
                                (Action<ExternalRequest>)(actual => ValidateExternalRequest(actual, expected))).ToArray());
    }

    [Fact]
    public void Test_RunnerStateData_JsonRoundtrip()
    {
        RunnerStateData prototype = TestRunnerStateData;
        RunnerStateData result = RunJsonRoundtrip(prototype);

        ValidateRunnerStateData(result, prototype);
    }

    private static FanInEdgeState TestFanInEdgeState => new(TestFanInEdgeData);
    private static PortableValue CreateEdgeState<TMessage>(TMessage message) where TMessage : notnull
    {
        FanInEdgeState state = TestFanInEdgeState;
        _ = state.ProcessMessage("SourceExecutor1", new MessageEnvelope(message, "SourceExecutor1", typeof(TMessage)));

        return new(state);
    }

    private static TestJsonSerializable TestCustomSerializable => new() { Id = 42, Name = nameof(TestCustomSerializable) };

    private static Dictionary<EdgeId, PortableValue> TestEdgeState
    {
        get
        {
            return new()
            {
                [TakeEdgeId()] = CreateEdgeState("Hello, world!"),
                [TakeEdgeId()] = CreateEdgeState(TestExternalResponse),
                [TakeEdgeId()] = CreateEdgeState(TestCustomSerializable)
            };
        }
    }

    private static void ValidateEdgeStateData(Dictionary<EdgeId, PortableValue> result, Dictionary<EdgeId, PortableValue> prototype)
    {
        Assert.Equal(prototype.Count, result.Count);
        foreach (EdgeId id in prototype.Keys)
        {
            Assert.Contains(id, result);
            PortableValue state = result[id];
            Assert.Equivalent(prototype[id], state);
            FanInEdgeState? fanInEdgeState = state.As<FanInEdgeState>();
            Assert.NotNull(fanInEdgeState);
            AssertMatches(fanInEdgeState, CreateValidator(prototype[id].As<FanInEdgeState>()!));
        }
        Expression<Func<FanInEdgeState, bool>> CreateValidator(FanInEdgeState prototype)
        {
            return actual => actual.Unseen.SetEquals(prototype.Unseen) &&
                             actual.SourceIds.SequenceEqual(prototype.SourceIds) &&
                             actual.PendingMessages.Zip(prototype.PendingMessages,
                                (actualMessage, expectedMessage) => actualMessage.MessageType == expectedMessage.MessageType &&
                                                                    actualMessage.TargetId == expectedMessage.TargetId &&
                                                                    actualMessage.Message.Equals(expectedMessage.Message)).All(v => v);
        }
    }

    [Fact]
    public void Test_EdgeStateData_JsonRoundtrip()
    {
        Dictionary<EdgeId, PortableValue> value = TestEdgeState;
        Dictionary<EdgeId, PortableValue> result = RunJsonRoundtrip(value, TestCustomSerializedJsonOptions);

        ValidateEdgeStateData(result, value);
    }

    private static ScopeKey TestScopeKey1 => new(StringToIntId, null, "Key1");
    private static ScopeKey TestScopeKey2 => new(StringToIntId, "Shared", "Key2");
    private static ScopeKey TestScopeKey3 => new(IntToStringId, "Shared", "Key3");

    private static ChatMessage TestUserMessage => new(ChatRole.User, "Hello");

    private static Dictionary<ScopeKey, PortableValue> TestStateData
    {
        get
        {
            return new()
            {
                [TestScopeKey1] = new("Lorem Ipsum"),
                [TestScopeKey2] = new(TestUserMessage),
                [TestScopeKey3] = new(TestCustomSerializable)
            };
        }
    }

    private static void ValidateStateData(Dictionary<ScopeKey, PortableValue> result, Dictionary<ScopeKey, PortableValue> prototype)
    {
        Assert.Equal(prototype.Count, result.Count);

        foreach (ScopeKey key in prototype.Keys)
        {
            PortableValue state = Assert.Contains(key, result);
            Assert.Equivalent(prototype[key], state);
            switch (key.Key)
            {
                case "Key1":
                    Assert.Equal("Lorem Ipsum", state.As<string>());
                    break;
                case "Key2":
                    ChatMessage? maybeMessage = state.As<ChatMessage>();
                    Assert.NotNull(maybeMessage);
                    AssertMatches(maybeMessage, TestUserMessage.CreateValidatorCheckingText());
                    break;
                case "Key3":
                    Assert.Equal(TestCustomSerializable, state.As<TestJsonSerializable>());
                    break;
                default:
                    throw new NotImplementedException($"Missing validation for key '{key.Key}'");
            }
        }
    }

    [Fact]
    public void Test_ExecutorStateData_JsonRoundTrip()
    {
        Dictionary<ScopeKey, PortableValue> value = TestStateData;
        Dictionary<ScopeKey, PortableValue> result = RunJsonRoundtrip(value, TestCustomSerializedJsonOptions);

        ValidateStateData(result, value);
    }

    private static readonly string s_runId = Guid.NewGuid().ToString("N");
    private static readonly string s_parentCheckpointId = Guid.NewGuid().ToString("N");

    private static CheckpointInfo TestParentCheckpointInfo => new(s_runId, s_parentCheckpointId);

    private static void ValidateCheckpoint(Checkpoint result, Checkpoint prototype)
    {
        Assert.Equal(prototype.StepNumber, result.StepNumber);

        Assert.Equal(prototype.Parent, result.Parent);

        ValidateWorkflowInfo(result.Workflow, prototype.Workflow);
        ValidateRunnerStateData(result.RunnerData, prototype.RunnerData);
        ValidateStateData(result.StateData, prototype.StateData);
        ValidateEdgeStateData(result.EdgeStateData, prototype.EdgeStateData);
    }

    [Fact]
    public async Task Test_Checkpoint_JsonRoundTripAsync()
    {
        WorkflowInfo testWorkflowInfo = CreateTestWorkflowInfo();
        Checkpoint prototype = new(12, testWorkflowInfo, TestRunnerStateData, TestStateData, TestEdgeState, TestParentCheckpointInfo);
        Checkpoint result = RunJsonRoundtrip(prototype, TestCustomSerializedJsonOptions);

        ValidateCheckpoint(result, prototype);
    }

    [Fact]
    public async Task Test_InMemoryCheckpointManager_JsonRoundTripAsync()
    {
        WorkflowInfo testWorkflowInfo = CreateTestWorkflowInfo();
        Checkpoint prototype = new(12, testWorkflowInfo, TestRunnerStateData, TestStateData, TestEdgeState, TestParentCheckpointInfo);
        string runId = Guid.NewGuid().ToString("N");

        InMemoryCheckpointManager manager = new();
        CheckpointInfo checkpointInfo = await manager.CommitCheckpointAsync(runId, prototype);

        InMemoryCheckpointManager result = RunJsonRoundtrip(manager, TestCustomSerializedJsonOptions);

        Checkpoint? retrievedCheckpoint = await result.LookupCheckpointAsync(runId, checkpointInfo);

        ValidateCheckpoint(retrievedCheckpoint, prototype);
    }

    [Fact]
    public void Test_SessionState_JsonRoundtrip_WithPendingRequests()
    {
        // Arrange
        Dictionary<string, ExternalRequest> pendingRequests = new()
        {
            ["call-1"] = TestExternalRequest,
            ["call-2"] = ExternalRequest.Create(TestPort, "Request2", "OtherData"),
        };

        WorkflowSession.SessionState prototype = new(
            sessionId: "test-session-123",
            lastCheckpoint: TestParentCheckpointInfo,
            pendingRequests: pendingRequests);

        // Act
        WorkflowSession.SessionState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equal(prototype.SessionId, result.SessionId);
        Assert.Equal(prototype.LastCheckpoint, result.LastCheckpoint);
        Assert.NotNull(result.StateBag);
        Assert.NotNull(result.PendingRequests);
        Assert.Equal(pendingRequests.Count, result.PendingRequests.Count);

        foreach (string key in pendingRequests.Keys)
        {
            Assert.Contains(key, result.PendingRequests);
            ValidateExternalRequest(result.PendingRequests![key], pendingRequests[key]);
        }
    }

    [Fact]
    public void Test_SessionState_JsonRoundtrip_WithoutPendingRequests()
    {
        // Arrange
        WorkflowSession.SessionState prototype = new(
            sessionId: "test-session-456",
            lastCheckpoint: null);

        // Act
        WorkflowSession.SessionState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equal(prototype.SessionId, result.SessionId);
        Assert.Null(result.LastCheckpoint);
        Assert.Null(result.PendingRequests);
    }

    [Fact]
    public void Test_HandoffSharedState_JsonRoundtrip_Empty()
    {
        // Arrange
        HandoffSharedState prototype = new();

        // Act
        HandoffSharedState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equal(prototype.PreviousAgentId, result.PreviousAgentId);
        Assert.Equivalent(prototype.Conversation.CloneHistory(), result.Conversation.CloneHistory());
    }

    [Fact]
    public void Test_HandoffSharedState_JsonRoundtrip_WithConversation()
    {
        // Arrange
        HandoffSharedState prototype = new();
        prototype.Conversation.AddMessage(TestUserMessage);
        prototype.Conversation.AddMessage(new(ChatRole.Assistant, "Hi"));
        prototype.PreviousAgentId = "agent-123";

        // Act
        HandoffSharedState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equal(prototype.PreviousAgentId, result.PreviousAgentId);
        Assert.Equivalent(prototype.Conversation.CloneHistory(), result.Conversation.CloneHistory());
    }

    [Fact]
    public void Test_HandoffAgentHostState_JsonRoundtrip_TakingTurn()
    {
        // Arrange
        HandoffState handoffState = new(new TurnToken(emitEvents: true),
                                        nameof(HandoffState.RequestedHandoffTargetAgentId),
                                        nameof(handoffState.PreviousAgentId));

        HandoffAgentHostState prototype = new(handoffState, 42);

        // Act
        HandoffAgentHostState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equivalent(prototype.IncomingState, result.IncomingState);
        Assert.Equal(prototype.ConversationBookmark, result.ConversationBookmark);
        Assert.Equal(prototype.IsTakingTurn, result.IsTakingTurn);
    }

    [Fact]
    public void Test_HandoffAgentHostState_JsonRoundtrip_NotTakingTurn()
    {
        // Arrange
        HandoffAgentHostState prototype = new(null, 42);

        // Act
        HandoffAgentHostState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equivalent(prototype.IncomingState, result.IncomingState);
        Assert.Equal(prototype.ConversationBookmark, result.ConversationBookmark);
        Assert.Equal(prototype.IsTakingTurn, result.IsTakingTurn);
    }

    [Fact]
    public void Test_GroupChatManagerState_JsonRoundtrip()
    {
        // Arrange
        GroupChatManagerState prototype = new(IterationCount: 7);

        // Act
        GroupChatManagerState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equal(prototype, result);
        Assert.Equal(prototype.IterationCount, result.IterationCount);
    }

    [Fact]
    public void Test_RoundRobinGroupChatManagerState_JsonRoundtrip()
    {
        // Arrange
        RoundRobinGroupChatManagerState prototype = new(NextIndex: 3);

        // Act
        RoundRobinGroupChatManagerState result = RunJsonRoundtrip(prototype);

        // Assert
        Assert.Equal(prototype, result);
        Assert.Equal(prototype.NextIndex, result.NextIndex);
    }

    /// <summary>
    /// Verifies that the default behavior (without AllowOutOfOrderMetadataProperties) fails
    /// when $type metadata is not the first property, demonstrating the PostgreSQL jsonb issue.
    /// See: https://github.com/microsoft/agent-framework/issues/2962
    /// </summary>
    [Fact]
    public void Test_OutOfOrderMetadataProperties_WithoutOption_Fails()
    {
        // Arrange
        JsonMarshaller marshaller = new();
        EdgeInfo edgeInfo = TestEdgeInfo_DirectNoCondition;

        // Serialize to JSON
        JsonElement serialized = marshaller.Marshal(edgeInfo);
        string json = serialized.GetRawText();

        // Simulate PostgreSQL jsonb behavior: reorder properties so $type is not first
        string reorderedJson = ReorderJsonPropertiesToMoveTypeDiscriminatorLast(json);

        // Act & Assert - Without the option, deserialization should fail
        JsonElement reorderedElement = JsonDocument.Parse(reorderedJson).RootElement;
        void act() => marshaller.Marshal<EdgeInfo>(reorderedElement);

        Assert.Throws<JsonException>(act);
    }

    /// <summary>
    /// Simulates PostgreSQL jsonb behavior where property order is not preserved,
    /// causing $type metadata to not be the first property.
    /// This test verifies that deserialization works when AllowOutOfOrderMetadataProperties is enabled.
    /// See: https://github.com/microsoft/agent-framework/issues/2962
    /// </summary>
    [Fact]
    public void Test_OutOfOrderMetadataProperties_WithOptionEnabled_Succeeds()
    {
        // Arrange
        EdgeInfo edgeInfo = TestEdgeInfo_DirectNoCondition;

        // Serialize to JSON using standard marshaller
        JsonMarshaller marshaller = new();
        JsonElement serialized = marshaller.Marshal(edgeInfo);
        string json = serialized.GetRawText();

        // Simulate PostgreSQL jsonb behavior: reorder properties so $type is not first
        string reorderedJson = ReorderJsonPropertiesToMoveTypeDiscriminatorLast(json);
        JsonElement reorderedElement = JsonDocument.Parse(reorderedJson).RootElement;

        // Act - Deserialize with AllowOutOfOrderMetadataProperties enabled via JsonSerializerOptions
        JsonSerializerOptions options = new() { AllowOutOfOrderMetadataProperties = true };
        JsonMarshaller marshallerWithOption = new(options);
        EdgeInfo deserialized = marshallerWithOption.Marshal<EdgeInfo>(reorderedElement);

        // Assert
        AssertMatches(deserialized, edgeInfo.CreatePolyValidator());
    }

    private static string ReorderJsonPropertiesToMoveTypeDiscriminatorLast(string json)
    {
        // Parse JSON, extract $type, rebuild with $type at end
        using JsonDocument doc = JsonDocument.Parse(json);
        JsonElement root = doc.RootElement;

        Dictionary<string, JsonElement> properties = [];
        JsonElement? typeValue = null;

        foreach (JsonProperty prop in root.EnumerateObject())
        {
            if (prop.Name == "$type")
            {
                typeValue = prop.Value.Clone();
            }
            else
            {
                properties[prop.Name] = prop.Value.Clone();
            }
        }

        // Rebuild JSON with $type last
        using System.IO.MemoryStream ms = new();
        using (Utf8JsonWriter writer = new(ms))
        {
            writer.WriteStartObject();
            foreach (KeyValuePair<string, JsonElement> kvp in properties)
            {
                writer.WritePropertyName(kvp.Key);
                kvp.Value.WriteTo(writer);
            }

            if (typeValue.HasValue)
            {
                writer.WritePropertyName("$type");
                typeValue.Value.WriteTo(writer);
            }

            writer.WriteEndObject();
        }

        return System.Text.Encoding.UTF8.GetString(ms.ToArray());
    }
}
