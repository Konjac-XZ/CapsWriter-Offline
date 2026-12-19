using CapsWriter_WinUI.Services;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Windows.Media;

namespace CapsWriter_WinUI.Pages;

public sealed partial class BluetoothRemotePage : Page
{
    private readonly BluetoothRemoteService _remote;
    private bool _loading;
    private string? _remoteError;

    public BluetoothRemotePage()
    {
        InitializeComponent();
        _remote = ((App)Application.Current).BluetoothRemote;
    }

    private void Page_Loaded(object sender, RoutedEventArgs e)
    {
        _remote.KeepAliveEnabledChanged += Remote_KeepAliveEnabledChanged;
        _remote.StateChanged += UpdateDeviceState;
        _loading = true;
        try
        {
            EnabledToggle.IsOn = _remote.Enabled;
            KeepAliveToggle.IsOn = _remote.KeepAliveEnabled;
            SelectAction(
                PlayPauseComboBox,
                _remote.GetAction(SystemMediaTransportControlsButton.Play));
            SelectAction(
                NextComboBox,
                _remote.GetAction(SystemMediaTransportControlsButton.Next));
            SelectAction(
                PreviousComboBox,
                _remote.GetAction(SystemMediaTransportControlsButton.Previous));
            UpdateEnabledState();
            UpdateDeviceState();
        }
        finally
        {
            _loading = false;
        }
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e)
    {
        _remote.KeepAliveEnabledChanged -= Remote_KeepAliveEnabledChanged;
        _remote.StateChanged -= UpdateDeviceState;
    }

    private void UpdateDeviceState()
    {
        bool wasLoading = _loading;
        _loading = true;
        try
        {
            BluetoothRemoteDevice? device = _remote.ConnectedDevices.Count == 1
                ? _remote.ConnectedDevices[0]
                : null;
            CurrentDeviceName.Text = _remote.DeviceListError ?? device?.Name ?? (_remote.ConnectedDevices.Count switch
            {
                > 1 => "检测到多台蓝牙设备",
                _ when _remote.DevicesLoading => "正在读取蓝牙设备…",
                _ => "没有已连接的蓝牙设备",
            });
            DeviceToggle.Tag = device?.Id;
            DeviceToggle.IsOn = device is not null && _remote.GetDeviceEnabled(device.Id);
            DeviceToggle.Visibility = device is null ? Visibility.Collapsed : Visibility.Visible;
            RemoteState.Text = _remote.IsActive ? "遥控已开启" : "遥控已关闭";
            if (_remote.LastError is string error && error != _remoteError)
            {
                ShowError(error);
            }
            else if (_remote.LastError is null && _remoteError is not null && StatusBar.Message == _remoteError)
            {
                StatusBar.IsOpen = false;
            }
            _remoteError = _remote.LastError;
        }
        finally
        {
            _loading = wasLoading;
        }
    }

    private void DeviceToggle_Toggled(object sender, RoutedEventArgs e)
    {
        if (_loading || DeviceToggle.Tag is not string deviceId)
        {
            return;
        }

        try
        {
            StatusBar.IsOpen = false;
            _remote.SetDeviceEnabled(deviceId, DeviceToggle.IsOn);
        }
        catch (Exception exception)
        {
            UpdateDeviceState();
            ShowError(exception.Message);
        }
    }

    private void Remote_KeepAliveEnabledChanged(bool enabled)
    {
        _loading = true;
        KeepAliveToggle.IsOn = enabled;
        _loading = false;
    }

    private async void KeepAliveToggle_Toggled(object sender, RoutedEventArgs e)
    {
        if (_loading)
        {
            return;
        }
        try
        {
            StatusBar.IsOpen = false;
            await _remote.SetKeepAliveEnabledAsync(KeepAliveToggle.IsOn);
        }
        catch (Exception exception)
        {
            _loading = true;
            KeepAliveToggle.IsOn = _remote.KeepAliveEnabled;
            _loading = false;
            ShowError(exception.Message);
        }
    }

    private void EnabledToggle_Toggled(object sender, RoutedEventArgs e)
    {
        if (_loading)
        {
            return;
        }

        try
        {
            StatusBar.IsOpen = false;
            _remote.SetEnabled(EnabledToggle.IsOn);
        }
        catch (Exception exception)
        {
            _loading = true;
            EnabledToggle.IsOn = _remote.Enabled;
            _loading = false;
            ShowError(exception.Message);
        }
        UpdateEnabledState();
    }

    private void ActionComboBox_SelectionChanged(
        object sender,
        SelectionChangedEventArgs e)
    {
        if (_loading
            || sender is not ComboBox comboBox
            || comboBox.SelectedItem is not ComboBoxItem item
            || !Enum.TryParse(item.Tag?.ToString(), out BluetoothRemoteAction action))
        {
            return;
        }

        SystemMediaTransportControlsButton button = comboBox.Name switch
        {
            nameof(PlayPauseComboBox) => SystemMediaTransportControlsButton.Play,
            nameof(NextComboBox) => SystemMediaTransportControlsButton.Next,
            nameof(PreviousComboBox) => SystemMediaTransportControlsButton.Previous,
            _ => throw new InvalidOperationException($"Unknown Bluetooth remote control: {comboBox.Name}"),
        };
        _remote.SetAction(button, action);
    }

    private void UpdateEnabledState()
    {
        PlayPauseComboBox.IsEnabled = _remote.Enabled;
        NextComboBox.IsEnabled = _remote.Enabled;
        PreviousComboBox.IsEnabled = _remote.Enabled;
    }

    private static void SelectAction(ComboBox comboBox, BluetoothRemoteAction action) =>
        comboBox.SelectedItem = comboBox.Items
            .OfType<ComboBoxItem>()
            .First(item => string.Equals(
                item.Tag?.ToString(),
                action.ToString(),
                StringComparison.Ordinal));

    private void ShowError(string message)
    {
        StatusBar.Message = message;
        StatusBar.IsOpen = true;
    }
}
