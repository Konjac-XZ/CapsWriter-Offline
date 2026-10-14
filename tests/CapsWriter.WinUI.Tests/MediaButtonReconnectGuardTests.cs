using CapsWriter_WinUI.Services;
using Xunit;

namespace CapsWriter.WinUI.Tests;

public sealed class MediaButtonReconnectGuardTests
{
    [Fact]
    public void ButtonsAreAvailableBeforeAnyTransition()
    {
        MediaButtonReconnectGuard guard = new(new ManualClock());
        Assert.Equal(0, guard.RemainingMilliseconds);
    }

    [Fact]
    public void ReconnectBurstIsIgnoredUntilExactlyFiveSeconds()
    {
        ManualClock clock = new();
        MediaButtonReconnectGuard guard = new(clock);
        guard.Suppress();
        Assert.Equal(5_000, guard.RemainingMilliseconds);
        clock.Advance(4_999);
        Assert.Equal(1, guard.RemainingMilliseconds);
        clock.Advance(1);
        Assert.Equal(0, guard.RemainingMilliseconds);
        clock.Advance(10_000);
        Assert.Equal(0, guard.RemainingMilliseconds);
    }

    [Fact]
    public void AnotherDeviceTransitionRestartsSettling()
    {
        ManualClock clock = new();
        MediaButtonReconnectGuard guard = new(clock);
        guard.Suppress();
        clock.Advance(4_000);
        guard.Suppress();
        clock.Advance(1_000);
        Assert.Equal(4_000, guard.RemainingMilliseconds);
        clock.Advance(4_000);
        Assert.Equal(0, guard.RemainingMilliseconds);
    }

    [Fact]
    public void RepeatedButtonChecksDoNotExtendSettling()
    {
        ManualClock clock = new();
        MediaButtonReconnectGuard guard = new(clock);
        guard.Suppress();
        for (int i = 0; i < 5; i++)
        {
            Assert.True(guard.RemainingMilliseconds > 0);
            clock.Advance(1_000);
        }
        Assert.Equal(0, guard.RemainingMilliseconds);
    }

    [Fact]
    public void DefaultOutputNotificationArmsGuardBeforeWorkerRefresh()
    {
        using AutoResetEvent changed = new(false);
        MediaButtonReconnectGuard guard = new(new ManualClock());
        WasapiKeepAlive.Notifications notifications = new(changed, guard.Suppress);
        notifications.OnDefaultDeviceChanged(
            WasapiKeepAlive.DataFlow.Render, WasapiKeepAlive.Role.Console, "headphones");
        Assert.True(guard.RemainingMilliseconds > 0);
        Assert.True(changed.WaitOne(0));
    }

    [Theory]
    [InlineData(WasapiKeepAlive.DataFlow.Capture, WasapiKeepAlive.Role.Console)]
    [InlineData(WasapiKeepAlive.DataFlow.Render, WasapiKeepAlive.Role.Communications)]
    [InlineData(WasapiKeepAlive.DataFlow.Render, WasapiKeepAlive.Role.Multimedia)]
    internal void OtherAudioRolesDoNotSuppressButtons(
        WasapiKeepAlive.DataFlow flow, WasapiKeepAlive.Role role)
    {
        using AutoResetEvent changed = new(false);
        MediaButtonReconnectGuard guard = new(new ManualClock());
        WasapiKeepAlive.Notifications notifications = new(changed, guard.Suppress);
        notifications.OnDefaultDeviceChanged(flow, role, "microphone");
        Assert.Equal(0, guard.RemainingMilliseconds);
    }

    [Fact]
    public void CurrentOutputDisconnectAndReconnectBothArmGuard()
    {
        using AutoResetEvent changed = new(false);
        ManualClock clock = new();
        MediaButtonReconnectGuard guard = new(clock);
        WasapiKeepAlive.Notifications notifications = new(changed, guard.Suppress);
        notifications.ObserveOutputDevice("headphones");
        notifications.OnDeviceStateChanged("headphones", 8);
        Assert.Equal(5_000, guard.RemainingMilliseconds);
        clock.Advance(6_000);
        notifications.OnDeviceStateChanged("headphones", 1);
        Assert.Equal(5_000, guard.RemainingMilliseconds);
    }

    [Fact]
    public void OutputRemovalAndLossOfDefaultArmGuard()
    {
        using AutoResetEvent changed = new(false);
        ManualClock clock = new();
        MediaButtonReconnectGuard guard = new(clock);
        WasapiKeepAlive.Notifications notifications = new(changed, guard.Suppress);
        notifications.ObserveOutputDevice("headphones");
        notifications.OnDeviceRemoved("headphones");
        Assert.Equal(5_000, guard.RemainingMilliseconds);
        clock.Advance(6_000);
        notifications.OnDefaultDeviceChanged(
            WasapiKeepAlive.DataFlow.Render, WasapiKeepAlive.Role.Console, null);
        Assert.Equal(5_000, guard.RemainingMilliseconds);
    }

    [Fact]
    public void VolumePropertiesAndUnrelatedDevicesDoNotArmGuard()
    {
        using AutoResetEvent changed = new(false);
        MediaButtonReconnectGuard guard = new(new ManualClock());
        WasapiKeepAlive.Notifications notifications = new(changed, guard.Suppress);
        notifications.ObserveOutputDevice("headphones");
        notifications.OnDeviceStateChanged("microphone", 1);
        notifications.OnDeviceRemoved("microphone");
        notifications.OnDeviceAdded("microphone");
        notifications.OnNotify(IntPtr.Zero);
        notifications.OnPropertyValueChanged("headphones", default);
        Assert.Equal(0, guard.RemainingMilliseconds);
        Assert.True(changed.WaitOne(0));
    }

    private sealed class ManualClock : TimeProvider
    {
        private long _milliseconds;

        public override long TimestampFrequency => 1_000;
        public override long GetTimestamp() => _milliseconds;
        public void Advance(long milliseconds) => _milliseconds += milliseconds;
    }
}
