using System.Diagnostics;
using System.Threading.Channels;
using CapsWriter.Diagnostics;

namespace CapsWriter_WinUI.Services;

internal static class FeedbackTiming
{
    private static readonly Channel<PendingRecord> Pending =
        Channel.CreateBounded<PendingRecord>(new BoundedChannelOptions(1024)
        {
            SingleReader = true,
            FullMode = BoundedChannelFullMode.DropOldest,
        });

    static FeedbackTiming() => _ = Task.Run(WriteRecordsAsync);

    internal static void Log(
        string? feedbackId, string stage, Dictionary<string, object?>? fields = null) =>
        Enqueue(feedbackId, stage, fields);

    internal static void SampleProcessMemory(string? feedbackId, string stage, Process backend) =>
        Enqueue(feedbackId, stage, fields: null, backend: backend);

    private static void Enqueue(
        string? feedbackId, string stage, Dictionary<string, object?>? fields, Process? backend = null)
    {
        if (feedbackId is null)
        {
            return;
        }

        fields ??= new();
        long observedTicks = Stopwatch.GetTimestamp();
        fields["feedback_id"] = feedbackId;
        fields["stage"] = stage;
        fields.TryAdd("observed_at_utc", DateTimeOffset.UtcNow);
        fields.TryAdd("observed_monotonic_ms", MonotonicMilliseconds(observedTicks));
        fields["observed_thread_id"] = Environment.CurrentManagedThreadId;
        Pending.Writer.TryWrite(new(fields, observedTicks, backend));
    }

    internal static void LogReceived(string? feedbackId, string stage, double? emittedAt)
    {
        if (feedbackId is null)
        {
            return;
        }

        DateTimeOffset receivedAt = DateTimeOffset.UtcNow;
        Log(feedbackId, stage, new()
        {
            ["observed_at_utc"] = receivedAt,
            ["emitted_at_unix_s"] = emittedAt,
            ["emit_to_receive_ms"] = emittedAt is double seconds
                ? (receivedAt - DateTimeOffset.UnixEpoch).TotalMilliseconds - seconds * 1000
                : null,
        });
    }

    private static async Task WriteRecordsAsync()
    {
        await foreach (PendingRecord record in Pending.Reader.ReadAllAsync())
        {
            try
            {
                if (WinUiDiagnostics.Session is not DiagnosticLogSession session)
                {
                    continue;
                }

                if (record.Backend is Process backend)
                {
                    record.Fields["sample_queue_wait_ms"] = Stopwatch.GetElapsedTime(record.ObservedTicks).TotalMilliseconds;
                    record.Fields["sample_thread_id"] = Environment.CurrentManagedThreadId;
                    using Process winui = Process.GetCurrentProcess();
                    record.Fields["winui"] = FeedbackProcessMemory.Sample(winui);
                    record.Fields["backend"] = FeedbackProcessMemory.Sample(backend);
                }
                session.Write(
                    DiagnosticLevel.Debug, "CapsWriter.WinUI", "recording.feedback_timing",
                    "Recording feedback timing", record.Fields);
            }
            catch (Exception exception)
            {
                Debug.WriteLine($"Unable to write feedback timing: {exception.Message}");
            }
        }
    }

    internal static double MonotonicMilliseconds(long ticks) => ticks * (1000.0 / Stopwatch.Frequency);

    private readonly record struct PendingRecord(
        Dictionary<string, object?> Fields, long ObservedTicks, Process? Backend);
}
