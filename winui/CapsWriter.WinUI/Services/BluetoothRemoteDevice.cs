namespace CapsWriter_WinUI.Services;

internal sealed record BluetoothRemoteDevice(string Id, string Name, Guid ContainerId, string Address);

internal static class BluetoothRemoteDevicePolicy
{
    public static BluetoothRemoteDevice? FindAllowed(
        IReadOnlyList<BluetoothRemoteDevice> connectedDevices,
        Func<string, bool> isEnabled) =>
        connectedDevices is [var device] && isEnabled(device.Id) ? device : null;
}
