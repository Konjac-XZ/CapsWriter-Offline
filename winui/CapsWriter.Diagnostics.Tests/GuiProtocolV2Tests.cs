using System.Text;
using System.Text.Json;
using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class GuiProtocolV2Tests
{
    [Theory]
    [InlineData("""{"type":"service_snapshot_error","error_type":"OSError","message":"文件忙"}""", "OSError）文件忙")]
    [InlineData("""{"type":"service_snapshot_error","message":42}""", "未知错误")]
    public void SnapshotFailureIsRecoverableEvenWithoutDetails(string frame, string expected)
    {
        using JsonDocument document = JsonDocument.Parse(frame);
        Assert.Contains(expected, GuiProtocolV2.SnapshotError(document.RootElement));
    }

    [Fact]
    public void ValidUnicodeLogEventSurvivesUtf8AndRetainsIdentity()
    {
        const string json = """
            {"protocol_version":2,"type":"log_event","timestamp_utc":"2026-08-13T13:30:00Z","level":"ERROR","event":"transcription.request_failed","message":"转录服务暂时不可用","event_id":"事件-123","fields":{"provider_id":"小米"}}
            """;
        byte[] bytes = Encoding.UTF8.GetBytes(json);
        using JsonDocument document = JsonDocument.Parse(bytes);

        ParsedGuiLogEvent parsed = GuiProtocolV2.ParseLogEvent(document.RootElement);

        Assert.Equal("ERROR", parsed.Level);
        Assert.Equal("transcription.request_failed", parsed.Event);
        Assert.Equal("事件-123", parsed.EventId);
        Assert.Equal("转录服务暂时不可用", parsed.Message);
        Assert.Equal("小米", parsed.Fields["provider_id"].GetString());
    }

    [Fact]
    public void ProtocolV1AndMalformedFramesAreRejected()
    {
        using JsonDocument versionOne = JsonDocument.Parse(
            """{"protocol_version":1,"type":"log_event","level":"INFO","event":"test","message":"x","event_id":"1"}""");
        using JsonDocument missingEvent = JsonDocument.Parse(
            """{"protocol_version":2,"type":"log_event","level":"INFO","message":"x","event_id":"1"}""");

        Assert.Throws<InvalidDataException>(() => GuiProtocolV2.ParseLogEvent(versionOne.RootElement));
        Assert.Throws<InvalidDataException>(() => GuiProtocolV2.ParseLogEvent(missingEvent.RootElement));
    }
}
