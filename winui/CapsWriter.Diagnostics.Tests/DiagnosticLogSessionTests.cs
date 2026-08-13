using System.Text.Json;
using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class DiagnosticLogSessionTests : IDisposable
{
    private readonly string _root = Path.Combine(Path.GetTempPath(), $"capswriter-log-{Guid.NewGuid():N}");

    [Fact]
    public void JsonAndTextShareIdentityAndEmptyExceptionMessageIsExplicit()
    {
        using DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root);
        InvalidOperationException exception = new(string.Empty, new IOException("inner"));

        DiagnosticRecord first = session.Write(
            DiagnosticLevel.Error,
            "test.logger",
            "test.failed",
            "failed",
            new Dictionary<string, object?> { ["answer"] = 42 },
            exception);
        DiagnosticRecord second = session.Write(
            DiagnosticLevel.Info,
            "test.logger",
            "test.completed",
            "completed");

        string[] jsonLines = ReadSharedLines(session.CurrentJsonPath);
        string[] textLines = ReadSharedLines(session.CurrentTextPath);
        Assert.Equal(2, jsonLines.Length);
        Assert.Equal(2, textLines.Length);
        using JsonDocument json = JsonDocument.Parse(jsonLines[0]);
        Assert.Equal(first.RunId, json.RootElement.GetProperty("run_id").GetString());
        Assert.Equal(first.Sequence, json.RootElement.GetProperty("sequence").GetInt64());
        Assert.Equal(first.EventId, json.RootElement.GetProperty("event_id").GetString());
        Assert.Equal("<no message>", json.RootElement.GetProperty("exception").GetProperty("message").GetString());
        Assert.Equal("System.IO.IOException", json.RootElement.GetProperty("exception").GetProperty("inner").GetProperty("type").GetString());
        Assert.Contains($"seq={first.Sequence}", textLines[0]);
        Assert.Contains($"event_id={first.EventId}", textLines[0]);
        Assert.Equal(first.Sequence + 1, second.Sequence);
    }

    [Fact]
    public void MultilineAndControlCharactersRemainOnePhysicalLine()
    {
        using DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root);
        session.Write(
            DiagnosticLevel.Warning,
            "test.logger",
            "test.multiline",
            "first\r\nsecond\u0001");

        Assert.Single(ReadSharedLines(session.CurrentJsonPath));
        string text = Assert.Single(ReadSharedLines(session.CurrentTextPath));
        Assert.Contains("\\r\\n", text);
        Assert.Contains("\\u0001", text);
    }

    [Fact]
    public void OversizeRecordIsValidAndMarkedTruncated()
    {
        using DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root);
        session.Write(
            DiagnosticLevel.Info,
            "test.logger",
            "test.large",
            new string('x', 600_000));

        byte[] jsonBytes = ReadSharedBytes(session.CurrentJsonPath);
        byte[] textBytes = ReadSharedBytes(session.CurrentTextPath);
        Assert.True(jsonBytes.Length <= 256 * 1024 + 1);
        Assert.True(textBytes.Length <= 256 * 1024 + 1);
        using JsonDocument json = JsonDocument.Parse(jsonBytes[..^1]);
        Assert.True(json.RootElement.GetProperty("truncated").GetBoolean());
        Assert.True(json.RootElement.GetProperty("original_utf8_bytes").GetInt32() > 256 * 1024);
    }

    public void Dispose()
    {
        if (Directory.Exists(_root))
        {
            Directory.Delete(_root, recursive: true);
        }
    }

    private static string[] ReadSharedLines(string path)
    {
        using FileStream stream = new(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        using StreamReader reader = new(stream);
        string text = reader.ReadToEnd();
        return text.Split('\n', StringSplitOptions.RemoveEmptyEntries);
    }

    private static byte[] ReadSharedBytes(string path)
    {
        using FileStream stream = new(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
        using MemoryStream buffer = new();
        stream.CopyTo(buffer);
        return buffer.ToArray();
    }
}
