// Copyright (c) Microsoft. All rights reserved.

namespace Microsoft.Agents.AI.Tools.Shell.UnitTests;

/// <summary>Tests how container user metadata identifies the root UID.</summary>
public sealed class ContainerUserTests
{
    [Theory]
    [InlineData("ROOT", "1000", true)]
    [InlineData("0", "1000", true)]
    [InlineData("1000", "0", false)]
    [InlineData("nobody", "1000", false)]
    public void IsRoot_DependsOnUidNotGid(string uid, string gid, bool expected)
    {
        // Arrange
        var user = new ContainerUser(uid, gid);

        // Act
        bool isRoot = user.IsRoot;

        // Assert
        Assert.Equal(expected, isRoot);
    }
}
