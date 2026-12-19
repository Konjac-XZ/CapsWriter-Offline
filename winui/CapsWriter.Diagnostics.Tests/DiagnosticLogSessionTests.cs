using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class DiagnosticLogSessionTests : IDisposable
{
    private readonly string _root = Path.Combine(Path.GetTempPath(), $"capswriter-log-{Guid.NewGuid():N}");

    [Fact]
    public async Task JsonlIsDisabledAndTextKeepsRecordIdentity()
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

        await session.FlushAsync();
        string[] textLines = ReadSharedLines(session.CurrentTextPath);
        Assert.Equal(2, textLines.Length);
        Assert.False(File.Exists(session.CurrentJsonPath));
        Assert.Contains($"seq={first.Sequence}", textLines[0]);
        Assert.Contains($"event_id={first.EventId}", textLines[0]);
        Assert.Contains("exception=System.InvalidOperationException:<no message>", textLines[0]);
        Assert.Equal(first.Sequence + 1, second.Sequence);
    }

    [Fact]
    public async Task MultilineAndControlCharactersRemainOnePhysicalLine()
    {
        using DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root);
        session.Write(
            DiagnosticLevel.Warning,
            "test.logger",
            "test.multiline",
            "first\r\nsecond\u0001");

        Assert.False(File.Exists(session.CurrentJsonPath));
        await session.FlushAsync();
        string text = Assert.Single(ReadSharedLines(session.CurrentTextPath));
        Assert.Contains("\\r\\n", text);
        Assert.Contains("\\u0001", text);
    }

    [Fact]
    public async Task OversizeRecordIsValidAndMarkedTruncated()
    {
        using DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root);
        session.Write(
            DiagnosticLevel.Info,
            "test.logger",
            "test.large",
            new string('x', 600_000));

        await session.FlushAsync();
        byte[] textBytes = ReadSharedBytes(session.CurrentTextPath);
        Assert.True(textBytes.Length <= 256 * 1024 + 1);
        Assert.False(File.Exists(session.CurrentJsonPath));
        Assert.Contains("<truncated>", System.Text.Encoding.UTF8.GetString(textBytes));
    }

    [Fact]
    public async Task BufferedTraceRecordsFlushOnInfoAndDispose()
    {
        string path;
        using (DiagnosticLogSession session = DiagnosticLogSession.Create("test", _root))
        {
            path = session.CurrentTextPath;
            session.Write(DiagnosticLevel.Trace, "test", "first", "1");
            session.Write(DiagnosticLevel.Info, "test", "second", "2");
            await session.FlushAsync();
            Assert.Equal(2, ReadSharedLines(path).Length);
            session.Write(DiagnosticLevel.Debug, "test", "third", "3");
        }
        Assert.Equal(3, ReadSharedLines(path).Length);
    }

    [Fact]
    public async Task ErrorAndCriticalReservationsAndOverflowAreObservable()
    {
        using var session = DiagnosticLogSession.Create("test", _root);
        var degraded = new TaskCompletionSource<long>(TaskCreationOptions.RunContinuationsAsynchronously);
        session.HealthChanged += (_, update) =>
        {
            if (update is { Channel: "queue.error", State: "degraded" })
                degraded.TrySetResult(update.DroppedCount);
        };
        object sink = typeof(DiagnosticLogSession).GetField("_sinkGate",
            System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)!
            .GetValue(session)!;
        lock (sink)
        {
            for (int i = 0; i < 540; ++i) session.Write(DiagnosticLevel.Warning, "test", "warn", "w");
            session.Write(DiagnosticLevel.Error, "test", "error", "important");
            for (int i = 0; i < 20; i++) session.Write(DiagnosticLevel.Critical, "test", "critical", "fatal");
            Assert.True(session.DroppedErrors > 0);
        }
        await session.FlushAsync().WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal(session.DroppedErrors, await degraded.Task.WaitAsync(TimeSpan.FromSeconds(1)));
        var lines = ReadSharedLines(session.CurrentTextPath);
        Assert.Contains(lines, line => line.Contains("important"));
        Assert.Contains(lines, line => line.Contains("fatal"));
    }

    [Fact]
    public async Task StalledWriterIsBoundedAndReservesWarningSlots()
    {
        using var session = DiagnosticLogSession.Create("test", _root);
        // Hold only the I/O gate to simulate a disk stall without a real device.
        object sink = typeof(DiagnosticLogSession).GetField("_sinkGate",
            System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)!
            .GetValue(session)!;
        lock (sink)
        {
            for (int i = 0; i < 1500; i++)
                session.Write(DiagnosticLevel.Debug, "test", "debug", $"debug {i}");
            Assert.InRange(session.DroppedRecords, 1019L, 1020L);
            session.Write(DiagnosticLevel.Warning, "test", "important", "preserved");
        }
        await session.FlushAsync().WaitAsync(TimeSpan.FromSeconds(5));
        string[] lines = ReadSharedLines(session.CurrentTextPath);
        Assert.Contains("preserved", lines[^1]);
        Assert.Equal(1501L, session.DroppedRecords + lines.Length);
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
