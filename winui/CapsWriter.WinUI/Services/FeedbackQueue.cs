using System.Threading.Channels;

namespace CapsWriter_WinUI.Services;

// Play requests cannot consume release/error slots. If even callbacks overflow,
// reset the mixer on its worker rather than leaking completed voices.
internal sealed class FeedbackQueue
{
    private readonly Channel<Action> _plays = Channel.CreateBounded<Action>(16);
    private readonly Channel<Action> _events = Channel.CreateBounded<Action>(64);
    private readonly Channel<bool> _wake = Channel.CreateBounded<bool>(1);
    private int _reset;
    public bool Closed => Volatile.Read(ref _closed) != 0;
    private int _closed;

    public bool TryPlay(Action play)
    {
        if (Closed || !_plays.Writer.TryWrite(play)) return false;
        _wake.Writer.TryWrite(true);
        return true;
    }

    public void Notify(Action callback)
    {
        if (Closed) return;
        if (!_events.Writer.TryWrite(callback)) Interlocked.Exchange(ref _reset, 1);
        _wake.Writer.TryWrite(true);
    }

    public async Task RunAsync(Action reset)
    {
        await foreach (var _ in _wake.Reader.ReadAllAsync().ConfigureAwait(false))
        {
            while (!Closed)
            {
                if (Interlocked.Exchange(ref _reset, 0) != 0) reset();
                if (!_events.Reader.TryRead(out var next) && !_plays.Reader.TryRead(out next)) break;
                next();
            }
        }
    }

    public void Close()
    {
        Interlocked.Exchange(ref _closed, 1);
        _plays.Writer.TryComplete();
        _events.Writer.TryComplete();
        _wake.Writer.TryComplete();
    }
}
