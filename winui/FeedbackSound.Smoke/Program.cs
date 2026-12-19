using System.Collections.Concurrent;
using CapsWriter_WinUI.Services;

// Audible integration check. Requires a working default Windows audio endpoint.
using var player = new FeedbackSoundPlayer();
string[] cues = ["start", "stop", "success", "cancel", "start"];
for (int i = 0; i < cues.Length; i++)
{
    if (!player.TryPlay(cues[i], i.ToString())) return 1;
    await Task.Delay(40);
}
await Task.Delay(1600);
var events = FeedbackTiming.Events.ToArray();
for (int i = 0; i < cues.Length; i++)
{
    var stages = events.Where(e => e.Id == i.ToString()).Select(e => e.Stage);
    if (!stages.SequenceEqual(["audio.queued", "audio.submitted", "audio.play_started", "audio.play_completed"]))
        return 1;
}
return events.Single(e => e is ("4", "audio.play_started", _)).Time <
       events.Single(e => e is ("0", "audio.play_completed", _)).Time ? 0 : 1;

static class FeedbackTiming
{
    public static readonly ConcurrentQueue<(string Id, string Stage, double Time)> Events = new();
    public static double MonotonicMilliseconds(long ticks) => ticks * 1000d / System.Diagnostics.Stopwatch.Frequency;
    public static void Log(string id, string stage, Dictionary<string, object?> fields)
    {
        Events.Enqueue((id, stage, (double)fields["observed_monotonic_ms"]!));
        Console.WriteLine($"{id} {fields["cue"]} {stage} {fields["elapsed_ms"]:F1}ms {fields["reason"]}");
    }
}

namespace CapsWriter.Diagnostics
{
    enum DiagnosticLevel { Warning, Error }
    static class WinUiDiagnostics
    {
        public static void Log(DiagnosticLevel level, string name, string message) =>
            Console.Error.WriteLine($"{level} {name} {message}");
    }
}
