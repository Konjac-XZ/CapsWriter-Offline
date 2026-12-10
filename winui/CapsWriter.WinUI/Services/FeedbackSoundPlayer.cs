using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Threading.Channels;
using CapsWriter.Diagnostics;

namespace CapsWriter_WinUI.Services;

/// <summary>
/// Plays preloaded WAV cues without blocking the backend event reader.
/// </summary>
public sealed class FeedbackSoundPlayer : IDisposable
{
    private const uint SndAsync = 0x0001;
    private const uint SndNodefault = 0x0002;
    private const uint SndMemory = 0x0004;

    private readonly Dictionary<string, PinnedWave> _sounds = new(StringComparer.OrdinalIgnoreCase);
    private readonly Channel<PlaybackRequest> _requests = Channel.CreateBounded<PlaybackRequest>(
        new BoundedChannelOptions(1)
        {
            SingleReader = true,
            // If playback stalls during device wake, skip cues superseded by a newer state.
            FullMode = BoundedChannelFullMode.DropOldest,
        },
        request => LogDropped(request.FeedbackId, "superseded"));
    private bool _disposed;

    public FeedbackSoundPlayer()
    {
        Load("start", "SpeechOn.wav");
        Load("stop", "SpeechOff.wav");
        Load("cancel", "SpeechDisambiguation.wav");
        Load("success", "bubble.wav");
        _ = Task.Run(PlayQueuedCuesAsync);
    }

    /// <summary>Queues a cue for playback, returning whether it was accepted.</summary>
    public bool TryPlay(string cue, string? feedbackId = null)
    {
        if (!string.Equals(cue, "start", StringComparison.OrdinalIgnoreCase))
        {
            feedbackId = null;
        }
        if (Volatile.Read(ref _disposed))
        {
            LogDropped(feedbackId, "disposed");
            return false;
        }
        if (!_sounds.TryGetValue(cue, out PinnedWave? sound))
        {
            LogDropped(feedbackId, "missing_asset");
            return false;
        }

        DateTimeOffset? observedAt = feedbackId is null ? null : DateTimeOffset.UtcNow;
        var request = new PlaybackRequest(cue, sound, feedbackId, Stopwatch.GetTimestamp());
        if (!_requests.Writer.TryWrite(request))
        {
            LogDropped(feedbackId, "disposed");
            return false;
        }
        if (feedbackId is not null)
        {
            FeedbackTiming.Log(feedbackId, "audio.queued", new()
            {
                ["observed_at_utc"] = observedAt,
                ["observed_monotonic_ms"] = request.EnqueuedAt * (1000.0 / Stopwatch.Frequency),
            });
        }
        return true;
    }

    private async Task PlayQueuedCuesAsync()
    {
        try
        {
            await foreach (PlaybackRequest request in _requests.Reader.ReadAllAsync())
            {
                if (Volatile.Read(ref _disposed))
                {
                    LogDropped(request.FeedbackId, "disposed");
                    break;
                }

                if (request.FeedbackId is not null)
                {
                    FeedbackTiming.Log(request.FeedbackId, "audio.play_started", new()
                    {
                        ["queue_wait_ms"] = Stopwatch.GetElapsedTime(request.EnqueuedAt).TotalMilliseconds,
                    });
                }
                long startedAt = Stopwatch.GetTimestamp();
                bool succeeded = PlaySound(request.Sound.Pointer, nint.Zero, SndAsync | SndNodefault | SndMemory);
                if (request.FeedbackId is not null)
                {
                    FeedbackTiming.Log(request.FeedbackId, "audio.play_returned", new()
                    {
                        ["success"] = succeeded,
                        ["call_ms"] = Stopwatch.GetElapsedTime(startedAt).TotalMilliseconds,
                    });
                }
                if (!succeeded)
                {
                    WinUiDiagnostics.Log(DiagnosticLevel.Error, "audio.native_cue_failed", $"无法播放原生提示音：{request.Cue}");
                }
            }
        }
        finally
        {
            // WinMM can still use the last pinned WAV after PlaySound returns.
            PlaySound(nint.Zero, nint.Zero, 0);
            foreach (PinnedWave sound in _sounds.Values)
            {
                sound.Dispose();
            }
        }
    }

    private static void LogDropped(string? feedbackId, string reason)
    {
        if (feedbackId is not null)
        {
            FeedbackTiming.Log(feedbackId, "audio.dropped", new() { ["reason"] = reason });
        }
    }

    private void Load(string cue, string fileName)
    {
        string path = Path.Combine(
            AppContext.BaseDirectory,
            "Assets",
            "Feedback",
            fileName);
        try
        {
            if (File.Exists(path))
            {
                _sounds[cue] = new PinnedWave(File.ReadAllBytes(path));
            }
        }
        catch (IOException)
        {
        }
        catch (UnauthorizedAccessException)
        {
        }
    }

    public void Dispose()
    {
        Volatile.Write(ref _disposed, true);
        _requests.Writer.TryComplete();
    }

    [DllImport("winmm.dll", EntryPoint = "PlaySoundW", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool PlaySound(nint sound, nint module, uint flags);

    private readonly record struct PlaybackRequest(
        string Cue, PinnedWave Sound, string? FeedbackId, long EnqueuedAt);

    private sealed class PinnedWave : IDisposable
    {
        private GCHandle _handle;

        public PinnedWave(byte[] bytes)
        {
            _handle = GCHandle.Alloc(bytes, GCHandleType.Pinned);
        }

        public nint Pointer => _handle.AddrOfPinnedObject();

        public void Dispose()
        {
            if (_handle.IsAllocated)
            {
                _handle.Free();
            }
        }
    }
}
