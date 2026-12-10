using System.Diagnostics;
using System.Threading.Channels;
using CapsWriter.Diagnostics;

namespace CapsWriter_WinUI.Services;

internal static class FeedbackTiming
{
    private static readonly Channel<Dictionary<string, object?>> Pending =
        Channel.CreateBounded<Dictionary<string, object?>>(new BoundedChannelOptions(1024)
        {
            SingleReader = true,
            FullMode = BoundedChannelFullMode.DropOldest,
        });

    static FeedbackTiming() => _ = Task.Run(WriteRecordsAsync);

    internal static void Log(
        string? feedbackId, string stage, Dictionary<string, object?>? fields = null)
    {
        if (feedbackId is null)
        {
            return;
        }

        fields ??= new();
        fields["feedback_id"] = feedbackId;
        fields["stage"] = stage;
        fields.TryAdd("observed_at_utc", DateTimeOffset.UtcNow);
        fields.TryAdd("observed_monotonic_ms", Stopwatch.GetTimestamp() * (1000.0 / Stopwatch.Frequency));
        fields["observed_thread_id"] = Environment.CurrentManagedThreadId;
        Pending.Writer.TryWrite(fields);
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
        await foreach (Dictionary<string, object?> fields in Pending.Reader.ReadAllAsync())
        {
            try
            {
                WinUiDiagnostics.Session?.Write(
                    DiagnosticLevel.Debug, "CapsWriter.WinUI", "recording.feedback_timing",
                    "Recording feedback timing", fields);
            }
            catch (Exception exception)
            {
                Debug.WriteLine($"Unable to write feedback timing: {exception.Message}");
            }
        }
    }
}
