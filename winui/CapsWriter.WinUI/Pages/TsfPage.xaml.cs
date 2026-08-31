using System.Collections.ObjectModel;
using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace CapsWriter_WinUI.Pages;

public sealed partial class TsfPage : Page
{
    private readonly PythonServiceClient _client;
    private bool _inspecting;
    private bool _restarting;
    private int _oldHostCount;

    public ObservableCollection<TsfLoadedDllState> Hosts { get; } = [];

    public TsfPage()
    {
        InitializeComponent();
        HostList.ItemsSource = Hosts;
        _client = ((App)Application.Current).ServiceClient;
    }

    private async void Page_Loaded(object sender, RoutedEventArgs e) =>
        await InspectAsync();

    private async void Refresh_Click(object sender, RoutedEventArgs e) =>
        await InspectAsync();

    private async void RestartOldHosts_Click(object sender, RoutedEventArgs e)
    {
        if (_inspecting || _restarting || _oldHostCount == 0)
        {
            return;
        }
        ContentDialog confirmation = new()
        {
            XamlRoot = XamlRoot,
            Title = "强制重启全部过时宿主？",
            Content = "这会强制结束所有加载了过时 TIP DLL 的宿主，未保存的内容可能丢失；当前 CapsWriter 不会被重启。",
            PrimaryButtonText = "强制重启",
            CloseButtonText = "取消",
            DefaultButton = ContentDialogButton.Close,
        };
        if (await confirmation.ShowAsync() != ContentDialogResult.Primary)
        {
            return;
        }

        _restarting = true;
        UpdateActionState();
        try
        {
            TsfHostRestartResult result = await _client.RestartOutdatedTsfHostsAsync();
            await InspectAsync();
            if (result.Failed.Count > 0)
            {
                ContentDialog failure = new()
                {
                    XamlRoot = XamlRoot,
                    Title = "部分宿主重启失败",
                    Content = string.Join(Environment.NewLine, result.Failed),
                    CloseButtonText = "关闭",
                    DefaultButton = ContentDialogButton.Close,
                };
                await failure.ShowAsync();
            }
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "tsf.outdated_hosts_restart_failed",
                "强制重启过时 TSF 宿主失败",
                exception);
            ContentDialog failure = new()
            {
                XamlRoot = XamlRoot,
                Title = "强制重启失败",
                Content = $"无法重启过时宿主（事件 {eventId}）",
                CloseButtonText = "关闭",
                DefaultButton = ContentDialogButton.Close,
            };
            await failure.ShowAsync();
        }
        finally
        {
            _restarting = false;
            UpdateActionState();
        }
    }

    private async Task InspectAsync()
    {
        if (_inspecting)
        {
            return;
        }
        _inspecting = true;
        UpdateActionState();
        InspectionProgress.IsActive = true;
        EmptyHostText.Visibility = Visibility.Collapsed;
        WarningPanel.Visibility = Visibility.Collapsed;
        try
        {
            TsfDllInspectionResult result = await _client.InspectTsfDllVersionsAsync();
            LatestVersionText.Text = result.Latest.Version;
            LatestCountText.Text = result.LatestCount.ToString();
            OldCountText.Text = result.OldCount.ToString();
            UnknownCountText.Text = result.UnknownCount.ToString();
            _oldHostCount = result.RestartableOldCount;

            Hosts.Clear();
            foreach (TsfLoadedDllState host in result.Hosts
                .OrderBy(host => host.StatusOrder)
                .ThenBy(host => host.ProcessName, StringComparer.OrdinalIgnoreCase))
            {
                Hosts.Add(host);
            }
            HostCountText.Text = Hosts.Count.ToString();
            EmptyHostText.Text = "没有宿主加载 TIP DLL";
            EmptyHostText.Visibility = Hosts.Count == 0
                ? Visibility.Visible
                : Visibility.Collapsed;

            WarningList.ItemsSource = result.Warnings;
            WarningPanel.Visibility = result.Warnings.Count > 0
                ? Visibility.Visible
                : Visibility.Collapsed;
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "tsf.dll_inspection_failed",
                "检查 TSF DLL 失败",
                exception);
            Hosts.Clear();
            LatestVersionText.Text = "检查失败";
            LatestCountText.Text = "—";
            OldCountText.Text = "—";
            UnknownCountText.Text = "—";
            _oldHostCount = 0;
            HostCountText.Text = string.Empty;
            EmptyHostText.Text = $"检查失败（事件 {eventId}）";
            EmptyHostText.Visibility = Visibility.Visible;
        }
        finally
        {
            InspectionProgress.IsActive = false;
            _inspecting = false;
            UpdateActionState();
        }
    }

    private void UpdateActionState()
    {
        RefreshButton.IsEnabled = !_inspecting && !_restarting;
        RestartOldHostsButton.IsEnabled = !_inspecting
            && !_restarting
            && _oldHostCount > 0;
    }
}
