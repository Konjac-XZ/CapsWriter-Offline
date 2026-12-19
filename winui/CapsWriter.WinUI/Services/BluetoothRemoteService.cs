using System.ComponentModel;
using System.Runtime.InteropServices;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Models;
using Microsoft.UI.Dispatching;
using Windows.Media;
using Windows.Media.Core;
using Windows.Media.Playback;
using Windows.Storage;

namespace CapsWriter_WinUI.Services;

public enum BluetoothRemoteAction
{
    F15,
    Enter,
    EnterTwice,
    CtrlEnter,
    Escape,
}

public sealed class BluetoothRemoteService : IAsyncDisposable
{
    private const string EnabledSetting = "bluetooth_remote.enabled";
    private const string KeepAliveSetting = "bluetooth_remote.keep_alive_enabled";
    private const string PlayPauseSetting = "bluetooth_remote.play_pause_action";
    private const string NextSetting = "bluetooth_remote.next_action";
    private const string PreviousSetting = "bluetooth_remote.previous_action";
    private const string DeviceSettingPrefix = "bluetooth_remote.device.";

    private readonly DispatcherQueue _dispatcherQueue;
    private readonly WasapiKeepAlive _keepAlive = new();
    private readonly MediaButtonReconnectGuard _reconnectGuard = new();
    private MediaPlayer? _player;
    private SystemMediaTransportControls? _controls;
    private string? _activeDeviceId;
    private readonly BluetoothRemoteDeviceInventory _deviceInventory;
    private string? _allowedDeviceId;
    private string? _keepAliveError;
    private string? _mediaSessionError;
    private string? _silencePath;
    private BluetoothRemoteAction _playPauseAction;
    private BluetoothRemoteAction _nextAction;
    private BluetoothRemoteAction _previousAction;
    private bool _disposed;

    public bool Enabled { get; private set; }
    public bool KeepAliveEnabled { get; private set; }
    public event Action<bool>? KeepAliveEnabledChanged;
    internal event Action? StateChanged;
    internal IReadOnlyList<BluetoothRemoteDevice> ConnectedDevices { get; private set; } = [];
    internal bool DevicesLoading { get; private set; } = true;
    internal string? DeviceListError { get; private set; }

    public bool IsActive => _controls is not null;

    public string? LastError => _keepAliveError ?? _mediaSessionError;

    public BluetoothRemoteService()
    {
        _dispatcherQueue = DispatcherQueue.GetForCurrentThread();
        _deviceInventory = new BluetoothRemoteDeviceInventory(_dispatcherQueue);
        Enabled = LoadBoolean(EnabledSetting, true);
        KeepAliveEnabled = LoadBoolean(KeepAliveSetting, true);
        _keepAlive.SetRenderEnabled(KeepAliveEnabled);
        _playPauseAction = LoadAction(PlayPauseSetting, BluetoothRemoteAction.F15);
        if (_playPauseAction != BluetoothRemoteAction.F15)
        {
            _playPauseAction = BluetoothRemoteAction.F15;
        }

        _nextAction = LoadAction(NextSetting, BluetoothRemoteAction.Enter);
        if (_nextAction is not (BluetoothRemoteAction.Enter
            or BluetoothRemoteAction.EnterTwice
            or BluetoothRemoteAction.CtrlEnter))
        {
            _nextAction = BluetoothRemoteAction.Enter;
        }

        _previousAction = LoadAction(PreviousSetting, BluetoothRemoteAction.Escape);
        if (_previousAction != BluetoothRemoteAction.Escape)
        {
            _previousAction = BluetoothRemoteAction.Escape;
        }

        _keepAlive.StateChanged += KeepAlive_StateChanged;
        _keepAlive.OutputDeviceChanged += _reconnectGuard.Suppress;
    }

    internal void Initialize()
    {
        _deviceInventory.Changed += ApplyConnectedDevices;
        _deviceInventory.Failed += DeviceInventory_Failed;
        try
        {
            _deviceInventory.Start();
        }
        catch (Exception exception)
        {
            DeviceInventory_Failed(exception);
        }
    }

    private void ApplyConnectedDevices(IReadOnlyList<BluetoothRemoteDevice> devices)
    {
        if (_disposed)
        {
            return;
        }

        DevicesLoading = false;
        DeviceListError = null;
        ConnectedDevices = devices;
        ApplyDeviceRule();
        WinUiDiagnostics.Log(
            DiagnosticLevel.Debug,
            "bluetooth_remote.devices_updated",
            "Updated connected Bluetooth devices",
            new Dictionary<string, object?>
            {
                ["connected_count"] = devices.Count,
                ["allowed_device_id"] = _allowedDeviceId,
            });
        StateChanged?.Invoke();
    }

    private void DeviceInventory_Failed(Exception exception)
    {
        if (_disposed)
        {
            return;
        }

        DevicesLoading = false;
        DeviceListError = "无法读取已连接的蓝牙设备";
        ConnectedDevices = [];
        ApplyDeviceRule();
        WinUiDiagnostics.Log(
            DiagnosticLevel.Warning,
            "bluetooth_remote.device_enumeration_failed",
            "Unable to monitor connected Bluetooth devices",
            exception: exception);
        StateChanged?.Invoke();
    }

    internal bool GetDeviceEnabled(string deviceId) => LoadBoolean(DeviceSettingPrefix + deviceId, false);

    internal void SetDeviceEnabled(string deviceId, bool enabled)
    {
        if (ConnectedDevices.Count != 1 || ConnectedDevices[0].Id != deviceId)
        {
            return;
        }

        ApplicationData.Current.LocalSettings.Values[DeviceSettingPrefix + deviceId] = enabled;
        ApplyDeviceRule();
        StateChanged?.Invoke();
    }

    private void ApplyDeviceRule()
    {
        string? allowedDeviceId = Enabled
            ? BluetoothRemoteDevicePolicy.FindAllowed(ConnectedDevices, GetDeviceEnabled)?.Id
            : null;
        if (_allowedDeviceId == allowedDeviceId)
        {
            return;
        }

        _allowedDeviceId = allowedDeviceId;
        DisposePlayer();
        _mediaSessionError = null;
        if (allowedDeviceId is not null && KeepAliveEnabled)
        {
            _keepAlive.RequestRefresh();
        }
    }

    public BluetoothRemoteAction GetAction(SystemMediaTransportControlsButton button) => button switch
    {
        SystemMediaTransportControlsButton.Play or SystemMediaTransportControlsButton.Pause =>
            _playPauseAction,
        SystemMediaTransportControlsButton.Next => _nextAction,
        SystemMediaTransportControlsButton.Previous => _previousAction,
        _ => throw new ArgumentOutOfRangeException(nameof(button)),
    };

    public void SetAction(
        SystemMediaTransportControlsButton button,
        BluetoothRemoteAction action)
    {
        string setting;
        switch (button)
        {
            case SystemMediaTransportControlsButton.Play
                when action == BluetoothRemoteAction.F15:
            case SystemMediaTransportControlsButton.Pause
                when action == BluetoothRemoteAction.F15:
                _playPauseAction = action;
                setting = PlayPauseSetting;
                break;
            case SystemMediaTransportControlsButton.Next
                when action is BluetoothRemoteAction.Enter
                    or BluetoothRemoteAction.EnterTwice
                    or BluetoothRemoteAction.CtrlEnter:
                _nextAction = action;
                setting = NextSetting;
                break;
            case SystemMediaTransportControlsButton.Previous
                when action == BluetoothRemoteAction.Escape:
                _previousAction = action;
                setting = PreviousSetting;
                break;
            default:
                throw new ArgumentOutOfRangeException(nameof(action));
        }

        SaveSetting(setting, ActionName(action));
    }

    public void SetEnabled(bool enabled)
    {
        Enabled = enabled;
        SaveSetting(EnabledSetting, enabled);
        ApplyDeviceRule();
        StateChanged?.Invoke();
    }

    private readonly SemaphoreSlim _keepAliveGate = new(1, 1);

    public async Task SetKeepAliveEnabledAsync(bool? enabled = null)
    {
        await _keepAliveGate.WaitAsync();
        try
        {
            if (!_disposed)
            {
                await ApplyKeepAliveEnabledAsync(enabled ?? !KeepAliveEnabled);
            }
        }
        finally
        {
            _keepAliveGate.Release();
        }
    }

    private async Task ApplyKeepAliveEnabledAsync(bool enabled)
    {
        if (KeepAliveEnabled == enabled)
        {
            return;
        }

        _keepAlive.SetRenderEnabled(enabled);
        try
        {
            if (enabled)
            {
                _keepAlive.Start();
            }
            else
            {
                await _keepAlive.StopAsync();
                DisposePlayer();
            }
        }
        catch
        {
            _keepAlive.SetRenderEnabled(KeepAliveEnabled);
            throw;
        }
        KeepAliveEnabled = enabled;
        _keepAliveError = null;
        _mediaSessionError = null;
        SaveSetting(KeepAliveSetting, enabled);
        WinUiDiagnostics.Log(
            DiagnosticLevel.Debug,
            "bluetooth_remote.keep_alive_enabled_changed",
            "Silent audio stream setting changed",
            new Dictionary<string, object?> { ["enabled"] = enabled });
        KeepAliveEnabledChanged?.Invoke(enabled);
        StateChanged?.Invoke();
    }

    public void StartKeepAlive()
    {
        if (KeepAliveEnabled)
        {
            _keepAlive.Start();
        }
    }

    public async ValueTask DisposeAsync()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;
        _deviceInventory.Dispose();
        _keepAlive.StateChanged -= KeepAlive_StateChanged;
        _keepAlive.OutputDeviceChanged -= _reconnectGuard.Suppress;
        await _keepAliveGate.WaitAsync();
        try
        {
            DisposePlayer();
            await _keepAlive.DisposeAsync();
        }
        finally
        {
            _keepAliveGate.Release();
        }
    }

    public static void RunSelfTest()
    {
        if (ResolveKeepAlive(new(false, null, unchecked((int)0x80004005)), null)
                != (null, "静音音频流不可用（0x80004005）")
            || ResolveKeepAlive(new(true, "output", null), null) != (null, null)
            || ResolveKeepAlive(new(true, "output", null), "remote") != ("output", null)
            || ResolveKeepAlive(new(false, "output", null), "remote") != (null, null))
        {
            throw new InvalidOperationException("Keep-alive reporting or media session eligibility is invalid.");
        }
        if (InputDeviceState.TrayLabels([
            new() { Name = "麦克风 (USB)" },
            new() { Name = "麦克风 (Realtek)" },
            new() { Name = "耳机 (Bluetooth)" },
            new() { Name = "麦克风 (USB)" },
        ]) is not ["麦克风 (USB)", "麦克风 (Realtek)", "耳机", "麦克风 (USB) #2"])
        {
            throw new InvalidOperationException("Tray microphone labels are ambiguous.");
        }

        if (!IsHandled(SystemMediaTransportControlsButton.Play)
            || !IsHandled(SystemMediaTransportControlsButton.Pause)
            || !IsHandled(SystemMediaTransportControlsButton.Next)
            || !IsHandled(SystemMediaTransportControlsButton.Previous)
            || IsHandled(SystemMediaTransportControlsButton.Stop)
            || !WasapiKeepAlive.ShouldKeepAlive(false, 1.0f)
            || !WasapiKeepAlive.ShouldKeepAlive(false, 0.001f)
            || WasapiKeepAlive.ShouldKeepAlive(false, 0.0f)
            || WasapiKeepAlive.ShouldKeepAlive(false, -1.0f)
            || WasapiKeepAlive.ShouldKeepAlive(false, float.NaN)
            || WasapiKeepAlive.ShouldKeepAlive(false, 1.001f)
            || WasapiKeepAlive.ShouldKeepAlive(true, 1.0f)
            || !WasapiKeepAlive.ShouldRender(true, false, 1.0f)
            || WasapiKeepAlive.ShouldRender(false, false, 1.0f)
            || Marshal.SizeOf<Input>() != (IntPtr.Size == 8 ? 40 : 28)
            || CreateInputs(BluetoothRemoteAction.F15) is not
                [
                { Type: 1, Data.Keyboard: { ScanCode: 0x66, Flags: 0x0008 } },
                { Type: 1, Data.Keyboard: { ScanCode: 0x66, Flags: 0x000A } },
                ]
            || CreateInputs(BluetoothRemoteAction.Enter) is not
                [
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x0008 } },
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x000A } },
                ]
            || CreateInputs(BluetoothRemoteAction.EnterTwice) is not
                [
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x0008 } },
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x000A } },
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x0008 } },
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x000A } },
                ]
            || CreateInputs(BluetoothRemoteAction.CtrlEnter) is not
                [
                { Data.Keyboard: { ScanCode: 0x1D, Flags: 0x0008 } },
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x0008 } },
                { Data.Keyboard: { ScanCode: 0x1C, Flags: 0x000A } },
                { Data.Keyboard: { ScanCode: 0x1D, Flags: 0x000A } },
                ]
            || CreateInputs(BluetoothRemoteAction.Escape) is not
                [
                { Data.Keyboard: { ScanCode: 0x01, Flags: 0x0008 } },
                { Data.Keyboard: { ScanCode: 0x01, Flags: 0x000A } },
                ])
        {
            throw new InvalidOperationException("Bluetooth remote mapping is invalid.");
        }
    }

    private void KeepAlive_StateChanged(WasapiKeepAliveState state)
    {
        _dispatcherQueue.TryEnqueue(() => ApplyKeepAliveState(state));
    }

    // WASAPI runs even when Bluetooth remote control is disabled. Only the
    // media session depends on an allowed remote.
    private static (string? PlayerDeviceId, string? Error) ResolveKeepAlive(
        WasapiKeepAliveState state, string? allowedDeviceId)
    {
        if (state.ErrorCode is int code)
        {
            return (null, $"静音音频流不可用（0x{code:X8}）");
        }
        return (state.Eligible && allowedDeviceId is not null ? state.DeviceId : null, null);
    }

    private void ApplyKeepAliveState(WasapiKeepAliveState state)
    {
        if (_disposed || !KeepAliveEnabled)
        {
            return;
        }

        bool wasActive = IsActive;
        string? previousError = LastError;
        var (playerDeviceId, error) = ResolveKeepAlive(state, _allowedDeviceId);
        if (state.ErrorCode is int errorCode && error != _keepAliveError)
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Warning,
                "bluetooth_remote.keep_alive_failed",
                "Unable to keep the default output active",
                new Dictionary<string, object?> { ["error_code"] = $"0x{errorCode:X8}" });
        }
        _keepAliveError = error;
        _mediaSessionError = null;

        if (playerDeviceId is null)
        {
            DisposePlayer();
        }
        else if (_player is null || _activeDeviceId != playerDeviceId)
        {
            DisposePlayer();
            try
            {
                CreatePlayer(playerDeviceId);
            }
            catch (Exception exception)
            {
                _mediaSessionError = exception.Message;
                WinUiDiagnostics.Log(
                    DiagnosticLevel.Warning,
                    "bluetooth_remote.media_session_failed",
                    "Unable to create the Bluetooth media session",
                    exception: exception);
                _ = RetryMediaSessionAsync();
            }
        }

        if (wasActive != IsActive || previousError != LastError)
        {
            StateChanged?.Invoke();
        }
    }

    private async Task RetryMediaSessionAsync()
    {
        await Task.Delay(1_000);
        if (!_disposed && _allowedDeviceId is not null && KeepAliveEnabled && _player is null)
        {
            _keepAlive.RequestRefresh();
        }
    }

    private void CreatePlayer(string deviceId)
    {
        _reconnectGuard.Suppress();
        MediaPlayer player = new() { IsLoopingEnabled = true, IsMuted = true };
        try
        {
            player.CommandManager.IsEnabled = false;
            SystemMediaTransportControls controls = player.SystemMediaTransportControls;
            controls.IsEnabled = true;
            controls.IsPlayEnabled = true;
            controls.IsPauseEnabled = true;
            controls.IsNextEnabled = true;
            controls.IsPreviousEnabled = true;
            controls.DisplayUpdater.Type = MediaPlaybackType.Music;
            controls.DisplayUpdater.MusicProperties.Title = "CapsWriter Remote";
            controls.DisplayUpdater.Update();
            controls.ButtonPressed += Controls_ButtonPressed;
            if (_silencePath is null)
            {
                string silencePath = Path.Combine(Path.GetTempPath(), "CapsWriter-bluetooth-remote-silence.wav");
                WriteSilenceWave(silencePath);
                _silencePath = silencePath;
            }
            player.Source = MediaSource.CreateFromUri(new Uri(_silencePath));
            controls.PlaybackStatus = MediaPlaybackStatus.Playing;
            player.Play();
            _player = player;
            _controls = controls;
            _activeDeviceId = deviceId;
            WinUiDiagnostics.Log(
                DiagnosticLevel.Debug,
                "bluetooth_remote.keep_alive_started",
                "Keeping the default output active",
                new Dictionary<string, object?> { ["device_id"] = deviceId });
        }
        catch
        {
            player.Dispose();
            throw;
        }
    }

    private void DisposePlayer()
    {
        if (_player is null)
        {
            _activeDeviceId = null;
            return;
        }

        string? deviceId = _activeDeviceId;
        if (_controls is not null)
        {
            _controls.IsEnabled = false;
            _controls.ButtonPressed -= Controls_ButtonPressed;
        }
        _player.Pause();
        _player.Source = null;
        _player.Dispose();
        _player = null;
        _controls = null;
        _activeDeviceId = null;
        WinUiDiagnostics.Log(
            DiagnosticLevel.Debug,
            "bluetooth_remote.keep_alive_released",
            "Released the default output keep-alive",
            new Dictionary<string, object?> { ["device_id"] = deviceId });
    }

    private void Controls_ButtonPressed(
        SystemMediaTransportControls sender,
        SystemMediaTransportControlsButtonPressedEventArgs args)
    {
        SystemMediaTransportControlsButton button = args.Button;
        // SMTC callbacks arrive off the UI thread. Capture their arrival-time guard
        // result so a delayed dispatcher callback cannot revive a reconnect command.
        double remaining = _reconnectGuard.RemainingMilliseconds;
        _dispatcherQueue.TryEnqueue(() => HandleMediaButton(sender, button, remaining));
    }

    private void HandleMediaButton(
        SystemMediaTransportControls sender,
        SystemMediaTransportControlsButton button,
        double remainingAtArrival)
    {
        if (_disposed || _allowedDeviceId is null || !ReferenceEquals(sender, _controls) || !IsHandled(button))
        {
            return;
        }

        if (button is SystemMediaTransportControlsButton.Play
            or SystemMediaTransportControlsButton.Pause)
        {
            double remaining = Math.Max(remainingAtArrival, _reconnectGuard.RemainingMilliseconds);
            if (remaining > 0)
            {
                WinUiDiagnostics.Log(
                    DiagnosticLevel.Debug,
                    "bluetooth_remote.reconnect_button_ignored",
                    "Ignored play/pause while the audio output is settling",
                    new Dictionary<string, object?>
                    {
                        ["button"] = button.ToString(),
                        ["device_id"] = _activeDeviceId,
                        ["remaining_ms"] = Math.Ceiling(remaining),
                    });
                return;
            }
            sender.PlaybackStatus = PlaybackStatusAfter(button);
        }

        string deviceId = _allowedDeviceId;
        BluetoothRemoteAction action = GetAction(button);
        try
        {
            SendKeys(CreateInputs(action));
            WinUiDiagnostics.Log(
                DiagnosticLevel.Trace,
                "bluetooth_remote.input_sent",
                "Bluetooth media button mapped to keyboard input",
                new Dictionary<string, object?>
                {
                    ["button"] = button.ToString(),
                    ["action"] = ActionName(action),
                    ["device_id"] = deviceId,
                });
        }
        catch (Exception exception)
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Error,
                "bluetooth_remote.input_failed",
                "Unable to send mapped Bluetooth media button input",
                new Dictionary<string, object?>
                {
                    ["button"] = button.ToString(),
                    ["action"] = ActionName(action),
                    ["device_id"] = deviceId,
                },
                exception);
        }
    }

    private static bool IsHandled(SystemMediaTransportControlsButton button) =>
        button is SystemMediaTransportControlsButton.Play
            or SystemMediaTransportControlsButton.Pause
            or SystemMediaTransportControlsButton.Next
            or SystemMediaTransportControlsButton.Previous;

    private static MediaPlaybackStatus PlaybackStatusAfter(
        SystemMediaTransportControlsButton button) =>
        button == SystemMediaTransportControlsButton.Play
            ? MediaPlaybackStatus.Playing
            : MediaPlaybackStatus.Paused;

    private static void SendKeys(Input[] inputs)
    {
        if (SendInput((uint)inputs.Length, inputs, Marshal.SizeOf<Input>()) != inputs.Length)
        {
            throw new Win32Exception(Marshal.GetLastWin32Error());
        }
    }

    private static Input[] CreateInputs(BluetoothRemoteAction action) => action switch
    {
        BluetoothRemoteAction.F15 => [Key(0x66, 0x0008), Key(0x66, 0x000A)],
        BluetoothRemoteAction.Enter => [Key(0x1C, 0x0008), Key(0x1C, 0x000A)],
        BluetoothRemoteAction.EnterTwice =>
        [
            Key(0x1C, 0x0008),
            Key(0x1C, 0x000A),
            Key(0x1C, 0x0008),
            Key(0x1C, 0x000A),
        ],
        BluetoothRemoteAction.CtrlEnter =>
        [
            Key(0x1D, 0x0008),
            Key(0x1C, 0x0008),
            Key(0x1C, 0x000A),
            Key(0x1D, 0x000A),
        ],
        BluetoothRemoteAction.Escape => [Key(0x01, 0x0008), Key(0x01, 0x000A)],
        _ => throw new ArgumentOutOfRangeException(nameof(action)),
    };

    private static Input Key(ushort scanCode, uint flags) =>
        new()
        {
            Type = 1,
            Data = new() { Keyboard = new() { ScanCode = scanCode, Flags = flags } },
        };

    private static void WriteSilenceWave(string path)
    {
        const int sampleRate = 8_000;
        const int dataLength = sampleRate * 2;
        using BinaryWriter writer = new(File.Create(path));
        writer.Write("RIFF"u8);
        writer.Write(36 + dataLength);
        writer.Write("WAVEfmt "u8);
        writer.Write(16);
        writer.Write((short)1);
        writer.Write((short)1);
        writer.Write(sampleRate);
        writer.Write(sampleRate * 2);
        writer.Write((short)2);
        writer.Write((short)16);
        writer.Write("data"u8);
        writer.Write(dataLength);
        writer.Write(new byte[dataLength]);
    }

    private static bool LoadBoolean(string key, bool fallback)
    {
        try
        {
            return ApplicationData.Current.LocalSettings.Values[key] is bool value
                ? value
                : fallback;
        }
        catch
        {
            return fallback;
        }
    }

    private static BluetoothRemoteAction LoadAction(
        string key,
        BluetoothRemoteAction fallback)
    {
        try
        {
            return ApplicationData.Current.LocalSettings.Values[key] is string value
                ? ParseAction(value) ?? fallback
                : fallback;
        }
        catch
        {
            return fallback;
        }
    }

    private static BluetoothRemoteAction? ParseAction(string value) => value switch
    {
        "f15" => BluetoothRemoteAction.F15,
        "enter" => BluetoothRemoteAction.Enter,
        "enter_twice" => BluetoothRemoteAction.EnterTwice,
        "ctrl_enter" => BluetoothRemoteAction.CtrlEnter,
        "escape" => BluetoothRemoteAction.Escape,
        _ => null,
    };

    private static string ActionName(BluetoothRemoteAction action) => action switch
    {
        BluetoothRemoteAction.F15 => "f15",
        BluetoothRemoteAction.Enter => "enter",
        BluetoothRemoteAction.EnterTwice => "enter_twice",
        BluetoothRemoteAction.CtrlEnter => "ctrl_enter",
        BluetoothRemoteAction.Escape => "escape",
        _ => throw new ArgumentOutOfRangeException(nameof(action)),
    };

    private static void SaveSetting(string key, object value)
    {
        try
        {
            ApplicationData.Current.LocalSettings.Values[key] = value;
        }
        catch (Exception exception)
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Warning,
                "bluetooth_remote.setting_save_failed",
                "Unable to persist Bluetooth remote setting",
                new Dictionary<string, object?> { ["setting"] = key },
                exception);
        }
    }

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint SendInput(uint inputCount, Input[] inputs, int inputSize);

    [StructLayout(LayoutKind.Sequential)]
    private struct Input
    {
        public uint Type;
        public InputData Data;
    }

#pragma warning disable CS0649 // Native INPUT union fields intentionally default to zero.
    [StructLayout(LayoutKind.Explicit)]
    private struct InputData
    {
        [FieldOffset(0)] public KeyboardInput Keyboard;
        [FieldOffset(0)] public MouseInput Mouse;
    }

    private struct KeyboardInput
    {
        public ushort VirtualKey;
        public ushort ScanCode;
        public uint Flags;
        public uint Time;
        public nuint ExtraInfo;
    }

    private struct MouseInput
    {
        public int X;
        public int Y;
        public uint MouseData;
        public uint Flags;
        public uint Time;
        public nuint ExtraInfo;
    }
#pragma warning restore CS0649
}
