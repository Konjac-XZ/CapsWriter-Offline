using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class DiagnosticLogSessionTests : IDisposable
{
    private readonly string _root = Path.Combine(Path.GetTempPath(), $"capswriter-log-{Guid.NewGuid():N}");

    [Fact]
    public void JsonlIsDisabledAndTextKeepsRecordIdentity()
    {
        using DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root);
        InvalidOperationException exception = new(string.Empty, new IOException("inner"));
        Assert.DoesNotContain("-", session.RunId);
        Assert.EndsWith($"_r{session.RunId}", session.SessionDirectory, StringComparison.Ordinal);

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

        string[] textLines = ReadSharedLines(session.CurrentTextPath);
        Assert.Equal(2, textLines.Length);
        Assert.False(File.Exists(session.CurrentJsonPath));
        Assert.Contains($"seq={first.Sequence}", textLines[0]);
        Assert.Contains($"event_id={first.EventId}", textLines[0]);
        Assert.Contains("exception=System.InvalidOperationException:<no message>", textLines[0]);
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

        Assert.False(File.Exists(session.CurrentJsonPath));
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

        byte[] textBytes = ReadSharedBytes(session.CurrentTextPath);
        Assert.True(textBytes.Length <= 256 * 1024 + 1);
        Assert.False(File.Exists(session.CurrentJsonPath));
        Assert.Contains("<truncated>", System.Text.Encoding.UTF8.GetString(textBytes));
    }

    [Fact]
    public void BufferedTraceRecordsFlushOnInfoAndDispose()
    {
        string path;
        using (DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root))
        {
            path = session.CurrentTextPath;
            session.Write(DiagnosticLevel.Trace, "test", "first", "1");
            session.Write(DiagnosticLevel.Info, "test", "second", "2");
            Assert.Equal(2, ReadSharedLines(path).Length);
            session.Write(DiagnosticLevel.Debug, "test", "third", "3");
        }
        Assert.Equal(3, ReadSharedLines(path).Length);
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
