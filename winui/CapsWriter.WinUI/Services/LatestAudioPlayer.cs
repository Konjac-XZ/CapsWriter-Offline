using Microsoft.UI.Dispatching;
using Windows.Media.Core;
using Windows.Media.Playback;

namespace CapsWriter_WinUI.Services;

// All state changes (including media events) run on the UI dispatcher.
// Each playback owns its player, so a late callback cannot stop a newer one.
public sealed class LatestAudioPlayer : IDisposable
{
    private MediaPlayer? _player;
    private FileStream? _snapshot;
    private MediaSource? _source;
    private CancellationTokenSource? _opening;
    private bool _disposed;

    public event EventHandler<bool>? PlaybackStateChanged;
    public event EventHandler<string>? PlaybackFailed;
    public bool IsPlaying => _player is not null || _opening is not null;

    public async Task<bool> ToggleAsync(
        PythonServiceClient client, CancellationToken cancellationToken = default)
    {
        ObjectDisposedException.ThrowIf(_disposed, this);
        if (IsPlaying)
        {
            Stop();
            return false;
        }

        var dispatcher = DispatcherQueue.GetForCurrentThread();
        using var opening = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        _opening = opening;
        FileStream? snapshot = null;
        try
        {
            PlaybackStateChanged?.Invoke(this, true);
            string? path = await client.GetLatestAudioPathAsync(opening.Token);
            opening.Token.ThrowIfCancellationRequested();
            if (string.IsNullOrWhiteSpace(path))
                throw new FileNotFoundException("没有可播放的最近录音");
            snapshot = await PlaybackSnapshot.CopyAsync(path, opening.Token);
            opening.Token.ThrowIfCancellationRequested();
            var player = _player = new MediaPlayer();
            _snapshot = snapshot;
            snapshot = null;
            player.CommandManager.IsEnabled = false;
            player.AudioCategory = MediaPlayerAudioCategory.Media;
            player.MediaEnded += (_, _) => dispatcher.TryEnqueue(() => Finish(player));
            player.MediaFailed += (_, args) =>
            {
                string error = args.ErrorMessage;
                dispatcher.TryEnqueue(() => Finish(player, error));
            };
            _source = MediaSource.CreateFromStream(_snapshot.AsRandomAccessStream(), PlaybackSnapshot.ContentType(path));
            player.Source = _source;
            player.Play();
            _opening = null;
            return true;
        }
        catch (OperationCanceledException) when (opening.IsCancellationRequested)
        {
            return false;
        }
        finally
        {
            snapshot?.Dispose();
            if (ReferenceEquals(_opening, opening)) Stop();
        }
    }

    private void Finish(MediaPlayer player, string? error = null)
    {
        if (!ReferenceEquals(_player, player)) return;
        Stop();
        if (error is not null) PlaybackFailed?.Invoke(this, error);
    }

    public void Stop()
    {
        var pending = _opening;
        _opening = null;
        pending?.Cancel();
        var player = _player;
        _player = null;
        MediaSource? source = _source;
        _source = null;
        FileStream? snapshot = _snapshot;
        _snapshot = null;
        try
        {
            player?.Dispose();
        }
        finally
        {
            try { source?.Dispose(); }
            finally { snapshot?.Dispose(); }
            PlaybackStateChanged?.Invoke(this, false);
        }
    }

    public void Dispose()
    {
        _disposed = true;
        Stop();
    }
}
