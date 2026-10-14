using System.Runtime.InteropServices;

namespace CapsWriter_WinUI.Services;

internal readonly record struct WasapiKeepAliveState(
    bool Eligible,
    string? DeviceId,
    int? ErrorCode);

internal sealed class WasapiKeepAlive : IDisposable
{
    private readonly AutoResetEvent _changed = new(false);
    private readonly ManualResetEvent _stop = new(false);
    private readonly object _stateLock = new();
    private Thread? _thread;
    private WasapiKeepAliveState? _lastState;
    private bool _disposed;
    private volatile bool _renderEnabled = true;

    public event Action<WasapiKeepAliveState>? StateChanged;
    public event Action? OutputDeviceChanged;

    public void SetRenderEnabled(bool enabled)
    {
        _renderEnabled = enabled;
        RequestRefresh();
    }

    public void Start()
    {
        ObjectDisposedException.ThrowIf(_disposed, this);
        if (_thread is not null)
        {
            return;
        }

        _stop.Reset();
        lock (_stateLock)
        {
            _lastState = null;
        }
        _thread = new Thread(Run)
        {
            IsBackground = true,
            Name = "CapsWriter WASAPI keep-alive",
        };
        _thread.SetApartmentState(ApartmentState.MTA);
        _thread.Start();
    }

    public void Stop()
    {
        Thread? thread = _thread;
        if (thread is null)
        {
            return;
        }

        _stop.Set();
        thread.Join();
        _thread = null;
    }

    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }

        Stop();
        _disposed = true;
        _changed.Dispose();
        _stop.Dispose();
    }

    internal static bool ShouldKeepAlive(bool muted, float volume) =>
        !muted && volume > 0.0f && volume <= 1.0f;

    internal static bool ShouldRender(bool enabled, bool muted, float volume) =>
        enabled && ShouldKeepAlive(muted, volume);

    internal void RequestRefresh()
    {
        lock (_stateLock)
        {
            _lastState = null;
        }
        _changed.Set();
    }

    private void Run()
    {
        int initialized = CoInitializeEx(IntPtr.Zero, 0);
        if (initialized < 0)
        {
            Publish(new(false, null, initialized));
            return;
        }

        try
        {
            using Worker worker = new(_changed, Publish, () => _renderEnabled,
                () => OutputDeviceChanged?.Invoke());
            WaitHandle[] events = [_stop, _changed];
            int previousError = 0;
            while (!_stop.WaitOne(0))
            {
                try
                {
                    worker.Tick();
                    previousError = 0;
                }
                catch (Exception exception)
                {
                    worker.Recover();
                    previousError = exception.HResult;
                    Publish(new(false, null, previousError));
                }

                if (previousError != 0)
                {
                    _stop.WaitOne(1_000);
                }
                else
                {
                    WaitHandle.WaitAny(events, worker.DelayMilliseconds);
                }
            }
        }
        finally
        {
            CoUninitialize();
        }
    }

    private void Publish(WasapiKeepAliveState state)
    {
        lock (_stateLock)
        {
            if (_lastState == state)
            {
                return;
            }
            _lastState = state;
        }

        try
        {
            StateChanged?.Invoke(state);
        }
        catch
        {
            // State reporting must never terminate the audio worker.
        }
    }

    private sealed class Worker : IDisposable
    {
        private const int DeviceNotFound = unchecked((int)0x80070490);
        private const uint ClsctxAll = 23;
        private const uint AudclntSharemodeShared = 0;
        private const uint AudclntStreamflagsNopersist = 0x00080000;
        private const uint AudclntBufferflagsSilent = 0x00000002;
        private const long BufferDuration = 10_000_000;

        private static readonly Guid AudioClientId =
            new("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2");
        private static readonly Guid AudioRenderClientId =
            new("F294ACFC-3146-4483-A7BF-ADDCA7C260E2");
        private static readonly Guid AudioEndpointVolumeId =
            new("5CDF2C82-841E-4546-9722-0CF74078229A");

        private readonly Notifications _notifications;
        private readonly Action<WasapiKeepAliveState> _publish;
        private readonly Func<bool> _renderEnabled;
        private IMMDeviceEnumerator? _enumerator;
        private IMMDevice? _device;
        private IAudioEndpointVolume? _volume;
        private IAudioClient? _client;
        private IAudioRenderClient? _render;
        private string? _deviceId;
        private uint _frames;
        private bool _started;
        private bool _registered;

        public Worker(EventWaitHandle changed, Action<WasapiKeepAliveState> publish,
            Func<bool> renderEnabled, Action outputDeviceChanged)
        {
            _notifications = new(changed, outputDeviceChanged);
            _publish = publish;
            _renderEnabled = renderEnabled;
        }

        public int DelayMilliseconds { get; private set; } = 1_000;

        public void Tick()
        {
            EnsureEnumerator();
            int found = _enumerator!.GetDefaultAudioEndpoint(
                DataFlow.Render,
                Role.Console,
                out IMMDevice current);
            if (found == DeviceNotFound)
            {
                Unbind();
                _publish(new(false, null, null));
                return;
            }
            Check(found);

            try
            {
                Check(current.GetId(out string id));
                _notifications.ObserveOutputDevice(id);
                if (!string.Equals(_deviceId, id, StringComparison.Ordinal))
                {
                    Unbind();
                    _device = current;
                    current = null!;
                    object endpointVolume;
                    Guid endpointVolumeId = AudioEndpointVolumeId;
                    Check(_device.Activate(
                        ref endpointVolumeId,
                        ClsctxAll,
                        IntPtr.Zero,
                        out endpointVolume));
                    _volume = (IAudioEndpointVolume)endpointVolume;
                    Check(_volume.RegisterControlChangeNotify(_notifications));
                    _deviceId = id;
                }

                Check(_volume!.GetMute(out bool muted));
                Check(_volume.GetMasterVolumeLevelScalar(out float level));
                if (!ShouldKeepAlive(muted, level))
                {
                    StopStream();
                    _publish(new(false, _deviceId, null));
                    return;
                }

                if (!ShouldRender(_renderEnabled(), muted, level))
                {
                    StopStream();
                    _publish(new(false, _deviceId, null));
                    return;
                }

                if (!_started)
                {
                    StartStream();
                }
                Fill();
                _publish(new(true, _deviceId, null));
            }
            finally
            {
                ReleaseCom(current);
            }
        }

        public void Recover()
        {
            Unbind();
            if (_registered && _enumerator is not null)
            {
                _enumerator.UnregisterEndpointNotificationCallback(_notifications);
            }
            _registered = false;
            ReleaseCom(_enumerator);
            _enumerator = null;
        }

        public void Dispose() => Recover();

        private void EnsureEnumerator()
        {
            if (_enumerator is not null)
            {
                return;
            }

            object enumerator = new MMDeviceEnumerator();
            _enumerator = (IMMDeviceEnumerator)enumerator;
            Check(_enumerator.RegisterEndpointNotificationCallback(_notifications));
            _registered = true;
        }

        private void StartStream()
        {
            try
            {
                object audioClient;
                Guid audioClientId = AudioClientId;
                Check(_device!.Activate(
                    ref audioClientId,
                    ClsctxAll,
                    IntPtr.Zero,
                    out audioClient));
                _client = (IAudioClient)audioClient;
                Check(_client.GetMixFormat(out IntPtr format));
                try
                {
                    WaveFormat waveFormat = Marshal.PtrToStructure<WaveFormat>(format);
                    Check(_client.Initialize(
                        AudclntSharemodeShared,
                        AudclntStreamflagsNopersist,
                        BufferDuration,
                        0,
                        format,
                        IntPtr.Zero));
                    Check(_client.GetBufferSize(out _frames));
                    if (waveFormat.SamplesPerSecond == 0 || _frames == 0)
                    {
                        Marshal.ThrowExceptionForHR(unchecked((int)0x8000FFFF));
                    }
                    DelayMilliseconds = Math.Max(
                        1,
                        (int)((ulong)_frames * 1_000 / waveFormat.SamplesPerSecond / 4));
                }
                finally
                {
                    CoTaskMemFree(format);
                }

                Guid renderClientId = AudioRenderClientId;
                Check(_client.GetService(ref renderClientId, out object renderClient));
                _render = (IAudioRenderClient)renderClient;
                Fill();
                Check(_client.Start());
                _started = true;
            }
            catch
            {
                StopStream();
                throw;
            }
        }

        private void Fill()
        {
            Check(_client!.GetCurrentPadding(out uint padding));
            if (padding > _frames)
            {
                Marshal.ThrowExceptionForHR(unchecked((int)0x8000FFFF));
            }
            uint available = _frames - padding;
            if (available == 0)
            {
                return;
            }

            Check(_render!.GetBuffer(available, out _));
            Check(_render.ReleaseBuffer(available, AudclntBufferflagsSilent));
        }

        private void StopStream()
        {
            if (_started)
            {
                _client?.Stop();
            }
            _started = false;
            _frames = 0;
            DelayMilliseconds = 1_000;
            ReleaseCom(_render);
            _render = null;
            ReleaseCom(_client);
            _client = null;
        }

        private void Unbind()
        {
            StopStream();
            if (_volume is not null)
            {
                _volume.UnregisterControlChangeNotify(_notifications);
            }
            ReleaseCom(_volume);
            _volume = null;
            ReleaseCom(_device);
            _device = null;
            _deviceId = null;
        }

        private static void Check(int result)
        {
            if (result < 0)
            {
                Marshal.ThrowExceptionForHR(result);
            }
        }

        private static void ReleaseCom(object? value)
        {
            if (value is not null && Marshal.IsComObject(value))
            {
                Marshal.FinalReleaseComObject(value);
            }
        }
    }

    [DllImport("ole32.dll")]
    private static extern int CoInitializeEx(IntPtr reserved, uint concurrencyModel);

    [DllImport("ole32.dll")]
    private static extern void CoUninitialize();

    [DllImport("ole32.dll")]
    private static extern void CoTaskMemFree(IntPtr memory);

    internal enum DataFlow
    {
        Render,
        Capture,
        All,
    }

    internal enum Role
    {
        Console,
        Multimedia,
        Communications,
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct PropertyKey
    {
        public Guid FormatId;
        public uint PropertyId;
    }

    [StructLayout(LayoutKind.Sequential, Pack = 2)]
    private struct WaveFormat
    {
        public ushort FormatTag;
        public ushort Channels;
        public uint SamplesPerSecond;
        public uint AverageBytesPerSecond;
        public ushort BlockAlign;
        public ushort BitsPerSample;
        public ushort ExtraSize;
    }

    [ComImport]
    [Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
    private sealed class MMDeviceEnumerator;

    [ComImport]
    [Guid("A95664D2-9614-4F35-A746-DE8DB63617E6")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IMMDeviceEnumerator
    {
        [PreserveSig]
        int EnumAudioEndpoints(DataFlow dataFlow, uint stateMask, out IntPtr devices);

        [PreserveSig]
        int GetDefaultAudioEndpoint(DataFlow dataFlow, Role role, out IMMDevice device);

        [PreserveSig]
        int GetDevice([MarshalAs(UnmanagedType.LPWStr)] string id, out IMMDevice device);

        [PreserveSig]
        int RegisterEndpointNotificationCallback(IMMNotificationClient client);

        [PreserveSig]
        int UnregisterEndpointNotificationCallback(IMMNotificationClient client);
    }

    [ComImport]
    [Guid("D666063F-1587-4E43-81F1-B948E807363F")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IMMDevice
    {
        [PreserveSig]
        int Activate(
            ref Guid interfaceId,
            uint classContext,
            IntPtr activationParameters,
            [MarshalAs(UnmanagedType.IUnknown)] out object instance);

        [PreserveSig]
        int OpenPropertyStore(uint access, out IntPtr properties);

        [PreserveSig]
        int GetId([MarshalAs(UnmanagedType.LPWStr)] out string id);

        [PreserveSig]
        int GetState(out uint state);
    }

    [ComImport]
    [Guid("7991EEC9-7E89-4D85-8390-6C703CEC60C0")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IMMNotificationClient
    {
        [PreserveSig]
        int OnDeviceStateChanged([MarshalAs(UnmanagedType.LPWStr)] string id, uint state);

        [PreserveSig]
        int OnDeviceAdded([MarshalAs(UnmanagedType.LPWStr)] string id);

        [PreserveSig]
        int OnDeviceRemoved([MarshalAs(UnmanagedType.LPWStr)] string id);

        [PreserveSig]
        int OnDefaultDeviceChanged(
            DataFlow dataFlow,
            Role role,
            [MarshalAs(UnmanagedType.LPWStr)] string? id);

        [PreserveSig]
        int OnPropertyValueChanged(
            [MarshalAs(UnmanagedType.LPWStr)] string id,
            PropertyKey key);
    }

    [ComImport]
    [Guid("5CDF2C82-841E-4546-9722-0CF74078229A")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IAudioEndpointVolume
    {
        [PreserveSig]
        int RegisterControlChangeNotify(IAudioEndpointVolumeCallback notify);

        [PreserveSig]
        int UnregisterControlChangeNotify(IAudioEndpointVolumeCallback notify);

        [PreserveSig]
        int GetChannelCount(out uint channelCount);

        [PreserveSig]
        int SetMasterVolumeLevel(float level, IntPtr eventContext);

        [PreserveSig]
        int SetMasterVolumeLevelScalar(float level, IntPtr eventContext);

        [PreserveSig]
        int GetMasterVolumeLevel(out float level);

        [PreserveSig]
        int GetMasterVolumeLevelScalar(out float level);

        [PreserveSig]
        int SetChannelVolumeLevel(uint channel, float level, IntPtr eventContext);

        [PreserveSig]
        int SetChannelVolumeLevelScalar(uint channel, float level, IntPtr eventContext);

        [PreserveSig]
        int GetChannelVolumeLevel(uint channel, out float level);

        [PreserveSig]
        int GetChannelVolumeLevelScalar(uint channel, out float level);

        [PreserveSig]
        int SetMute([MarshalAs(UnmanagedType.Bool)] bool muted, IntPtr eventContext);

        [PreserveSig]
        int GetMute([MarshalAs(UnmanagedType.Bool)] out bool muted);
    }

    [ComImport]
    [Guid("657804FA-D6AD-4496-8A60-352752AF4F89")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IAudioEndpointVolumeCallback
    {
        [PreserveSig]
        int OnNotify(IntPtr notificationData);
    }

    [ComImport]
    [Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IAudioClient
    {
        [PreserveSig]
        int Initialize(
            uint shareMode,
            uint streamFlags,
            long bufferDuration,
            long periodicity,
            IntPtr format,
            IntPtr audioSessionGuid);

        [PreserveSig]
        int GetBufferSize(out uint bufferFrames);

        [PreserveSig]
        int GetStreamLatency(out long latency);

        [PreserveSig]
        int GetCurrentPadding(out uint paddingFrames);

        [PreserveSig]
        int IsFormatSupported(uint shareMode, IntPtr format, out IntPtr closestMatch);

        [PreserveSig]
        int GetMixFormat(out IntPtr format);

        [PreserveSig]
        int GetDevicePeriod(out long defaultPeriod, out long minimumPeriod);

        [PreserveSig]
        int Start();

        [PreserveSig]
        int Stop();

        [PreserveSig]
        int Reset();

        [PreserveSig]
        int SetEventHandle(IntPtr eventHandle);

        [PreserveSig]
        int GetService(
            ref Guid interfaceId,
            [MarshalAs(UnmanagedType.IUnknown)] out object service);
    }

    [ComImport]
    [Guid("F294ACFC-3146-4483-A7BF-ADDCA7C260E2")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IAudioRenderClient
    {
        [PreserveSig]
        int GetBuffer(uint framesRequested, out IntPtr data);

        [PreserveSig]
        int ReleaseBuffer(uint framesWritten, uint flags);
    }

    [ClassInterface(ClassInterfaceType.None)]
    internal sealed class Notifications : IMMNotificationClient, IAudioEndpointVolumeCallback
    {
        private readonly EventWaitHandle _changed;
        private readonly Action _outputDeviceChanged;
        private string? _outputDeviceId;

        public Notifications(EventWaitHandle changed, Action outputDeviceChanged)
        {
            _changed = changed;
            _outputDeviceChanged = outputDeviceChanged;
        }

        public void ObserveOutputDevice(string id) => Volatile.Write(ref _outputDeviceId, id);

        public int OnDeviceStateChanged(string id, uint state) => SignalDeviceChange(id);

        public int OnDeviceAdded(string id) => Signal();

        public int OnDeviceRemoved(string id) => SignalDeviceChange(id);

        public int OnDefaultDeviceChanged(DataFlow dataFlow, Role role, string? id)
        {
            if (dataFlow != DataFlow.Render || role != Role.Console)
            {
                return 0;
            }

            Volatile.Write(ref _outputDeviceId, id);
            _outputDeviceChanged();
            return Signal();
        }

        public int OnPropertyValueChanged(string id, PropertyKey key) => Signal();

        public int OnNotify(IntPtr notificationData) => Signal();

        private int SignalDeviceChange(string id)
        {
            if (string.Equals(id, Volatile.Read(ref _outputDeviceId), StringComparison.Ordinal))
            {
                _outputDeviceChanged();
            }
            return Signal();
        }

        private int Signal()
        {
            _changed.Set();
            return 0;
        }
    }
}
