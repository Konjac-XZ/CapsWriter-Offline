using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;
using CapsWriter_WinUI.Services;

namespace CapsWriter_WinUI;

// Small layered edge windows keep the desktop clickable, including across
// process boundaries, without allocating a monitor-sized animation surface.
internal sealed class ScreenGlowOverlay : IDisposable
{
    private const double FadeInSeconds = 0.12;
    private const double FadeOutSeconds = 0.132;
    private const double StageColorBlend = 0.2;
    private static readonly (int R, int G, int B)[] ListeningColors =
        [(52, 140, 255), (135, 74, 255), (255, 66, 176), (255, 135, 72), (255, 72, 147), (86, 92, 255)];
    private static readonly (int R, int G, int B)[] TranscribingColors =
        [(240, 185, 56), (255, 214, 92), (104, 149, 230), (255, 202, 72), (235, 161, 51), (159, 117, 211)];
    private static readonly (int R, int G, int B)[] RetrievingColors =
        [(35, 126, 230), (74, 170, 255), (157, 105, 220), (49, 144, 245), (77, 195, 236), (90, 113, 225)];
    private static readonly (int R, int G, int B)[] PolishingColors =
        [(36, 162, 107), (83, 203, 145), (68, 151, 225), (49, 182, 122), (115, 214, 156), (83, 182, 192)];
    private static readonly (int R, int G, int B)[] TranslatingColors =
        [(139, 91, 211), (179, 120, 237), (74, 151, 235), (156, 100, 223), (209, 118, 196), (132, 108, 230)];
    private readonly DispatcherTimer _timer = new() { Interval = TimeSpan.FromMilliseconds(16) };
    private readonly List<EdgeSurface> _edges = [];
    private (nint Monitor, int Left, int Top, int Right, int Bottom, uint Dpi)? _surfaceLayout;
    private readonly Stopwatch _clock = new();
    private readonly int[] _palette = new int[1024];
    private double _level;
    private double _opacity;
    private double _fadeProgress;
    private long _lastRenderTimestamp;
    private long _lastPaletteTimestamp;
    private readonly (double R, double G, double B)[] _colors = new (double, double, double)[6];
    private (int R, int G, int B)[] _targetColors = ListeningColors;
    private string _stage = "listening";
    private bool _visible;
    private bool _disposed;
    private bool _firstRenderPending;
    private string? _firstVisibleFrameFeedbackId;
    private readonly LightingEffectsSettings _settings;

    public ScreenGlowOverlay(LightingEffectsSettings settings)
    {
        _settings = settings;
        _settings.Changed += Settings_Changed;
        _timer.Tick += Render;
    }

    private void Settings_Changed(object? sender, EventArgs args)
    {
        if (!_settings.Current.Enabled)
        {
            Hide();
            if (!_timer.IsEnabled) ClearEdges();
            return;
        }
        foreach (EdgeSurface edge in _edges) edge.SetWidth(_settings.Current.Width);
        _lastPaletteTimestamp = 0;
    }

    public void ShowAtCursor()
    {
        GetCursorPos(out NativePoint cursor);
        ShowOnMonitor(MonitorFromPoint(cursor, 2));
    }

    public void ShowOnMonitor(nint monitor, string? feedbackId = null)
    {
        if (_disposed || !_settings.Current.Enabled)
        {
            if (feedbackId is not null)
            {
                FeedbackTiming.Log(feedbackId, "glow_skipped", new()
                {
                    ["reason"] = _disposed ? "disposed" : "disabled",
                });
            }
            return;
        }
        long preparationStarted = feedbackId is null ? 0 : Stopwatch.GetTimestamp();
        MonitorInfo info = new() { Size = Marshal.SizeOf<MonitorInfo>() };
        if (!GetMonitorInfo(monitor, ref info))
        {
            throw new Win32Exception(Marshal.GetLastWin32Error());
        }
        if (GetDpiForMonitor(monitor, 0, out uint dpi, out _) != 0) dpi = 96;
        NativeRect bounds = info.Monitor;
        var layout = (monitor, bounds.Left, bounds.Top, bounds.Right, bounds.Bottom, dpi);
        bool reusedSurfaces = _surfaceLayout == layout;
        if (_visible && reusedSurfaces)
        {
            FeedbackTiming.Log(feedbackId, "glow_already_visible");
            return;
        }
        if (!reusedSurfaces)
        {
            PrepareEdges(bounds, dpi);
            _surfaceLayout = layout;
        }
        else if (_timer.IsEnabled)
        {
            // A new recording can begin before the previous fade-out finishes.
            foreach (EdgeSurface edge in _edges) edge.Hide();
        }

        _visible = true;
        _level = 0;
        _opacity = 0;
        _fadeProgress = 0;
        _lastPaletteTimestamp = 0;
        for (int i = 0; i < _colors.Length; i++)
        {
            var color = _targetColors[i];
            _colors[i] = (color.R, color.G, color.B);
        }
        _clock.Restart();
        _lastRenderTimestamp = Stopwatch.GetTimestamp();
        _firstVisibleFrameFeedbackId = feedbackId;
        if (!_firstRenderPending)
        {
            _firstRenderPending = true;
            CompositionTarget.Rendering += RenderFirstFrame;
        }
        // Hidden windows may not receive a XAML rendering callback. The
        // existing animation timer can submit the first frame in that case.
        _timer.Start();
        if (feedbackId is not null)
        {
            FeedbackTiming.Log(feedbackId, "glow_surfaces_ready", new()
            {
                ["elapsed_ms"] = Stopwatch.GetElapsedTime(preparationStarted, _lastRenderTimestamp).TotalMilliseconds,
                ["reused_surfaces"] = reusedSurfaces,
            });
        }
    }

    private void PrepareEdges(NativeRect bounds, uint dpi)
    {
        ClearEdges();
        int width = bounds.Right - bounds.Left;
        int height = bounds.Bottom - bounds.Top;
        double scale = dpi / 96.0;
        int depth = Math.Min((int)(256 * scale), Math.Min(width, height) / 2);
        try
        {
            _edges.Add(new EdgeSurface(bounds, 0, 0, width, depth, scale));
            _edges.Add(new EdgeSurface(bounds, 0, height - depth, width, depth, scale));
            _edges.Add(new EdgeSurface(bounds, 0, depth, depth, height - 2 * depth, scale));
            _edges.Add(new EdgeSurface(bounds, width - depth, depth, depth, height - 2 * depth, scale));
            foreach (EdgeSurface edge in _edges) edge.SetWidth(_settings.Current.Width);
        }
        catch
        {
            ClearEdges();
            throw;
        }
    }

    public void SetLevel(double level) => _level = Math.Clamp(level, 0, 1);

    public void SetStage(string stage)
    {
        if (_stage == stage) return;
        _stage = stage;
        // Keep flowing accent colors; most stops emphasize the current stage.
        _targetColors = stage switch
        {
            "transcribing" => TranscribingColors,
            "retrieving" => RetrievingColors,
            "polishing" => PolishingColors,
            "translating" => TranslatingColors,
            _ => ListeningColors,
        };
        _level = 0;
        _lastPaletteTimestamp = 0;
    }

    public void Hide()
    {
        if (!_visible) return;
        _visible = false;
        _firstVisibleFrameFeedbackId = null;
        CancelFirstRender();
        _lastRenderTimestamp = Stopwatch.GetTimestamp();
    }

    private void RenderFirstFrame(object? sender, object args)
    {
        if (!_firstRenderPending) return;
        _timer.Stop();
        _timer.Start();
        Render(sender, args);
    }

    private void CancelFirstRender()
    {
        if (!_firstRenderPending) return;
        _firstRenderPending = false;
        CompositionTarget.Rendering -= RenderFirstFrame;
    }

    private void Render(object? sender, object args)
    {
        LightingEffectsPreferences settings = _settings.Current;
        long now = Stopwatch.GetTimestamp();
        double elapsed = _lastRenderTimestamp == 0 ? 0
            : Stopwatch.GetElapsedTime(_lastRenderTimestamp, now).TotalSeconds;
        bool firstRender = _firstRenderPending;
        if (firstRender)
        {
            CancelFirstRender();
            // A rendering callback can arrive almost immediately. Advance by
            // one nominal animation step so the first submission has alpha.
            elapsed = Math.Max(elapsed, _timer.Interval.TotalSeconds);
        }
        _lastRenderTimestamp = now;
        _fadeProgress = Math.Clamp(_fadeProgress + elapsed * settings.FadeSpeed
            * (_visible ? 1 / FadeInSeconds : -1 / FadeOutSeconds), 0, 1);
        _opacity = _fadeProgress * _fadeProgress * (3 - 2 * _fadeProgress);
        if (!_visible && _fadeProgress == 0)
        {
            _timer.Stop();
            _clock.Stop();
            foreach (EdgeSurface edge in _edges) edge.Hide();
            if (!settings.Enabled) ClearEdges();
            return;
        }
        double time = _clock.Elapsed.TotalSeconds;
        double stageBlend = 1 - Math.Pow(1 - StageColorBlend, elapsed / 0.033 * settings.StageSpeed);
        for (int i = 0; i < _colors.Length; i++)
        {
            var current = _colors[i];
            var target = _targetColors[i];
            _colors[i] = (current.R + (target.R - current.R) * stageBlend,
                          current.G + (target.G - current.G) * stageBlend,
                          current.B + (target.B - current.B) * stageBlend);
        }
        // Preserve the color-state integration above on every tick, but only
        // build the palette when its pixels will actually be consumed.
        bool refreshPixels = _lastPaletteTimestamp == 0
            || Stopwatch.GetElapsedTime(_lastPaletteTimestamp, now).TotalMilliseconds >= 33;
        if (refreshPixels)
        {
            for (int i = 0; i < _palette.Length; i++)
            {
                double position = (i / (double)_palette.Length + time * 0.075) * _colors.Length;
                int index = (int)position;
                double blend = position - index;
                blend = blend * blend * (3 - 2 * blend);
                var a = _colors[index % _colors.Length];
                var b = _colors[(index + 1) % _colors.Length];
                int r = (int)(a.R + (b.R - a.R) * blend);
                int g = (int)(a.G + (b.G - a.G) * blend);
                int blue = (int)(a.B + (b.B - a.B) * blend);
                _palette[i] = (r << 16) | (g << 8) | blue;
            }
        }
        double intensity = _opacity * settings.Brightness / 100
            * Math.Clamp(0.88 + 0.16 * _level + 0.1 * Math.Sin(time * 2.4), 0, 1);
        if (firstRender)
        {
            // Keep the first native frame nontransparent after alpha
            // quantization, even at the lowest brightness and fade speed.
            intensity = Math.Max(intensity, 1.0 / byte.MaxValue);
        }
        // Color textures update at 30 Hz; native surface opacity updates at 60 Hz.
        // Fading does not need to regenerate and copy every pixel each frame.
        if (refreshPixels) _lastPaletteTimestamp = now;
        foreach (EdgeSurface edge in _edges)
        {
            bool submitted = edge.Draw(_palette, intensity, refreshPixels);
            if (submitted && _firstVisibleFrameFeedbackId is string feedbackId)
            {
                _firstVisibleFrameFeedbackId = null;
                FeedbackTiming.Log(feedbackId, "glow_first_nontransparent_frame_submitted");
            }
        }
    }

    private void ClearEdges()
    {
        foreach (EdgeSurface edge in _edges)
        {
            edge.Dispose();
        }
        _edges.Clear();
        _surfaceLayout = null;
    }

    public void Dispose()
    {
        if (_disposed) return;
        _disposed = true;
        _settings.Changed -= Settings_Changed;
        CancelFirstRender();
        _timer.Stop();
        _timer.Tick -= Render;
        ClearEdges();
    }

    private sealed class EdgeSurface : IDisposable
    {
        private nint _window;
        private nint _dc;
        private nint _bitmap;
        private nint _oldBitmap;
        private nint _bits;
        private readonly NativePoint _position;
        private readonly NativeSize _size;
        private int[] _pixels = [];
        private ScreenGlowPixels.Bounds _contentBounds;
        private byte? _submittedAlpha;
        private bool _shown;
        private bool _pixelsDirty = true;
        private byte[] _alpha = [];
        private readonly ushort[] _colorIndices;
        private readonly float[] _horizontalDistances;
        private readonly float[] _verticalDistances;
        private double _width;

        public EdgeSurface(NativeRect bounds, int x, int y, int width, int height, double scale)
        {
            _position = new() { X = bounds.Left + x, Y = bounds.Top + y };
            _size = new() { Width = width, Height = height };
            double screenWidth = bounds.Right - bounds.Left;
            double screenHeight = bounds.Bottom - bounds.Top;
            _colorIndices = new ushort[width * height];
            _horizontalDistances = ScreenGlowPixels.GetAxisDistances(x, width, screenWidth, scale);
            _verticalDistances = ScreenGlowPixels.GetAxisDistances(y, height, screenHeight, scale);
            double perimeter = 2 * (screenWidth + screenHeight);
            for (int row = 0; row < height; row++)
            {
                double py = y + row + 0.5;
                double top = py, bottom = screenHeight - py;
                for (int column = 0; column < width; column++)
                {
                    double px = x + column + 0.5;
                    double left = px, right = screenWidth - px;
                    int pixel = row * width + column;
                    double along = top <= Math.Min(Math.Min(left, right), bottom) ? px
                        : right <= Math.Min(left, bottom) ? screenWidth + py
                        : bottom <= left ? screenWidth + screenHeight + screenWidth - px
                        : perimeter - py;
                    _colorIndices[pixel] = (ushort)((int)(along / perimeter * 1024) % 1024);
                }
            }
            try
            {
                // WS_EX_LAYERED | TRANSPARENT | TOOLWINDOW | NOACTIVATE | TOPMOST.
                _window = CreateWindowEx(0x080800A8, "STATIC", "CapsWriter screen glow", 0x80000000,
                    _position.X, _position.Y, width, height, 0, 0, 0, 0);
                if (_window == 0)
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                }
                _dc = CreateCompatibleDC(0);
                if (_dc == 0)
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                }
            }
            catch
            {
                Dispose();
                throw;
            }
        }

        public void SetWidth(double width)
        {
            if (_bitmap != 0 && _width == width) return;
            byte[] alpha = ScreenGlowPixels.BuildAlpha(_horizontalDistances, _verticalDistances, width);
            ScreenGlowPixels.Bounds bounds = ScreenGlowPixels.FindBounds(alpha, _size.Width, _size.Height);
            if (_bitmap == 0 || bounds.Width != _contentBounds.Width || bounds.Height != _contentBounds.Height)
            {
                // Allocate before replacing the selected bitmap. No intermediate
                // blank window is presented, and the HWND/z-order stay intact.
                int[] pixels = new int[bounds.Width * bounds.Height];
                BitmapInfo info = new()
                {
                    Size = 40, Width = bounds.Width, Height = -bounds.Height, Planes = 1, BitCount = 32,
                };
                nint bitmap = CreateDIBSection(_dc, ref info, 0, out nint bits, 0, 0);
                if (bitmap == 0 || bits == 0)
                {
                    int error = Marshal.GetLastWin32Error();
                    if (bitmap != 0) DeleteObject(bitmap);
                    throw new Win32Exception(error);
                }
                nint previous = SelectObject(_dc, bitmap);
                if (previous == 0 || previous == new nint(-1))
                {
                    DeleteObject(bitmap);
                    throw new InvalidOperationException("Could not select the screen glow bitmap into its device context.");
                }
                if (_bitmap == 0)
                {
                    _oldBitmap = previous;
                }
                else
                {
                    DeleteObject(_bitmap);
                }
                _bitmap = bitmap;
                _bits = bits;
                _pixels = pixels;
            }
            _alpha = alpha;
            _width = width;
            _contentBounds = bounds;
            _pixelsDirty = true;
        }

        public bool Draw(int[] palette, double intensity, bool refreshPixels)
        {
            if (refreshPixels || _pixelsDirty)
            {
                ScreenGlowPixels.Fill(_pixels, _alpha, _colorIndices, _size.Width, _contentBounds, palette);
                Marshal.Copy(_pixels, 0, _bits, _pixels.Length);
                _pixelsDirty = true;
            }
            NativePoint position = new()
            {
                X = _position.X + _contentBounds.X, Y = _position.Y + _contentBounds.Y,
            }, source = default;
            NativeSize size = new() { Width = _contentBounds.Width, Height = _contentBounds.Height };
            BlendFunction blend = new() { SourceConstantAlpha = (byte)Math.Clamp(intensity * 255, 0, 255), AlphaFormat = 1 };
            bool submittedNontransparent = false;
            if (_pixelsDirty || _submittedAlpha != blend.SourceConstantAlpha)
            {
                if (UpdateLayeredWindow(_window, 0, ref position, ref size, _dc, ref source, 0, ref blend, 2))
                {
                    _submittedAlpha = blend.SourceConstantAlpha;
                    _pixelsDirty = false;
                    submittedNontransparent = blend.SourceConstantAlpha > 0;
                }
            }
            // Raise a reused surface once per appearance, after it has pixels.
            // Animation frames must not reorder other topmost windows.
            if (!_shown && _submittedAlpha is > 0)
            {
                _shown = SetWindowPos(_window, new nint(-1), 0, 0, 0, 0, 0x0053);
            }
            return submittedNontransparent && _shown;
        }

        public void Hide()
        {
            if (!_shown) return;
            ShowWindow(_window, 0);
            _shown = false;
        }

        public void Dispose()
        {
            if (_window != 0) { DestroyWindow(_window); _window = 0; }
            if (_oldBitmap != 0 && _dc != 0) { SelectObject(_dc, _oldBitmap); _oldBitmap = 0; }
            if (_bitmap != 0) { DeleteObject(_bitmap); _bitmap = 0; }
            if (_dc != 0) { DeleteDC(_dc); _dc = 0; }
        }
    }

    [StructLayout(LayoutKind.Sequential)] private struct NativePoint { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)] private struct NativeSize { public int Width, Height; }
    [StructLayout(LayoutKind.Sequential)] private struct NativeRect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)] private struct MonitorInfo { public int Size; public NativeRect Monitor, WorkArea; public uint Flags; }
    [StructLayout(LayoutKind.Sequential)] private struct BitmapInfo
    {
        public uint Size; public int Width, Height; public ushort Planes, BitCount;
        public uint Compression, SizeImage; public int XPelsPerMeter, YPelsPerMeter;
        public uint ClrUsed, ClrImportant;
    }
    [StructLayout(LayoutKind.Sequential)] private struct BlendFunction
    {
        public byte BlendOp, BlendFlags, SourceConstantAlpha, AlphaFormat;
    }
    [DllImport("user32.dll")] private static extern bool GetCursorPos(out NativePoint point);
    [DllImport("user32.dll")] private static extern nint MonitorFromPoint(NativePoint point, uint flags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)] private static extern bool GetMonitorInfo(nint monitor, ref MonitorInfo info);
    [DllImport("shcore.dll")] private static extern int GetDpiForMonitor(nint monitor, int type, out uint x, out uint y);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)] private static extern nint CreateWindowEx(uint exStyle, string className, string title, uint style, int x, int y, int width, int height, nint parent, nint menu, nint instance, nint parameter);
    [DllImport("user32.dll")] private static extern bool DestroyWindow(nint window);
    [DllImport("user32.dll")] private static extern bool ShowWindow(nint window, int command);
    [DllImport("user32.dll")] private static extern bool SetWindowPos(nint window, nint after, int x, int y, int width, int height, uint flags);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool UpdateLayeredWindow(nint window, nint destinationDc, ref NativePoint position, ref NativeSize size, nint sourceDc, ref NativePoint source, uint colorKey, ref BlendFunction blend, uint flags);
    [DllImport("gdi32.dll")] private static extern nint CreateCompatibleDC(nint dc);
    [DllImport("gdi32.dll")] private static extern bool DeleteDC(nint dc);
    [DllImport("gdi32.dll")] private static extern nint SelectObject(nint dc, nint value);
    [DllImport("gdi32.dll")] private static extern bool DeleteObject(nint value);
    [DllImport("gdi32.dll", SetLastError = true)] private static extern nint CreateDIBSection(nint dc, ref BitmapInfo info, uint usage, out nint bits, nint section, uint offset);
}
