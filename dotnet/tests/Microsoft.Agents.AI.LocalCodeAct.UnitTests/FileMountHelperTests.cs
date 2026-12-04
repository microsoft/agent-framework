// Copyright (c) Microsoft. All rights reserved.

using System.IO;
using System.Linq;
using Microsoft.Agents.AI.LocalCodeAct.Internal;
using Microsoft.Extensions.AI;

namespace Microsoft.Agents.AI.LocalCodeAct.UnitTests;

/// <summary>
/// Unit tests for <see cref="FileMountHelper"/> covering the capture-limit branches
/// (per-file, per-mount, and total) that produce textual omission placeholders
/// instead of <see cref="DataContent"/>.
/// </summary>
public sealed class FileMountHelperTests
{
    /// <summary>Captured artifacts expose their media type, bytes, and mount-relative path.</summary>
    [Theory]
    [InlineData("notes.txt", "text/plain")]
    [InlineData("result.JSON", "application/json")]
    [InlineData("report.xml", "application/xml")]
    [InlineData("page.html", "text/html")]
    [InlineData("style.css", "text/css")]
    [InlineData("index.js", "application/javascript")]
    [InlineData("diagram.PNG", "image/png")]
    [InlineData("photo.jpg", "image/jpeg")]
    [InlineData("photo.jpeg", "image/jpeg")]
    [InlineData("animation.gif", "image/gif")]
    [InlineData("icon.svg", "image/svg+xml")]
    [InlineData("document.pdf", "application/pdf")]
    [InlineData("bundle.zip", "application/zip")]
    [InlineData("summary.csv", "text/csv")]
    [InlineData("readme.md", "text/markdown")]
    [InlineData("example.py", "text/x-python")]
    [InlineData("Example.cs", "text/x-csharp")]
    [InlineData("artifact", "application/octet-stream")]
    public void CaptureWrittenFiles_LabelsNestedArtifacts(string fileName, string mediaType)
    {
        // Arrange
        Assert.Equal(fileName, Path.GetFileName(fileName));
        var root = Directory.CreateTempSubdirectory("fmh-artifacts-");
        try
        {
            var mount = FileMountHelper.Normalize(new FileMount(root.FullName, "/output", FileMountMode.ReadWrite));
            DirectoryInfo nested = root.CreateSubdirectory("nested");
            File.WriteAllText(Path.Join(nested.FullName, "unchanged.txt"), "Old");
            var before = FileMountHelper.SnapshotWritableMounts([mount]);
            byte[] expected = [1, 2, 3];
            File.WriteAllBytes(Path.Join(nested.FullName, fileName), expected);

            // Act
            var captured = FileMountHelper.CaptureWrittenFiles([mount], before, new ProcessExecutionLimits());

            // Assert
            var file = Assert.IsType<DataContent>(Assert.Single(captured));
            Assert.Equal(mediaType, file.MediaType);
            Assert.Equal(expected, file.Data.ToArray());
            Assert.NotNull(file.AdditionalProperties);
            Assert.Equal($"/output/nested/{fileName}", file.AdditionalProperties["path"]);
        }
        finally
        {
            root.Delete(recursive: true);
        }
    }

    /// <summary>Only writable mounts contribute artifacts, including mounts created after the snapshot.</summary>
    [Fact]
    public void CaptureWrittenFiles_CapturesNewWritableMountButNotReadOnlyMount()
    {
        // Arrange
        var root = Directory.CreateTempSubdirectory("fmh-lifecycle-");
        try
        {
            var readOnly = new FileMount(root.CreateSubdirectory("static").FullName, "/input", FileMountMode.ReadOnly);
            var created = new FileMount(Path.Join(root.FullName, "created"), "/output", FileMountMode.ReadWrite);
            var absent = new FileMount(Path.Join(root.FullName, "missing"), "/missing", FileMountMode.ReadWrite);
            FileMount[] mounts = [readOnly, created, absent];
            var before = FileMountHelper.SnapshotWritableMounts(mounts);
            Directory.CreateDirectory(created.HostPath);
            File.WriteAllText(Path.Join(created.HostPath, "result.txt"), "Ready");
            File.WriteAllText(Path.Join(readOnly.HostPath, "input.txt"), "Reference");

            // Act
            var captured = FileMountHelper.CaptureWrittenFiles(mounts, before, new ProcessExecutionLimits());

            // Assert
            Assert.DoesNotContain("/input", before.Keys);
            Assert.Empty(before["/output"].Files);
            var file = Assert.IsType<DataContent>(Assert.Single(captured));
            Assert.NotNull(file.AdditionalProperties);
            Assert.Equal("/output/result.txt", file.AdditionalProperties["path"]);
        }
        finally
        {
            root.Delete(recursive: true);
        }
    }

    [Fact]
    public void CaptureWrittenFiles_PerFileLimit_ReturnsTextPlaceholder()
    {
        var dir = Directory.CreateTempSubdirectory("fmh-perfile-").FullName;
        try
        {
            var mount = FileMountHelper.Normalize(new FileMount(dir, "/output", FileMountMode.ReadWrite));
            var pre = FileMountHelper.SnapshotWritableMounts(new[] { mount });

            File.WriteAllBytes(Path.Combine(dir, "big.bin"), new byte[2048]);

            // Per-file limit of 1024 bytes — file is 2048 -> should be omitted via TextContent.
            var limits = new ProcessExecutionLimits { MaxCapturedFileBytes = 1024 };
            var captured = FileMountHelper.CaptureWrittenFiles(new[] { mount }, pre, limits);

            var text = Assert.Single(captured.OfType<TextContent>());
            Assert.Contains("/output/big.bin", text.Text);
            Assert.Contains("per-file capture limit", text.Text);
            Assert.Empty(captured.OfType<DataContent>());
        }
        finally
        {
            Directory.Delete(dir, recursive: true);
        }
    }

    [Fact]
    public void CaptureWrittenFiles_PerMountLimit_OmitsSecondFile()
    {
        var dir = Directory.CreateTempSubdirectory("fmh-permount-").FullName;
        try
        {
            // WriteBytesLimit caps total bytes captured *for this mount*.
            var mount = FileMountHelper.Normalize(
                new FileMount(dir, "/output", FileMountMode.ReadWrite, writeBytesLimit: 600));
            var pre = FileMountHelper.SnapshotWritableMounts(new[] { mount });

            // Two files of 400 bytes each — first fits, second exceeds the 600-byte per-mount cap.
            File.WriteAllBytes(Path.Combine(dir, "a.bin"), new byte[400]);
            File.WriteAllBytes(Path.Combine(dir, "b.bin"), new byte[400]);

            var limits = new ProcessExecutionLimits(); // per-file/total caps high enough not to fire.
            var captured = FileMountHelper.CaptureWrittenFiles(new[] { mount }, pre, limits);

            Assert.Single(captured.OfType<DataContent>());
            var text = Assert.Single(captured.OfType<TextContent>());
            Assert.Contains("per-mount capture limit", text.Text);
            Assert.Contains("/output/b.bin", text.Text);
        }
        finally
        {
            Directory.Delete(dir, recursive: true);
        }
    }

    [Fact]
    public void CaptureWrittenFiles_TotalLimit_OmitsAcrossMounts()
    {
        var dirA = Directory.CreateTempSubdirectory("fmh-totalA-").FullName;
        var dirB = Directory.CreateTempSubdirectory("fmh-totalB-").FullName;
        try
        {
            var mountA = FileMountHelper.Normalize(new FileMount(dirA, "/a", FileMountMode.ReadWrite));
            var mountB = FileMountHelper.Normalize(new FileMount(dirB, "/b", FileMountMode.ReadWrite));
            var mounts = new[] { mountA, mountB };
            var pre = FileMountHelper.SnapshotWritableMounts(mounts);

            File.WriteAllBytes(Path.Combine(dirA, "a.bin"), new byte[500]);
            File.WriteAllBytes(Path.Combine(dirB, "b.bin"), new byte[500]);

            // Total capture limit set so the first file fits and the second triggers
            // the cross-mount total cap.
            var limits = new ProcessExecutionLimits { MaxTotalCapturedFileBytes = 600 };
            var captured = FileMountHelper.CaptureWrittenFiles(mounts, pre, limits);

            Assert.Single(captured.OfType<DataContent>());
            var text = Assert.Single(captured.OfType<TextContent>());
            Assert.Contains("total capture limit", text.Text);
        }
        finally
        {
            Directory.Delete(dirA, recursive: true);
            Directory.Delete(dirB, recursive: true);
        }
    }
}
