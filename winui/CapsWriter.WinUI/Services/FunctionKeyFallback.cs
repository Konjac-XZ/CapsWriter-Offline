using CapsWriter.Diagnostics;

namespace CapsWriter_WinUI.Services;

// One source per key. WM_HOTKEY has a timestamp, GetAsyncKeyState only
// samples the current level and cannot date a press after a dispatcher gap.
internal sealed class FunctionKeyFallback
{
    private long _observed;
    private bool _held;

    private FunctionKeyFallback(long now, bool held) => (_observed, _held) = (now, held);

    public static FunctionKeyFallback? Create(bool registered, long now, bool held) =>
        registered ? null : new(now, held);

    public static uint MessageAge(long now, uint posted) => unchecked((uint)now - posted);

    public bool Observe(long now, bool down, bool suppressed = false)
    {
        bool pressed = down && !_held && !suppressed &&
            now - _observed < BackendDeadlines.HotkeyMilliseconds;
        (_observed, _held) = (now, down);
        return pressed;
    }
}
