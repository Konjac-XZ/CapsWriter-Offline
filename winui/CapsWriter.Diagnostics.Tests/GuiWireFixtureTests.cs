using System.Text.Json;
using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class GuiWireFixtureTests
{
    [Fact]
    public void ReadsPythonFrames()
    {
        var lines = File.ReadAllLines(Path.Combine(AppContext.BaseDirectory, "gui_v2.txt"));
        Assert.Equal(2, lines.Length);
        Assert.All(lines, line => Assert.StartsWith("CW_GUI:", line));
        using var log = JsonDocument.Parse(lines[0]["CW_GUI:".Length..]);
        var parsed = GuiProtocolV2.ParseLogEvent(log.RootElement);
        Assert.Equal("输入🎤\n下一行", parsed.Message);
        Assert.Equal("evt-1", parsed.EventId);
        Assert.Equal("wire.sample", parsed.Event);
        Assert.Equal(3, parsed.Fields["count"].GetInt32());
        using var error = JsonDocument.Parse(lines[1]["CW_GUI:".Length..]);
        Assert.Equal("读取后端状态失败（ValueError）配置无效", GuiProtocolV2.SnapshotError(error.RootElement));
    }
}
