using CapsWriter_WinUI.Services;
using Xunit;

namespace CapsWriter.WinUI.Tests;

public sealed class BluetoothRemoteDeviceTests
{
    [Fact]
    public void SameNameDevicesUseIndependentPermissionsAcrossReconnect()
    {
        BluetoothRemoteDevice allowed = new("allowed", "Headset", Guid.NewGuid(), "");
        BluetoothRemoteDevice denied = new("denied", "Headset", Guid.NewGuid(), "");
        HashSet<string> enabled = [allowed.Id];

        Assert.Equal(allowed, BluetoothRemoteDevicePolicy.FindAllowed([allowed], enabled.Contains));
        Assert.Null(BluetoothRemoteDevicePolicy.FindAllowed([denied], enabled.Contains));
        Assert.Equal(allowed, BluetoothRemoteDevicePolicy.FindAllowed([allowed], enabled.Contains));
    }

    [Fact]
    public void NoConnectedDeviceDisablesRemote()
    {
        Assert.Null(BluetoothRemoteDevicePolicy.FindAllowed([], _ => true));
    }

    [Fact]
    public void MultipleConnectedDevicesDisableRemoteEvenIfBothAreAllowed()
    {
        BluetoothRemoteDevice[] devices =
        [
            new("first", "First", Guid.NewGuid(), ""),
            new("second", "Second", Guid.NewGuid(), ""),
        ];

        Assert.Null(BluetoothRemoteDevicePolicy.FindAllowed(devices, _ => true));
    }
}
