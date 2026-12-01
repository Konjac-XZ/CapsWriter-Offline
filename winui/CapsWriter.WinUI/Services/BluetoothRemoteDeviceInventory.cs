using Microsoft.UI.Dispatching;
using Windows.Devices.Bluetooth;
using Windows.Devices.Enumeration;

namespace CapsWriter_WinUI.Services;

internal sealed class BluetoothRemoteDeviceInventory : IDisposable
{
    private const string ContainerIdProperty = "System.Devices.Aep.ContainerId";
    private const string AddressProperty = "System.Devices.Aep.DeviceAddress";
    private const string IsConnectedProperty = "System.Devices.Aep.IsConnected";

    private static readonly string[] RequestedProperties =
        [ContainerIdProperty, AddressProperty, IsConnectedProperty];

    private readonly DispatcherQueue _dispatcherQueue;
    private readonly DispatcherQueueTimer _retryTimer;
    private readonly Dictionary<DeviceWatcher, Dictionary<string, DeviceInformation>> _watchers = [];
    private readonly HashSet<DeviceWatcher> _enumerating = [];
    private IReadOnlyList<BluetoothRemoteDevice>? _lastSnapshot;
    private bool _disposed;

    public event Action<IReadOnlyList<BluetoothRemoteDevice>>? Changed;
    public event Action<Exception>? Failed;

    public BluetoothRemoteDeviceInventory(DispatcherQueue dispatcherQueue)
    {
        _dispatcherQueue = dispatcherQueue;
        _retryTimer = dispatcherQueue.CreateTimer();
        _retryTimer.IsRepeating = false;
        _retryTimer.Interval = TimeSpan.FromSeconds(3);
        _retryTimer.Tick += (_, _) =>
        {
            if (!_disposed)
            {
                Start();
            }
        };
    }

    public void Start()
    {
        ObjectDisposedException.ThrowIf(_disposed, this);
        if (_watchers.Count != 0)
        {
            return;
        }

        try
        {
            AddWatcher(BluetoothDevice.GetDeviceSelectorFromConnectionStatus(BluetoothConnectionStatus.Connected));
            AddWatcher(BluetoothLEDevice.GetDeviceSelectorFromConnectionStatus(BluetoothConnectionStatus.Connected));
            foreach (DeviceWatcher watcher in _watchers.Keys)
            {
                watcher.Start();
            }
        }
        catch (Exception exception)
        {
            RestartAfterFailure(exception);
        }
    }

    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;
        _retryTimer.Stop();
        StopWatchers();
    }

    private void AddWatcher(string selector)
    {
        DeviceWatcher watcher = DeviceInformation.CreateWatcher(selector, RequestedProperties, DeviceInformationKind.AssociationEndpoint);
        _watchers.Add(watcher, new(StringComparer.OrdinalIgnoreCase));
        _enumerating.Add(watcher);
        watcher.Added += Watcher_Added;
        watcher.Updated += Watcher_Updated;
        watcher.Removed += Watcher_Removed;
        watcher.EnumerationCompleted += Watcher_EnumerationCompleted;
        watcher.Stopped += Watcher_Stopped;
    }

    private void StopWatchers()
    {
        foreach (DeviceWatcher watcher in _watchers.Keys)
        {
            watcher.Added -= Watcher_Added;
            watcher.Updated -= Watcher_Updated;
            watcher.Removed -= Watcher_Removed;
            watcher.EnumerationCompleted -= Watcher_EnumerationCompleted;
            watcher.Stopped -= Watcher_Stopped;
            if (watcher.Status is DeviceWatcherStatus.Started or DeviceWatcherStatus.EnumerationCompleted)
            {
                watcher.Stop();
            }
        }

        _watchers.Clear();
        _enumerating.Clear();
        _lastSnapshot = null;
    }

    private void Watcher_Added(DeviceWatcher sender, DeviceInformation endpoint) =>
        EnqueueChange(sender, endpoints => endpoints[endpoint.Id] = endpoint);

    private void Watcher_Updated(DeviceWatcher sender, DeviceInformationUpdate update) =>
        EnqueueChange(sender, endpoints =>
        {
            if (endpoints.TryGetValue(update.Id, out DeviceInformation? endpoint))
            {
                endpoint.Update(update);
            }
        });

    private void Watcher_Removed(DeviceWatcher sender, DeviceInformationUpdate update) =>
        EnqueueChange(sender, endpoints => endpoints.Remove(update.Id));

    private void Watcher_EnumerationCompleted(DeviceWatcher sender, object args) =>
        EnqueueChange(sender, _ => _enumerating.Remove(sender));

    private void Watcher_Stopped(DeviceWatcher sender, object _) =>
        _dispatcherQueue.TryEnqueue(() =>
        {
            if (_watchers.ContainsKey(sender))
            {
                RestartAfterFailure(new InvalidOperationException("A Bluetooth device watcher stopped unexpectedly."));
            }
        });

    private void EnqueueChange(DeviceWatcher watcher, Action<Dictionary<string, DeviceInformation>> apply) =>
        _dispatcherQueue.TryEnqueue(() =>
        {
            if (!_watchers.TryGetValue(watcher, out Dictionary<string, DeviceInformation>? endpoints))
            {
                return;
            }

            BluetoothRemoteDevice[] snapshot;
            try
            {
                apply(endpoints);
                if (_enumerating.Count != 0)
                {
                    return;
                }

                snapshot = ReadSnapshot();
            }
            catch (Exception exception)
            {
                RestartAfterFailure(exception);
                return;
            }

            if (_lastSnapshot is null || !_lastSnapshot.SequenceEqual(snapshot))
            {
                _lastSnapshot = snapshot;
                Changed?.Invoke(snapshot);
            }
        });

    private void RestartAfterFailure(Exception exception)
    {
        StopWatchers();
        _retryTimer.Start();
        Failed?.Invoke(exception);
    }

    private BluetoothRemoteDevice[] ReadSnapshot() => _watchers.Values
            .SelectMany(endpoints => endpoints.Values)
            // The generated selectors may also return cached devices without a live connection.
            .Where(endpoint => endpoint.Properties.TryGetValue(IsConnectedProperty, out object? connected)
                && connected is true)
            .Select(CreateDevice)
            .DistinctBy(device => device.Id, StringComparer.OrdinalIgnoreCase)
            .OrderBy(device => device.Name, StringComparer.CurrentCultureIgnoreCase)
            .ThenBy(device => device.Id, StringComparer.OrdinalIgnoreCase)
            .ToArray();

    private static BluetoothRemoteDevice CreateDevice(DeviceInformation endpoint)
    {
        Guid containerId = endpoint.Properties.TryGetValue(ContainerIdProperty, out object? containerValue)
            && containerValue is Guid container
            ? container
            : Guid.Empty;
        string address = endpoint.Properties.TryGetValue(AddressProperty, out object? addressValue)
            && addressValue is string value
            ? value.Replace(":", "").Replace("-", "").ToUpperInvariant()
            : "";
        if (address.Length != 12 || !address.All(Uri.IsHexDigit))
        {
            address = "";
        }

        string id = containerId != Guid.Empty
            ? containerId.ToString("D")
            : address.Length > 0 ? address : endpoint.Id;
        string name = string.IsNullOrWhiteSpace(endpoint.Name)
            ? "未知蓝牙设备"
            : endpoint.Name;
        return new BluetoothRemoteDevice(id, name, containerId, address);
    }
}
