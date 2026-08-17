using System.Diagnostics;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace CapsWriter_WinUI.Pages;

public sealed partial class DiagnosticsPage : Page
{
    private readonly PythonServiceClient _client;
    private bool _synchronizingLogLevel;
    private bool _logLevelRequestInFlight;
    private bool _synchronizingPolishModel;
    private bool _polishModelRequestInFlight;
    private string _currentGuiLogLevel = "INFO";
    private string _currentFileLogLevel = "INFO";
    private string _currentPolishModel = string.Empty;

    public DiagnosticsPage()
    {
        InitializeComponent();
        _client = ((App)Application.Current).ServiceClient;
    }

    private async void Page_Loaded(object sender, RoutedEventArgs e)
    {
        _client.SnapshotReceived += Client_SnapshotReceived;
        _client.ConnectionStateChanged += Client_ConnectionStateChanged;
        if (_client.LastSnapshot is { } snapshot)
        {
            ApplySnapshot(snapshot);
        }
        RootText.Text = RepositoryLocator.FindRoot() ?? "找不到仓库根目录";
        await Task.WhenAll(
            RefreshLogLevelAsync(showError: false),
            RefreshPolishModelAsync(showError: false));
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e)
    {
        _client.SnapshotReceived -= Client_SnapshotReceived;
        _client.ConnectionStateChanged -= Client_ConnectionStateChanged;
    }

    private void Client_SnapshotReceived(object? sender, ServiceSnapshot snapshot) =>
        DispatcherQueue.TryEnqueue(() => ApplySnapshot(snapshot));

    private void Client_ConnectionStateChanged(object? sender, string state) =>
        DispatcherQueue.TryEnqueue(async () =>
        {
            if (_client.IsRunning)
            {
                await Task.WhenAll(
                    RefreshLogLevelAsync(showError: false),
                    RefreshPolishModelAsync(showError: false));
            }
            else
            {
                GuiLogLevelComboBox.IsEnabled = false;
                FileLogLevelComboBox.IsEnabled = false;
                PolishModelComboBox.IsEnabled = false;
            }
        });

    private void ApplySnapshot(ServiceSnapshot snapshot)
    {
        ProcessText.Text = $"Python PID {snapshot.Service.ProcessId} · "
            + (snapshot.Service.Recording ? "正在录音" : snapshot.Service.Transcribing ? "正在处理" : "空闲");
    }

    private async void Refresh_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            await Task.WhenAll(
                _client.RequestSnapshotAsync(),
                RefreshLogLevelAsync(showError: true),
                RefreshPolishModelAsync(showError: true));
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "diagnostics.refresh_failed",
                "刷新诊断信息失败",
                exception);
            ShowStatus($"刷新失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
    }

    private async Task RefreshPolishModelAsync(bool showError)
    {
        if (_polishModelRequestInFlight)
        {
            return;
        }
        if (!_client.IsRunning)
        {
            PolishModelComboBox.IsEnabled = false;
            return;
        }

        SetPolishModelBusy(true);
        try
        {
            ConfigurationState configuration = await _client.GetConfigurationAsync();
            _currentPolishModel = configuration.LlmModel;
            SelectPolishModel(configuration.LlmModel);
        }
        catch (Exception exception)
        {
            if (showError)
            {
                string eventId = _client.ReportLocalException(
                    "diagnostics.polish_model_read_failed",
                    "读取润色模型失败",
                    exception);
                ShowStatus($"读取润色模型失败（事件 {eventId}）", InfoBarSeverity.Error);
            }
        }
        finally
        {
            SetPolishModelBusy(false);
        }
    }

    private async void PolishModelComboBox_SelectionChanged(
        object sender,
        SelectionChangedEventArgs e)
    {
        if (_synchronizingPolishModel
            || _polishModelRequestInFlight
            || PolishModelComboBox.SelectedItem is not ComboBoxItem item
            || item.Tag is not string requested
            || string.Equals(requested, _currentPolishModel, StringComparison.Ordinal))
        {
            return;
        }

        string previous = _currentPolishModel;
        SetPolishModelBusy(true);
        try
        {
            string confirmed = await _client.SetLlmModelAsync(requested);
            _currentPolishModel = confirmed;
            SelectPolishModel(confirmed);
            ShowStatus($"润色模型已切换为 {confirmed}", InfoBarSeverity.Success);
        }
        catch (Exception exception)
        {
            SelectPolishModel(previous);
            string eventId = _client.ReportLocalException(
                "diagnostics.polish_model_change_failed",
                "切换润色模型失败",
                exception);
            ShowStatus($"切换润色模型失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            SetPolishModelBusy(false);
        }
    }

    private void SelectPolishModel(string model)
    {
        _synchronizingPolishModel = true;
        try
        {
            PolishModelComboBox.SelectedItem = PolishModelComboBox.Items
                .OfType<ComboBoxItem>()
                .FirstOrDefault(item => string.Equals(
                    item.Tag as string,
                    model,
                    StringComparison.Ordinal));
        }
        finally
        {
            _synchronizingPolishModel = false;
        }
    }

    private void SetPolishModelBusy(bool busy)
    {
        _polishModelRequestInFlight = busy;
        PolishModelProgress.IsActive = busy;
        PolishModelProgress.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;
        PolishModelComboBox.IsEnabled = !busy && _client.IsRunning;
    }

    private async Task RefreshLogLevelAsync(bool showError)
    {
        if (_logLevelRequestInFlight)
        {
            return;
        }
        if (!_client.IsRunning)
        {
            GuiLogLevelComboBox.IsEnabled = false;
            FileLogLevelComboBox.IsEnabled = false;
            SelectLogLevel(GuiLogLevelComboBox, _client.PreferredGuiLogLevel);
            SelectLogLevel(FileLogLevelComboBox, _client.PreferredFileLogLevel);
            return;
        }

        SetLogLevelBusy(true);
        try
        {
            (string guiLevel, string fileLevel) = await _client.GetLogLevelsAsync();
            ApplyLogLevels(guiLevel, fileLevel);
        }
        catch (Exception exception)
        {
            SelectLogLevel(GuiLogLevelComboBox, _client.PreferredGuiLogLevel);
            SelectLogLevel(FileLogLevelComboBox, _client.PreferredFileLogLevel);
            if (showError)
            {
                string eventId = _client.ReportLocalException(
                    "diagnostics.log_level_read_failed",
                    "读取日志等级失败",
                    exception);
                ShowStatus($"读取日志等级失败（事件 {eventId}）", InfoBarSeverity.Error);
            }
        }
        finally
        {
            SetLogLevelBusy(false);
        }
    }

    private async void GuiLogLevelComboBox_SelectionChanged(
        object sender,
        SelectionChangedEventArgs e)
    {
        if (_synchronizingLogLevel
            || _logLevelRequestInFlight
            || GuiLogLevelComboBox.SelectedItem is not ComboBoxItem item
            || item.Tag is not string requested
            || string.Equals(requested, _currentGuiLogLevel, StringComparison.Ordinal))
        {
            return;
        }

        string previous = _currentGuiLogLevel;
        SetLogLevelBusy(true);
        try
        {
            string confirmed = await _client.SetGuiLogLevelAsync(requested);
            _currentGuiLogLevel = confirmed;
            SelectLogLevel(GuiLogLevelComboBox, confirmed);
            ShowStatus(
                $"输出到 GUI 的日志等级已切换为 {confirmed}",
                InfoBarSeverity.Success);
        }
        catch (Exception exception)
        {
            SelectLogLevel(GuiLogLevelComboBox, previous);
            string eventId = _client.ReportLocalException(
                "diagnostics.gui_log_level_change_failed",
                "切换 GUI 日志等级失败",
                exception);
            ShowStatus($"切换 GUI 日志等级失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            SetLogLevelBusy(false);
        }
    }

    private async void FileLogLevelComboBox_SelectionChanged(
        object sender,
        SelectionChangedEventArgs e)
    {
        if (_synchronizingLogLevel
            || _logLevelRequestInFlight
            || FileLogLevelComboBox.SelectedItem is not ComboBoxItem item
            || item.Tag is not string requested
            || string.Equals(requested, _currentFileLogLevel, StringComparison.Ordinal))
        {
            return;
        }

        string previous = _currentFileLogLevel;
        SetLogLevelBusy(true);
        try
        {
            string confirmed = await _client.SetFileLogLevelAsync(requested);
            _currentFileLogLevel = confirmed;
            SelectLogLevel(FileLogLevelComboBox, confirmed);
            ShowStatus(
                $"输出到文件的日志等级已切换为 {confirmed}",
                InfoBarSeverity.Success);
        }
        catch (Exception exception)
        {
            SelectLogLevel(FileLogLevelComboBox, previous);
            string eventId = _client.ReportLocalException(
                "diagnostics.file_log_level_change_failed",
                "切换文件日志等级失败",
                exception);
            ShowStatus($"切换文件日志等级失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            SetLogLevelBusy(false);
        }
    }

    private void ApplyLogLevels(string guiLevel, string fileLevel)
    {
        _currentGuiLogLevel = guiLevel;
        _currentFileLogLevel = fileLevel;
        SelectLogLevel(GuiLogLevelComboBox, guiLevel);
        SelectLogLevel(FileLogLevelComboBox, fileLevel);
    }

    private void SelectLogLevel(ComboBox comboBox, string level)
    {
        _synchronizingLogLevel = true;
        try
        {
            comboBox.SelectedItem = comboBox.Items
                .OfType<ComboBoxItem>()
                .FirstOrDefault(item => string.Equals(
                    item.Tag as string,
                    level,
                    StringComparison.Ordinal));
        }
        finally
        {
            _synchronizingLogLevel = false;
        }
    }

    private void SetLogLevelBusy(bool busy)
    {
        _logLevelRequestInFlight = busy;
        LogLevelProgress.IsActive = busy;
        LogLevelProgress.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;
        GuiLogLevelComboBox.IsEnabled = !busy && _client.IsRunning;
        FileLogLevelComboBox.IsEnabled = !busy && _client.IsRunning;
    }

    private void OpenRepositoryInVsCode_Click(object sender, RoutedEventArgs e)
    {
        string? root = RepositoryLocator.FindRoot();
        if (root is null)
        {
            ShowStatus("找不到仓库根目录，无法使用 VS Code 打开", InfoBarSeverity.Error);
            return;
        }
        LaunchExternalTool("Code.exe", root, root, "VS Code");
    }

    private void OpenPolishConfigInNotepadPlusPlus_Click(object sender, RoutedEventArgs e)
    {
        string? root = RepositoryLocator.FindRoot();
        if (root is null)
        {
            ShowStatus("找不到仓库根目录，无法定位 polish.yaml", InfoBarSeverity.Error);
            return;
        }

        string polishConfigPath = Path.Combine(root, "config", "polish", "polish.yaml");
        if (!File.Exists(polishConfigPath))
        {
            ShowStatus($"找不到配置文件：{polishConfigPath}", InfoBarSeverity.Error);
            return;
        }
        LaunchExternalTool("notepad++.exe", polishConfigPath, root, "Notepad++");
    }

    private void OpenCoreTextLog_Click(object sender, RoutedEventArgs e)
    {
        string? sessionDirectory = _client.CurrentCoreSessionDirectory;
        if (sessionDirectory is null)
        {
            ShowStatus("当前 core 日志 session 未知", InfoBarSeverity.Error);
            return;
        }
        OpenHighestSegment(sessionDirectory, "log");
    }

    private void OpenWinUiTextLog_Click(object sender, RoutedEventArgs e)
    {
        if (WinUiDiagnostics.Session is not { } session)
        {
            ShowStatus("当前 WinUI 日志 session 未知", InfoBarSeverity.Error);
            return;
        }
        OpenHighestSegment(session.SessionDirectory, "log");
    }

    private void OpenHighestSegment(string sessionDirectory, string extension)
    {
        string? segment = Directory.Exists(sessionDirectory)
            ? Directory.EnumerateFiles(sessionDirectory, $"events.s*.{extension}", SearchOption.TopDirectoryOnly)
                .OrderByDescending(Path.GetFileName, StringComparer.Ordinal)
                .FirstOrDefault()
            : null;
        if (segment is null)
        {
            ShowStatus($"当前 session 中找不到 {extension} 日志", InfoBarSeverity.Error);
            return;
        }
        LaunchExternalTool("notepad++.exe", segment, sessionDirectory, "Notepad++");
    }

    private void OpenRuntimeLogDirectoryInVsCode_Click(object sender, RoutedEventArgs e)
    {
        string logDirectory = GetRuntimeLogDirectory();
        if (!Directory.Exists(logDirectory))
        {
            ShowStatus($"找不到日志目录：{logDirectory}", InfoBarSeverity.Error);
            return;
        }
        LaunchExternalTool("Code.exe", logDirectory, logDirectory, "VS Code");
    }

    private static string GetRuntimeLogDirectory()
    {
        string? configured = Environment.GetEnvironmentVariable("CAPSWRITER_LOG_DIR");
        if (!string.IsNullOrWhiteSpace(configured))
        {
            return Path.GetFullPath(Environment.ExpandEnvironmentVariables(configured));
        }
        string localAppData = Environment.GetFolderPath(
            Environment.SpecialFolder.LocalApplicationData);
        return Path.Combine(localAppData, "CapsWriter-Offline", "Logs");
    }

    private void LaunchExternalTool(
        string executable,
        string target,
        string workingDirectory,
        string displayName)
    {
        try
        {
            ProcessStartInfo startInfo = new()
            {
                FileName = executable,
                WorkingDirectory = workingDirectory,
                UseShellExecute = true,
            };
            startInfo.ArgumentList.Add(target);
            Process.Start(startInfo);
            ShowStatus($"已交给 {displayName} 打开", InfoBarSeverity.Success);
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "diagnostics.external_tool_launch_failed",
                $"启动 {displayName} 失败",
                exception,
                new Dictionary<string, object?> { ["tool"] = displayName });
            ShowStatus(
                $"启动 {displayName} 失败（事件 {eventId}）",
                InfoBarSeverity.Error);
        }
    }

    private void ShowStatus(string message, InfoBarSeverity severity)
    {
        StatusBar.Message = message;
        StatusBar.Severity = severity;
        StatusBar.IsOpen = true;
    }
}
