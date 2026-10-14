namespace CapsWriter_WinUI.Services;

internal sealed class MediaButtonReconnectGuard(TimeProvider? timeProvider = null)
{
    internal const int SettlingMilliseconds = 5_000;

    private readonly TimeProvider _timeProvider = timeProvider ?? TimeProvider.System;
    private readonly object _sync = new();
    private long? _lastTransition;

    public void Suppress()
    {
        lock (_sync)
        {
            _lastTransition = _timeProvider.GetTimestamp();
        }
    }

    public double RemainingMilliseconds
    {
        get
        {
            lock (_sync)
            {
                return _lastTransition is long transition
                    ? Math.Max(0, SettlingMilliseconds
                        - _timeProvider.GetElapsedTime(transition).TotalMilliseconds)
                    : 0;
            }
        }
    }
}
