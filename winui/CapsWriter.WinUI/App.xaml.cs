using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Data;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Navigation;
using Microsoft.UI.Dispatching;
using CapsWriter_WinUI.Services;
using CapsWriter.Diagnostics;

// To learn more about WinUI, the WinUI project structure,
// and more about our project templates, see: http://aka.ms/winui-project-info.

namespace CapsWriter_WinUI;

/// <summary>
/// Provides application-specific behavior to supplement the default Application class.
/// </summary>
public partial class App : Application
{
    private Window? _window;
    private StatusOverlayWindow? _statusOverlay;
    private StatusOverlayWindow? _keepAliveToast;
    private DispatcherQueue? _mainDispatcherQueue;
    private bool _showRequestedBeforeLaunch;
    private readonly FeedbackSoundPlayer _feedbackSoundPlayer = new();
    public PythonServiceClient ServiceClient { get; } = new();
    public LatestAudioPlayer AudioPlayer { get; } = new();
    public BluetoothRemoteService BluetoothRemote { get; } = new();
    public LightingEffectsSettings LightingEffects { get; } = new();

    /// <summary>
    /// Initializes the singleton application object.  This is the first line of authored code
    /// executed, and as such is the logical equivalent of main() or WinMain().
    /// </summary>
    public App()
    {
        InitializeComponent();
    }

    /// <summary>
    /// Invoked when the application is launched.
    /// </summary>
    /// <param name="args">Details about the launch request and process.</param>
    protected override void OnLaunched(Microsoft.UI.Xaml.LaunchActivatedEventArgs args)
    {
        MainWindow mainWindow = new();
        _window = mainWindow;
        _mainDispatcherQueue = mainWindow.DispatcherQueue;
        mainWindow.Activate();
        mainWindow.InitializeDesktopServices();
        ServiceClient.StatusOverlayReceived += ServiceClient_StatusOverlayReceived;
        ServiceClient.AudioCueReceived += ServiceClient_AudioCueReceived;
        BluetoothRemote.KeepAliveEnabledChanged += BluetoothRemote_KeepAliveEnabledChanged;
        if (BluetoothRemote.Enabled)
        {
            try
            {
                BluetoothRemote.Start();
            }
            catch (Exception exception)
            {
                ServiceClient.ReportLocalException(
                    "bluetooth_remote.start_failed",
                    "启动蓝牙遥控失败",
                    exception);
            }
        }
        else
        {
            try
            {
                BluetoothRemote.StartKeepAlive();
            }
            catch (Exception exception)
            {
                ServiceClient.ReportLocalException(
                    "bluetooth_remote.keep_alive_start_failed",
                    "启动静音音频流失败",
                    exception);
            }
        }
        bool skipBackend = args.Arguments
            .Split(' ', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .Any(argument => string.Equals(argument, "--no-backend", StringComparison.OrdinalIgnoreCase));
        if (!skipBackend && !string.Equals(
                Environment.GetEnvironmentVariable("CAPSWRITER_WINUI_NO_BACKEND"),
                "1",
                StringComparison.Ordinal))
        {
            _ = StartBackendAsync();
        }
        if (_showRequestedBeforeLaunch)
        {
            _showRequestedBeforeLaunch = false;
            mainWindow.ShowWindow();
        }
    }

    public void ShowMainWindow()
    {
        DispatcherQueue? dispatcherQueue = _mainDispatcherQueue;
        if (dispatcherQueue is null)
        {
            _showRequestedBeforeLaunch = true;
            return;
        }
        dispatcherQueue.TryEnqueue(() =>
        {
            if (_window is MainWindow mainWindow)
            {
                mainWindow.ShowWindow();
            }
        });
    }

    private void ServiceClient_StatusOverlayReceived(
        object? sender,
        Models.StatusOverlayEvent overlayEvent)
    {
        _window?.DispatcherQueue.TryEnqueue(() =>
        {
            if (_statusOverlay is null)
            {
                ServiceClient.StatusOverlayReceived -= ServiceClient_StatusOverlayReceived;
                _statusOverlay = new StatusOverlayWindow(ServiceClient);
            }
            _statusOverlay.ApplyExternalEvent(overlayEvent);
        });
    }

    private void ServiceClient_AudioCueReceived(
        object? sender,
        Models.AudioCueEvent audioCueEvent)
    {
        if (!_feedbackSoundPlayer.TryPlay(audioCueEvent.Cue))
        {
            ServiceClient.ReportLocalLog(
                $"无法播放原生提示音：{audioCueEvent.Cue}",
                "ERROR",
                "audio.native_cue_failed");
        }
    }

    private void BluetoothRemote_KeepAliveEnabledChanged(bool enabled)
    {
        string message = enabled ? "音频保活已启用" : "音频保活已释放";
        ServiceClient.ReportLocalLog(
            message,
            "INFO",
            enabled ? "bluetooth_remote.keep_alive_enabled" : "bluetooth_remote.keep_alive_disabled");
        _mainDispatcherQueue?.TryEnqueue(() =>
        {
            _keepAliveToast ??= new StatusOverlayWindow(ServiceClient, subscribeToStatus: false);
            _keepAliveToast.ShowToast(message, enabled);
        });
    }

    private async Task StartBackendAsync()
    {
        try
        {
            await ServiceClient.StartAsync();
        }
        catch (Exception exception)
        {
            DiagnosticRecord record = WinUiDiagnostics.Log(
                DiagnosticLevel.Error,
                "backend.initial_start_failed",
                "Unable to start Python backend",
                exception: exception);
            ServiceClient.ReportLocalLog(
                $"无法启动 Python 后端（事件 {record.EventId}）",
                "ERROR",
                "backend.initial_start_failed");
        }
    }

    public async Task ShutdownAsync()
    {
        ServiceClient.StatusOverlayReceived -= ServiceClient_StatusOverlayReceived;
        ServiceClient.AudioCueReceived -= ServiceClient_AudioCueReceived;
        BluetoothRemote.KeepAliveEnabledChanged -= BluetoothRemote_KeepAliveEnabledChanged;
        _statusOverlay?.Dispose();
        _statusOverlay = null;
        _keepAliveToast?.Dispose();
        _keepAliveToast = null;
        _feedbackSoundPlayer.Dispose();
        BluetoothRemote.Dispose();
        AudioPlayer.Dispose();
        await ServiceClient.DisposeAsync();
    }
}
