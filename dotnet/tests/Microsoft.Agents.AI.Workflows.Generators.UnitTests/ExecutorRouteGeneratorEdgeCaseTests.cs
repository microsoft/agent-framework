// Copyright (c) Microsoft. All rights reserved.

using System;
using System.Collections.Generic;
using System.Linq;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace Microsoft.Agents.AI.Workflows.Generators.UnitTests;

/// <summary>
/// Tests generator diagnostics and protocol registration in edge cases.
/// </summary>
public sealed class ExecutorRouteGeneratorEdgeCaseTests
{
    /// <summary>
    /// Both generator pipelines report one diagnostic per non-executor class, at its declaration.
    /// </summary>
    [Fact]
    public void NonExecutorClasses_ReportOneDiagnosticPerDeclaration()
    {
        // Arrange
        const string Source = """
            using Microsoft.Agents.AI.Workflows;

            public partial class HandlerOwner
            {
                [MessageHandler]
                private void First(string message) { }

                [MessageHandler]
                private static void Second(int message, IWorkflowContext context) { }
            }

            [SendsMessage(typeof(int))]
            [YieldsOutput(typeof(string))]
            public partial class ProtocolOwner { }
            """;
        var tree = CSharpSyntaxTree.ParseText(Source, path: "NonExecutors.cs");
        var compilation = GeneratorTestHelper.CreateCompilation(tree);
        GeneratorDriver driver = CSharpGeneratorDriver.Create(new ExecutorRouteGenerator());

        // Act
        var result = driver.RunGenerators(compilation).GetRunResult();

        // Assert
        Assert.Empty(result.GeneratedTrees);
        Assert.Collection(
            result.Diagnostics.OrderBy(diagnostic => diagnostic.Location.SourceSpan.Start),
            diagnostic => AssertClassDiagnostic(diagnostic, "MAFGENWF004", "HandlerOwner"),
            diagnostic => AssertClassDiagnostic(diagnostic, "MAFGENWF009", "ProtocolOwner"));

        void AssertClassDiagnostic(Diagnostic diagnostic, string id, string className)
        {
            Assert.Equal(id, diagnostic.Id);
            Assert.Equal(DiagnosticSeverity.Warning, diagnostic.Severity);
            Assert.Equal(tree.FilePath, diagnostic.Location.GetLineSpan().Path);
            Assert.Equal(className, tree.GetText().ToString(diagnostic.Location.SourceSpan));
        }
    }

    /// <summary>
    /// An attributed method in a record is diagnosed even without a class declaration.
    /// </summary>
    [Fact]
    public void HandlerInNonExecutorRecord_IsDiagnosedWithoutGeneratingSource()
    {
        // Arrange
        const string Source = """
            using Microsoft.Agents.AI.Workflows;

            public partial record NotAnExecutor
            {
                [MessageHandler]
                private void Handle(string message, IWorkflowContext context) { }
            }
            """;

        // Act
        var result = GeneratorTestHelper.RunGenerator(Source);

        // Assert
        var diagnostic = Assert.Single(result.Diagnostics);
        Assert.Equal("MAFGENWF004", diagnostic.Id);
        Assert.Contains("NotAnExecutor", diagnostic.GetMessage(), StringComparison.Ordinal);
        Assert.Empty(result.RunResult.GeneratedTrees);
    }

    /// <summary>
    /// The diagnostic message follows a same-width handler rename, then disappears when the signature is fixed.
    /// </summary>
    [Fact]
    public void IncrementalRun_RefreshesDiagnosticAfterSameWidthRenameAndRemovesItAfterFix()
    {
        // Arrange
        const string Source = """
            using Microsoft.Agents.AI.Workflows;

            public partial class TestExecutor : Executor
            {
                public TestExecutor() : base("test") { }

                [MessageHandler]
                private static void HandleOne(string message, IWorkflowContext context) { }
            }
            """;
        var tree = CSharpSyntaxTree.ParseText(Source, path: "TestExecutor.cs");
        var compilation = GeneratorTestHelper.CreateCompilation(tree);
        GeneratorDriver driver = CSharpGeneratorDriver.Create(new ExecutorRouteGenerator()).RunGenerators(compilation);
        var initialResult = driver.GetRunResult();
        var originalDiagnostic = Assert.Single(initialResult.Diagnostics);

        // Act
        var renamedSource = Source.Replace("HandleOne", "HandleTwo", StringComparison.Ordinal);
        var renamedTree = CSharpSyntaxTree.ParseText(renamedSource, path: tree.FilePath);
        var renamedCompilation = compilation.ReplaceSyntaxTree(tree, renamedTree);
        driver = driver.RunGenerators(renamedCompilation);
        var renamedResult = driver.GetRunResult();

        var fixedSource = renamedSource.Replace("static void", "void", StringComparison.Ordinal);
        var fixedTree = CSharpSyntaxTree.ParseText(fixedSource, path: tree.FilePath);
        driver = driver.RunGeneratorsAndUpdateCompilation(
            renamedCompilation.ReplaceSyntaxTree(renamedTree, fixedTree), out var outputCompilation, out var diagnostics);

        // Assert
        Assert.Equal("MAFGENWF007", originalDiagnostic.Id);
        Assert.Contains("HandleOne", originalDiagnostic.GetMessage(), StringComparison.Ordinal);
        Assert.Empty(initialResult.GeneratedTrees);

        var renamedDiagnostic = Assert.Single(renamedResult.Diagnostics);
        Assert.Equal(originalDiagnostic.Id, renamedDiagnostic.Id);
        Assert.Equal(originalDiagnostic.Location.SourceSpan, renamedDiagnostic.Location.SourceSpan);
        Assert.Equal(originalDiagnostic.Location.GetLineSpan(), renamedDiagnostic.Location.GetLineSpan());
        Assert.Contains("HandleTwo", renamedDiagnostic.GetMessage(), StringComparison.Ordinal);
        Assert.DoesNotContain("HandleOne", renamedDiagnostic.GetMessage(), StringComparison.Ordinal);
        Assert.Empty(renamedResult.GeneratedTrees);

        Assert.Empty(diagnostics);
        var generated = Assert.Single(driver.GetRunResult().GeneratedTrees);
        SyntaxTreeAssert.AddHandler(generated, "this.HandleTwo", "string");
        Assert.DoesNotContain(outputCompilation.GetDiagnostics(), diagnostic => diagnostic.Severity == DiagnosticSeverity.Error);
    }

    /// <summary>
    /// An attribute with a missing type value does not suppress valid registrations on the same executor.
    /// </summary>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void NullClassProtocolType_DoesNotSuppressValidRegistrations(bool withHandler)
    {
        // Arrange
        var handler = withHandler
            ? """
                [MessageHandler]
                private void Handle(bool message, IWorkflowContext context) { }
                """
            : "";
        var source = $$"""
            using Microsoft.Agents.AI.Workflows;

            namespace TestNamespace;

            [SendsMessage(null)]
            [SendsMessage(typeof(int))]
            [YieldsOutput(typeof(string))]
            public partial class TestExecutor : Executor
            {
                public TestExecutor() : base("test") { }

                {{handler}}
            }
            """;

        // Act
        var result = GeneratorTestHelper.RunGenerator(source);

        // Assert
        Assert.Empty(result.Diagnostics);
        var generated = Assert.Single(result.RunResult.GeneratedTrees);
        Assert.Equal("int", Assert.Single(GetRegistrationTypes(generated, "SendsMessage")));
        Assert.Equal("string", Assert.Single(GetRegistrationTypes(generated, "YieldsOutput")));
        if (withHandler)
        {
            SyntaxTreeAssert.AddHandler(generated, "this.Handle", "bool");
        }
        else
        {
            Assert.Empty(GetRegistrationTypes(generated, "AddHandler"));
        }

        Assert.DoesNotContain(result.OutputCompilation.GetDiagnostics(), diagnostic => diagnostic.Severity == DiagnosticSeverity.Error);
    }

    /// <summary>
    /// Overlapping class and handler declarations contribute one registration for each type in each protocol direction.
    /// </summary>
    [Fact]
    public void ProtocolRegistrations_DeduplicateOverlappingClassAndHandlerTypes()
    {
        // Arrange
        const string Source = """
            using Microsoft.Agents.AI.Workflows;

            [SendsMessage(typeof(int))]
            [YieldsOutput(typeof(string))]
            public partial class TestExecutor : Executor
            {
                public TestExecutor() : base("test") { }

                [MessageHandler(Send = new[] { typeof(int), typeof(string) }, Yield = new[] { typeof(string), typeof(int) })]
                private void First(bool message, IWorkflowContext context) { }

                [MessageHandler(Send = new[] { typeof(string) }, Yield = new[] { typeof(int) })]
                private void Second(double message, IWorkflowContext context) { }
            }
            """;

        // Act
        var result = GeneratorTestHelper.RunGenerator(Source);

        // Assert
        Assert.Empty(result.Diagnostics);
        var generated = Assert.Single(result.RunResult.GeneratedTrees);
        string[] expectedTypes = ["int", "string"];
        Assert.Equal(expectedTypes, GetRegistrationTypes(generated, "SendsMessage").OrderBy(type => type, StringComparer.Ordinal));
        Assert.Equal(expectedTypes, GetRegistrationTypes(generated, "YieldsOutput").OrderBy(type => type, StringComparer.Ordinal));
        SyntaxTreeAssert.AddHandler(generated, "this.First", "bool");
        SyntaxTreeAssert.AddHandler(generated, "this.Second", "double");
        Assert.DoesNotContain(result.OutputCompilation.GetDiagnostics(), diagnostic => diagnostic.Severity == DiagnosticSeverity.Error);
    }

    private static IEnumerable<string> GetRegistrationTypes(SyntaxTree tree, string methodName) =>
        tree.GetRoot().DescendantNodes()
            .OfType<GenericNameSyntax>()
            .Where(name => string.Equals(name.Identifier.ValueText, methodName, StringComparison.Ordinal))
            .Select(name => name.TypeArgumentList.Arguments.ToString());
}
