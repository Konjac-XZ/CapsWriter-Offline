using System.Diagnostics;
using CapsWriter.Diagnostics;
using Vortice.Multimedia;
using Vortice.XAudio2;

namespace CapsWriter_WinUI.Services;

/// <summary>One shared mixer, with an independent voice for each playback.</summary>
public sealed class FeedbackSoundPlayer : IDisposable
{
    private readonly Dictionary<string, Sound> _sounds = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<IXAudio2SourceVoice, Request> _active = new();
    // Serialize engine operations only. Never wait for a sound to finish before starting another.
    private readonly FeedbackQueue _commands = new();
    private IXAudio2? _engine;
    private IXAudio2MasteringVoice? _output;

    public FeedbackSoundPlayer()
    {
        Load("start", "SpeechOn.wav");
        Load("stop", "SpeechOff.wav");
        Load("cancel", "SpeechDisambiguation.wav");
        Load("success", "bubble.wav");
        _ = Task.Run(RunAsync);
    }

    private void Load(string cue, string fileName)
    {
        try
        {
            using var stream = new SoundStream(File.OpenRead(
                Path.Combine(AppContext.BaseDirectory, "Assets", "Feedback", fileName)));
            var data = new byte[checked((int)stream.Length)];
            stream.ReadExactly(data);
            var format = stream.Format ?? throw new InvalidDataException(fileName);
            _sounds[cue] = new(format, new AudioBuffer(data, BufferFlags.EndOfStream));
        }
        catch (Exception error)
        {
            WinUiDiagnostics.Log(DiagnosticLevel.Error, "audio.load_failed", $"{cue}: {error}");
        }
    }

    public bool TryPlay(string cue, string? feedbackId = null, int volume = 100)
    {
        var request = new Request(cue, feedbackId ?? Guid.NewGuid().ToString("N"),
            Stopwatch.GetTimestamp(), Math.Clamp(volume, 0, 100));
        if (request.Volume == 0)
        {
            request.Log("audio.dropped", "muted");
            return true;
        }
        if (!_sounds.TryGetValue(cue, out var sound))
        {
            request.Log("audio.dropped", "missing_asset");
            return false;
        }
        request.Log("audio.queued");
        if (_commands.TryPlay(() => Play(request, sound)))
        {
            return true;
        }
        request.Log("audio.dropped", _commands.Closed ? "disposed" : "queue_full");
        return false;
    }

    private async Task RunAsync()
    {
        try
        {
            // Warm the output on the worker so first use doesn't block the event reader.
            try { EnsureOutput(); }
            catch (Exception error)
            {
                Reset("initialization_failed");
                WinUiDiagnostics.Log(DiagnosticLevel.Warning, "audio.init_failed", error.ToString());
            }
            await _commands.RunAsync(() =>
            {
                WinUiDiagnostics.Log(DiagnosticLevel.Warning, "audio.callback_overflow",
                    "Resetting the mixer to release voices after callback overflow");
                Reset("callback_overflow");
            }).ConfigureAwait(false);
        }
        catch (Exception error)
        {
            WinUiDiagnostics.Log(DiagnosticLevel.Error, "audio.worker_failed", error.ToString());
        }
        finally
        {
            _commands.Close();
            Reset("disposed");
            foreach (var sound in _sounds.Values)
            {
                sound.Buffer.Dispose();
            }
        }
    }

    private void EnsureOutput()
    {
        if (_output is not null) return;
        var engine = _engine = XAudio2.XAudio2Create();
        engine.CriticalError += (_, error) => _commands.Notify(() =>
        {
            if (_engine != engine) return;
            WinUiDiagnostics.Log(DiagnosticLevel.Error, "audio.device_failed", $"XAudio2: {error}");
            Reset("device_failed");
        });
        _output = engine.CreateMasteringVoice();
    }

    private void Play(Request request, Sound sound)
    {
        IXAudio2SourceVoice? voice = null;
        try
        {
            if (_active.Count >= 16)
            {
                request.Log("audio.dropped", "voice_limit");
                return;
            }
            EnsureOutput();
            if (_commands.Closed) return;
            // Device wake can stall initialization. Don't replay obsolete feedback in a burst.
            if (Stopwatch.GetElapsedTime(request.EnqueuedAt) > TimeSpan.FromMilliseconds(500))
            {
                request.Log("audio.dropped", "expired");
                return;
            }
            voice = _engine!.CreateSourceVoice(sound.Format, true);
            _active.Add(voice, request);
            // Each cue can overlap another one at a different gain.
            voice.SetVolume(request.Volume / 100f, 0).CheckError();
            // DestroyVoice must run off the audio callback thread.
            voice.BufferStart += _ => Post(voice, "audio.play_started");
            voice.BufferEnd += _ => Post(voice, "audio.play_completed");
            voice.VoiceError += error => Post(voice, "audio.play_failed", error.Result.ToString());
            voice.SubmitSourceBuffer(sound.Buffer, null).CheckError();
            voice.Start().CheckError();
            request.Log("audio.submitted");
        }
        catch (Exception error)
        {
            if (voice is not null) Release(voice);
            if (_output is null) Reset("initialization_failed");
            request.Log("audio.play_failed", error.Message);
            WinUiDiagnostics.Log(DiagnosticLevel.Error, "audio.native_cue_failed", $"{request.Cue}: {error}");
        }
    }

    private void Post(IXAudio2SourceVoice voice, string stage, string? reason = null)
    {
        long timestamp = Stopwatch.GetTimestamp();
        _commands.Notify(() =>
        {
            if (!_active.TryGetValue(voice, out var request)) return;
            request.Log(stage, reason, timestamp);
            if (stage == "audio.play_failed")
            {
                WinUiDiagnostics.Log(DiagnosticLevel.Error, "audio.native_cue_failed",
                    $"{request.Cue} ({request.Id}): {reason}");
            }
            if (stage != "audio.play_started") Release(voice);
        });
    }

    private void Release(IXAudio2SourceVoice voice)
    {
        _active.Remove(voice);
        try { voice.DestroyVoice(); }
        finally { voice.Dispose(); }
    }

    private void Reset(string reason)
    {
        foreach (var voice in _active.Keys.ToArray())
        {
            _active[voice].Log("audio.interrupted", reason);
            try { Release(voice); }
            catch (Exception error)
            {
                WinUiDiagnostics.Log(DiagnosticLevel.Warning, "audio.voice_release_failed", error.ToString());
            }
        }
        _output?.DestroyVoice();
        _output?.Dispose();
        _output = null;
        _engine?.Dispose();
        _engine = null;
    }

    public void Dispose() => _commands.Close();

    private sealed record Sound(WaveFormat Format, AudioBuffer Buffer);

    private sealed record Request(string Cue, string Id, long EnqueuedAt, int Volume)
    {
        public void Log(string stage, string? reason = null, long? timestamp = null)
        {
            long ticks = timestamp ?? Stopwatch.GetTimestamp();
            FeedbackTiming.Log(Id, stage, new()
            {
                ["cue"] = Cue,
                ["volume"] = Volume,
                ["reason"] = reason,
                ["observed_monotonic_ms"] = FeedbackTiming.MonotonicMilliseconds(ticks),
                ["elapsed_ms"] = Stopwatch.GetElapsedTime(EnqueuedAt, ticks).TotalMilliseconds,
            });
        }
    }
}
