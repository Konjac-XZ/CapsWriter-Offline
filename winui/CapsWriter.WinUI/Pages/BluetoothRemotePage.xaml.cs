using CapsWriter_WinUI.Services;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Windows.Media;

namespace CapsWriter_WinUI.Pages;

public sealed partial class BluetoothRemotePage : Page
{
    private readonly BluetoothRemoteService _remote;
    private bool _loading;

    public BluetoothRemotePage()
    {
        InitializeComponent();
        _remote = ((App)Application.Current).BluetoothRemote;
    }

    private void Page_Loaded(object sender, RoutedEventArgs e)
    {
        _remote.KeepAliveEnabledChanged += Remote_KeepAliveEnabledChanged;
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
            if (_remote.Enabled && !_remote.IsActive)
            {
                ShowError(_remote.LastError ?? "蓝牙遥控未能启动");
            }
        }
        finally
        {
            _loading = false;
        }
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e) =>
        _remote.KeepAliveEnabledChanged -= Remote_KeepAliveEnabledChanged;

    private void Remote_KeepAliveEnabledChanged(bool enabled)
    {
        _loading = true;
        KeepAliveToggle.IsOn = enabled;
        _loading = false;
    }

    private void KeepAliveToggle_Toggled(object sender, RoutedEventArgs e)
    {
        if (_loading)
        {
            return;
        }
        try
        {
            _remote.SetKeepAliveEnabled(KeepAliveToggle.IsOn);
            StatusBar.IsOpen = false;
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
            _remote.SetEnabled(EnabledToggle.IsOn);
            StatusBar.IsOpen = false;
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
