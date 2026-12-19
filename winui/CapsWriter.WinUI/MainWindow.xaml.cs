using Microsoft.UI.Windowing;
using Microsoft.UI;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.Windows.AppLifecycle;
using System.Diagnostics;
using System.Runtime.InteropServices;
using CapsWriter_WinUI.Pages;
using CapsWriter_WinUI.Services;
using CapsWriter.Diagnostics;

// To learn more about WinUI, the WinUI project structure,
// and more about our project templates, see: http://aka.ms/winui-project-info.

namespace CapsWriter_WinUI;

public sealed partial class MainWindow : Window
{
    private const int GwlpWndProc = -4;
    private const uint WmHotkey = 0x0312;
    private const uint ModControl = 0x0002;
    private const uint ModNoRepeat = 0x4000;
    private const uint VkControl = 0x11;
    private const uint VkF14 = 0x7D;
    private const uint VkF15 = 0x7E;
    private const uint VkF16 = 0x7F;
    private const int F14HotkeyId = 1;
    private const int F15HotkeyId = 2;
    private const int F16HotkeyId = 3;
    private const int DiscardReflectionHotkeyId = 4;
    private NotifyIconService? _notifyIcon;
    private bool _allowClose;
    private IntPtr _windowHandle;
    private IntPtr _originalWindowProcedure;
    private WindowProcedure? _windowProcedure;
    private DispatcherQueueTimer? _functionKeyPoller;
    private FunctionKeyFallback? _f14Fallback, _f15Fallback, _f16Fallback;
    private readonly Dictionary<int, long> _lastToggleByKey = [];

    public MainWindow()
    {
        InitializeComponent();

        ExtendsContentIntoTitleBar = true;
        SetTitleBar(AppTitleBar);
        AppWindow.TitleBar.PreferredHeightOption = TitleBarHeightOption.Tall;
        AppWindow.TitleBar.ButtonBackgroundColor = Colors.Transparent;
        AppWindow.TitleBar.ButtonInactiveBackgroundColor = Colors.Transparent;
        string iconPath = Path.Combine(AppContext.BaseDirectory, "Assets", "client-icon.ico");
        if (File.Exists(iconPath))
        {
            AppWindow.SetIcon(iconPath);
        }
        PlaceAsDesktopMonitor();
        RegisterGlobalHotkeys();
        StartFunctionKeyPoller();
        AppWindow.Closing += MainWindow_Closing;
        Closed += MainWindow_Closed;
    }

    public void InitializeDesktopServices()
    {
        if (_notifyIcon is not null)
        {
            return;
        }
        PythonServiceClient client = ((App)Application.Current).ServiceClient;
        _notifyIcon = new NotifyIconService(
            WinRT.Interop.WindowNative.GetWindowHandle(this),
            () => client.CurrentInputDevices);
        _notifyIcon.ShowRequested += ShowFromTray;
        _notifyIcon.InputDeviceRequested += deviceId => _ = SetInputDeviceFromTrayAsync(deviceId);
        _notifyIcon.ReloadProvidersRequested += () => _ = ReloadProvidersFromTrayAsync();
        _notifyIcon.RestartBackendRequested += () => _ = RestartBackendFromTrayAsync();
        _notifyIcon.RestartApplicationRequested += RestartApplicationFromTray;
        _notifyIcon.QuitRequested += QuitFromTray;
    }

    private void PlaceAsDesktopMonitor()
    {
        DisplayArea area = DisplayArea.GetFromWindowId(AppWindow.Id, DisplayAreaFallback.Primary);
        Windows.Graphics.RectInt32 workArea = area.WorkArea;
        double scale = GetDpiForWindow(WinRT.Interop.WindowNative.GetWindowHandle(this)) / 96.0;
        int width = Math.Min((int)Math.Round(720 * scale), workArea.Width - 24);
        int height = Math.Min((int)Math.Round(640 * scale), workArea.Height - 24);
        AppWindow.MoveAndResize(new Windows.Graphics.RectInt32(
            workArea.X + workArea.Width - width - 12,
            workArea.Y + workArea.Height - height - 12,
            width,
            height));
        if (AppWindow.Presenter is OverlappedPresenter presenter)
        {
            presenter.PreferredMinimumWidth = 560;
            presenter.PreferredMinimumHeight = 480;
        }
    }

    private void MainWindow_Closing(AppWindow sender, AppWindowClosingEventArgs args)
    {
        if (_allowClose)
        {
            return;
        }
        args.Cancel = true;
        sender.Hide();
    }

    private void ShowFromTray() => ShowWindow();

    internal void ShowWindow()
    {
        _notifyIcon?.EnsureIcon();
        if (AppWindow.Presenter is OverlappedPresenter presenter
            && presenter.State == OverlappedPresenterState.Minimized)
        {
            presenter.Restore();
        }
        AppWindow.Show();
        Activate();
        SetForegroundWindow(WinRT.Interop.WindowNative.GetWindowHandle(this));
    }

    private async Task SetInputDeviceFromTrayAsync(string deviceId)
    {
        PythonServiceClient client = ((App)Application.Current).ServiceClient;
        try
        {
            await client.SetInputDeviceAsync(deviceId);
        }
        catch (Exception exception)
        {
            client.ReportLocalException(
                "tray.input_device_switch_failed",
                "从托盘切换麦克风失败",
                exception);
        }
    }

    private async Task ReloadProvidersFromTrayAsync()
    {
        try
        {
            await ((App)Application.Current).ServiceClient.ReloadProvidersAsync();
            ((App)Application.Current).ServiceClient.ReportLocalLog(
                "已重载转录配置",
                "INFO",
                "provider.reload_completed");
        }
        catch (Exception exception)
        {
            ((App)Application.Current).ServiceClient.ReportLocalException(
                "provider.reload_failed",
                "重载转录配置失败",
                exception);
        }
    }

    private async Task RestartBackendFromTrayAsync()
    {
        try
        {
            await ((App)Application.Current).ServiceClient.RestartAsync();
        }
        catch (Exception exception)
        {
            ((App)Application.Current).ServiceClient.ReportLocalException(
                "backend.manual_restart_failed",
                "重启 Python 后端失败",
                exception);
        }
    }

    private void RestartApplicationFromTray()
    {
        var reason = AppInstance.Restart(string.Empty);
        ((App)Application.Current).ServiceClient.ReportLocalLog(
            $"重启 CapsWriter 失败：{reason}",
            "ERROR",
            "winui.app_restart_failed");
    }

    private void QuitFromTray()
    {
        _allowClose = true;
        Close();
    }

    private void NavView_SelectionChanged(NavigationView sender, NavigationViewSelectionChangedEventArgs args)
    {
        if (args.SelectedItem is NavigationViewItem item)
        {
            Type pageType = item.Tag switch
            {
                "home" => typeof(HomePage),
                "configuration" => typeof(ConfigurationPage),
                "regex_replacements" => typeof(RegexReplacementsPage),
                "reflection" => typeof(ReflectionPage),
                "tsf" => typeof(TsfPage),
                "bluetooth_remote" => typeof(BluetoothRemotePage),
                "settings" => typeof(SettingsPage),
                _ => throw new InvalidOperationException($"Unknown navigation item tag: {item.Tag}"),
            };
            if (NavFrame.CurrentSourcePageType != pageType)
            {
                NavFrame.Navigate(pageType);
                NavFrame.BackStack.Clear();
            }
        }
    }

    private void NavView_Loaded(object sender, RoutedEventArgs args)
    {
        // Left mode keeps expansion inline, but its default visual state is open.
        // Close it after template initialization so launches start compact.
        NavView.IsPaneOpen = false;
    }

    private async void MainWindow_Closed(object sender, WindowEventArgs args)
    {
        _allowClose = true;
        UnregisterGlobalHotkeys();
        RestoreWindowProcedure();
        _notifyIcon?.Dispose();
        if (Application.Current is App app)
        {
            await app.ShutdownAsync();
        }
    }

    private void RegisterGlobalHotkeys()
    {
        _windowHandle = WinRT.Interop.WindowNative.GetWindowHandle(this);
        _windowProcedure = MainWindowProcedure;
        _originalWindowProcedure = SetWindowLongPointer(
            _windowHandle,
            GwlpWndProc,
            Marshal.GetFunctionPointerForDelegate(_windowProcedure));
        if (_originalWindowProcedure == IntPtr.Zero)
        {
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        }
        _f14Fallback = RegisterFunctionKey(F14HotkeyId, VkF14, "F14");
        _f15Fallback = RegisterFunctionKey(F15HotkeyId, VkF15, "F15");
        _f16Fallback = RegisterFunctionKey(F16HotkeyId, VkF16, "F16");
        RegisterGlobalHotkey(DiscardReflectionHotkeyId, VkF16, "Ctrl+F16", ModControl);
    }

    private FunctionKeyFallback? RegisterFunctionKey(int id, uint key, string name) =>
        FunctionKeyFallback.Create(RegisterGlobalHotkey(id, key, name), Environment.TickCount64, IsKeyDown(key));

    private void StartFunctionKeyPoller()
    {
        if (_f14Fallback is null && _f15Fallback is null && _f16Fallback is null) return;
        _functionKeyPoller = DispatcherQueue.CreateTimer();
        _functionKeyPoller.Interval = TimeSpan.FromMilliseconds(20);
        _functionKeyPoller.IsRepeating = true;
        _functionKeyPoller.Tick += FunctionKeyPoller_Tick;
        _functionKeyPoller.Start();
    }

    private void FunctionKeyPoller_Tick(DispatcherQueueTimer sender, object args)
    {
        long now = Environment.TickCount64;
        if (_f14Fallback?.Observe(now, IsKeyDown(VkF14)) == true)
        {
            ToggleFunctionKey(F14HotkeyId, "F14", fromPoll: true);
        }
        if (_f15Fallback?.Observe(now, IsKeyDown(VkF15)) == true)
        {
            ToggleFunctionKey(F15HotkeyId, "F15", fromPoll: true);
        }
        if (_f16Fallback?.Observe(now, IsKeyDown(VkF16), IsKeyDown(VkControl)) == true)
        {
            ToggleFunctionKey(F16HotkeyId, "F16", fromPoll: true);
        }
    }

    [DllImport("user32.dll")]
    private static extern uint GetMessageTime();

    private async void ToggleFunctionKey(int id, string name, bool fromPoll)
    {
        long now = Environment.TickCount64;
        uint ageMs = fromPoll ? 0 : FunctionKeyFallback.MessageAge(now, GetMessageTime());
        if (ageMs >= BackendDeadlines.HotkeyMilliseconds) return;
        // Switching keep-alive must not suppress a different recording key.
        if (_lastToggleByKey.TryGetValue(id, out long previous) && now - previous < 200)
        {
            return;
        }
        _lastToggleByKey[id] = now;
        DateTimeOffset observedAt = DateTimeOffset.UtcNow;
        double observedMonotonicMs = Stopwatch.GetTimestamp() * (1000.0 / Stopwatch.Frequency);
        string? feedbackId = id == F15HotkeyId || id == F16HotkeyId
            ? Guid.NewGuid().ToString("N")
            : null;
        _ = Task.Run(() => WinUiDiagnostics.Log(
            DiagnosticLevel.Debug,
            fromPoll ? "keyboard.function_key_polled" : "keyboard.global_hotkey_received",
            $"Received global {name} input",
            new Dictionary<string, object?>
            {
                ["key"] = name,
                ["source"] = fromPoll ? "async_state" : "wm_hotkey",
                ["observed_at_utc"] = observedAt,
                ["observed_monotonic_ms"] = observedMonotonicMs,
                ["feedback_id"] = feedbackId,
            }));
        if (id == F14HotkeyId)
        {
            try
            {
                BluetoothRemoteService remote = ((App)Application.Current).BluetoothRemote;
                await remote.SetKeepAliveEnabledAsync();
            }
            catch (Exception exception)
            {
                WinUiDiagnostics.Log(
                    DiagnosticLevel.Error,
                    "bluetooth_remote.f14_toggle_failed",
                    "Unable to toggle the silent audio stream with F14",
                    exception: exception);
            }
        }
        else if (id == F15HotkeyId)
        {
            _ = ToggleRecordingAsync("f15", feedbackId, observedMonotonicMs - ageMs);
        }
        else if (id == F16HotkeyId)
        {
            PythonServiceClient client = ((App)Application.Current).ServiceClient;
            if (client.TranslationShortcutEnabled)
            {
                _ = ToggleRecordingAsync("f16", feedbackId, observedMonotonicMs - ageMs);
            }
            else
            {
                ShowWindow();
            }
        }
    }

    private static async Task ToggleRecordingAsync(string shortcut, string? feedbackId, double observedMs)
    {
        PythonServiceClient client = ((App)Application.Current).ServiceClient;
        try
        {
            await client.ToggleRecordingAsync(shortcut, feedbackId, observedMs);
        }
        catch (Exception exception)
        {
            client.ReportLocalException("keyboard.toggle_failed", $"录音热键 {shortcut} 执行失败", exception);
        }
    }

    private async Task DiscardReflectionAsync(IntPtr foregroundWindow)
    {
        App app = (App)Application.Current;
        PythonServiceClient client = app.ServiceClient;
        try
        {
            var result = await client.DiscardPendingCorrectionsAsync();
            int discarded = result.GetProperty("discarded").GetInt32();
            if (!_allowClose)
            {
                app.ShowReflectionToast(discarded, foregroundWindow);
            }
        }
        catch (Exception exception)
        {
            client.ReportLocalException(
                "reflection.discard_pending_shortcut_failed",
                "通过快捷键取消反思学习计划失败",
                exception);
        }
    }

    private bool RegisterGlobalHotkey(int id, uint virtualKey, string name, uint modifiers = 0)
    {
        bool registered = RegisterHotKey(_windowHandle, id, modifiers | ModNoRepeat, virtualKey);
        WinUiDiagnostics.Log(
            registered ? DiagnosticLevel.Debug : DiagnosticLevel.Warning,
            registered
                ? "keyboard.global_hotkey_registered"
                : "keyboard.global_hotkey_registration_failed",
            registered
                ? $"Registered global {name} hotkey"
                : $"Unable to register global {name} hotkey",
            new Dictionary<string, object?>
            {
                ["key"] = name,
                ["error_code"] = registered ? 0 : Marshal.GetLastWin32Error(),
            });
        return registered;
    }

    private IntPtr MainWindowProcedure(IntPtr window, uint message, IntPtr wParam, IntPtr lParam)
    {
        if (message == WmHotkey)
        {
            if (wParam == (IntPtr)F14HotkeyId)
            {
                ToggleFunctionKey(F14HotkeyId, "F14", fromPoll: false);
                return IntPtr.Zero;
            }
            if (wParam == (IntPtr)F15HotkeyId)
            {
                ToggleFunctionKey(F15HotkeyId, "F15", fromPoll: false);
                return IntPtr.Zero;
            }
            if (wParam == (IntPtr)F16HotkeyId)
            {
                ToggleFunctionKey(F16HotkeyId, "F16", fromPoll: false);
                return IntPtr.Zero;
            }
            if (wParam == (IntPtr)DiscardReflectionHotkeyId)
            {
                // Releasing Ctrl first must not turn the held F16 into a plain press.
                long now = Environment.TickCount64;
                _f16Fallback?.Observe(now, IsKeyDown(VkF16), suppressed: true);
                if (FunctionKeyFallback.MessageAge(now, GetMessageTime()) >= BackendDeadlines.HotkeyMilliseconds)
                    return IntPtr.Zero;
                _ = DiscardReflectionAsync(GetForegroundWindow());
                return IntPtr.Zero;
            }
        }
        return CallWindowProc(_originalWindowProcedure, window, message, wParam, lParam);
    }

    private void UnregisterGlobalHotkeys()
    {
        if (_functionKeyPoller is not null)
        {
            _functionKeyPoller.Stop();
            _functionKeyPoller.Tick -= FunctionKeyPoller_Tick;
            _functionKeyPoller = null;
        }
        UnregisterHotKey(_windowHandle, F14HotkeyId);
        UnregisterHotKey(_windowHandle, F15HotkeyId);
        UnregisterHotKey(_windowHandle, F16HotkeyId);
        UnregisterHotKey(_windowHandle, DiscardReflectionHotkeyId);
    }

    private static bool IsKeyDown(uint virtualKey) =>
        (GetAsyncKeyState((int)virtualKey) & 0x8000) != 0;

    private void RestoreWindowProcedure()
    {
        if (_windowHandle == IntPtr.Zero)
        {
            return;
        }
        if (_originalWindowProcedure != IntPtr.Zero)
        {
            SetWindowLongPointer(_windowHandle, GwlpWndProc, _originalWindowProcedure);
            _originalWindowProcedure = IntPtr.Zero;
        }
        _windowProcedure = null;
    }

    [UnmanagedFunctionPointer(CallingConvention.Winapi)]
    private delegate IntPtr WindowProcedure(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern uint GetDpiForWindow(IntPtr window);

    private static IntPtr SetWindowLongPointer(IntPtr window, int index, IntPtr value) =>
        IntPtr.Size == 8
            ? SetWindowLongPtr64(window, index, value)
            : new IntPtr(SetWindowLong32(window, index, value.ToInt32()));

    [DllImport("user32.dll", EntryPoint = "SetWindowLongPtrW", SetLastError = true)]
    private static extern IntPtr SetWindowLongPtr64(IntPtr window, int index, IntPtr value);

    [DllImport("user32.dll", EntryPoint = "SetWindowLongW", SetLastError = true)]
    private static extern int SetWindowLong32(IntPtr window, int index, int value);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr CallWindowProc(
        IntPtr previousWindowProcedure, IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool RegisterHotKey(
        IntPtr window,
        int id,
        uint modifiers,
        uint virtualKey);

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool UnregisterHotKey(IntPtr window, int id);

    [DllImport("user32.dll")]
    private static extern short GetAsyncKeyState(int virtualKey);

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetForegroundWindow(IntPtr window);
}
