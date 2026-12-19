using System.Diagnostics;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace CapsWriter_WinUI.Pages;

public sealed partial class SettingsPage : Page
{
    private readonly PythonServiceClient _client;
    private readonly ModelPicker _polish;
    private readonly ModelPicker _translation;
    private readonly LightingEffectsSettings _lighting;
    private readonly DispatcherTimer _previewTimer = new() { Interval = TimeSpan.FromSeconds(4) };
    private ScreenGlowOverlay? _preview;
    private bool _previewActive;
    private bool _synchronizingLighting = true;
    private bool _synchronizingLogLevel;
    private bool _logLevelRequestInFlight;
    private string _currentGuiLogLevel = "INFO";
    private string _currentFileLogLevel = "INFO";
    private bool _synchronizingTrim = true;
    private bool _trimRequestInFlight;
    private bool _trimLongPauses = true;
    private bool _trimSettingLoaded;
    private long _trimGeneration;
    private bool _refreshAfterTrim;
    private ConfigurationState _postprocessing = new();
    private PostprocessingValues? _pendingPostprocessing;
    private sealed record PostprocessingValues(bool Trim, int Pause, int Pad, int Boundary, double Speed);

    public SettingsPage()
    {
        _lighting = ((App)Application.Current).LightingEffects;
        InitializeComponent();
        _client = ((App)Application.Current).ServiceClient;
        _polish = new(PolishModelComboBox, PostprocessingModelSetting.Polish, SaveModelAsync);
        _translation = new(TranslationModelComboBox, PostprocessingModelSetting.Translation, SaveModelAsync);
        _previewTimer.Tick += (_, _) => EndLightingPreview();
        SynchronizeLighting();
    }

    private async void Page_Loaded(object sender, RoutedEventArgs e)
    {
        _client.ConnectionStateChanged += Client_ConnectionStateChanged;
        await RefreshLogLevelAsync(showError: false);
        await RefreshConfigurationAsync(showError: false);
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e)
    {
        EndLightingPreview();
        _preview?.Dispose();
        _preview = null;
        _client.ConnectionStateChanged -= Client_ConnectionStateChanged;
        DisableModelPickers();
    }

    private void SynchronizeLighting()
    {
        _synchronizingLighting = true;
        LightingEffectsPreferences settings = _lighting.Current;
        LightingEnabledToggle.IsOn = settings.Enabled;
        LightingBrightnessSlider.Value = settings.Brightness;
        LightingWidthSlider.Value = settings.Width;
        LightingFadeSlider.Value = settings.FadeSpeed;
        LightingStageSlider.Value = settings.StageSpeed;
        LightingBrightnessValue.Text = $"{settings.Brightness:0}%";
        LightingWidthValue.Text = $"{settings.Width:0}";
        LightingFadeValue.Text = $"{settings.FadeSpeed:0.##}×";
        LightingStageValue.Text = $"{settings.StageSpeed:0.##}×";
        LightingControls.IsHitTestVisible = settings.Enabled;
        LightingControls.Opacity = settings.Enabled ? 1 : 0.5;
        LightingBrightnessSlider.IsEnabled = settings.Enabled;
        LightingWidthSlider.IsEnabled = settings.Enabled;
        LightingFadeSlider.IsEnabled = settings.Enabled;
        LightingStageSlider.IsEnabled = settings.Enabled;
        LightingPreviewButton.IsEnabled = settings.Enabled;
        if (!settings.Enabled) EndLightingPreview();
        _synchronizingLighting = false;
    }

    private void Lighting_Changed(object sender, RoutedEventArgs e) => SaveLighting();

    private void Lighting_ValueChanged(object sender, Microsoft.UI.Xaml.Controls.Primitives.RangeBaseValueChangedEventArgs e) =>
        SaveLighting();

    private void SaveLighting()
    {
        if (_synchronizingLighting) return;
        try
        {
            _lighting.Update(new(
                LightingEnabledToggle.IsOn,
                LightingBrightnessSlider.Value,
                LightingWidthSlider.Value,
                LightingFadeSlider.Value,
                LightingStageSlider.Value));
        }
        catch (Exception exception)
        {
            _client.ReportLocalException("settings.lighting_save_failed", "保存光效设置失败", exception);
            ShowStatus("保存光效设置失败", InfoBarSeverity.Error);
        }
        SynchronizeLighting();
    }

    private void LightingPreview_Click(object sender, RoutedEventArgs e)
    {
        if (_previewActive)
        {
            EndLightingPreview();
            return;
        }
        try
        {
            _preview ??= new ScreenGlowOverlay(_lighting);
            _preview.SetStage((LightingPreviewStage.SelectedItem as ComboBoxItem)?.Tag as string ?? "listening");
            _preview.ShowAtCursor();
            _previewActive = true;
            LightingPreviewButton.Content = "结束预览";
            _previewTimer.Stop();
            _previewTimer.Start();
        }
        catch (Exception exception)
        {
            EndLightingPreview();
            _preview?.Dispose();
            _preview = null;
            _client.ReportLocalException("settings.lighting_preview_failed", "预览光效失败", exception);
            ShowStatus("预览光效失败", InfoBarSeverity.Error);
        }
    }

    private void EndLightingPreview()
    {
        _previewTimer.Stop();
        _preview?.Hide();
        _previewActive = false;
        LightingPreviewButton.Content = "预览光效";
    }

    private void LightingReset_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            _lighting.Update(new());
            SynchronizeLighting();
        }
        catch (Exception exception)
        {
            _client.ReportLocalException("settings.lighting_reset_failed", "重置光效设置失败", exception);
            ShowStatus("重置光效设置失败", InfoBarSeverity.Error);
        }
    }

    private void Client_ConnectionStateChanged(object? sender, string state) =>
        DispatcherQueue.TryEnqueue(async () =>
        {
            if (!IsLoaded || state != _client.ConnectionState) return;
            if (_client.IsRunning && _client.LastSnapshot is not null)
            {
                await RefreshLogLevelAsync(showError: false);
                await RefreshConfigurationAsync(showError: false);
            }
            else
            {
                DisableModelPickers();
                GuiLogLevelComboBox.IsEnabled = false;
                FileLogLevelComboBox.IsEnabled = false;
                PostprocessingControls.IsEnabled = false;
            }
        });

    private async void Refresh_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            await Task.WhenAll(
                RefreshLogLevelAsync(showError: true),
                RefreshConfigurationAsync(showError: true));
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "diagnostics.refresh_failed",
                "刷新设置信息失败",
                exception);
            ShowStatus($"刷新失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
    }

    private sealed class ModelPicker
    {
        private readonly ComboBox _box;
        private bool _synchronizing;
        private bool _disableOnClose;
        private string? _pending;

        public PostprocessingModelSetting Setting { get; }
        public int Version { get; private set; }
        public string Current { get; private set; } = string.Empty;

        public ModelPicker(ComboBox box, PostprocessingModelSetting setting,
            Func<ModelPicker, string, Task> save)
        {
            _box = box;
            Setting = setting;
            foreach (var (label, model) in setting.Choices)
                box.Items.Add(new ComboBoxItem { Content = label, Tag = model });

            box.SelectionChanged += async (_, _) =>
            {
                if (_synchronizing || !box.IsEnabled || _disableOnClose
                    || box.SelectedItem is not ComboBoxItem { Tag: string requested })
                    return;
                Version++;
                _pending = null;
                await save(this, requested);
            };
            box.DropDownClosed += (_, _) =>
            {
                if (_pending is { } model) Select(model);
                if (_disableOnClose) Disable();
            };
        }

        public void Disable()
        {
            Version++;
            _pending = null;
            _disableOnClose = _box.IsDropDownOpen;
            if (!_disableOnClose) _box.IsEnabled = false;
        }

        public void Select(string model)
        {
            Current = model;
            _disableOnClose = false;
            _box.IsEnabled = true;
            if (_box.IsDropDownOpen)
            {
                _pending = model;
                return;
            }

            _pending = null;
            _synchronizing = true;
            try
            {
                _box.SelectedItem = _box.Items.OfType<ComboBoxItem>()
                    .FirstOrDefault(item => item.Tag as string == model);
            }
            finally
            {
                _synchronizing = false;
            }
        }
    }

    private void DisableModelPickers()
    {
        _polish.Disable();
        _translation.Disable();
    }

    private async Task SaveModelAsync(ModelPicker picker, string requested)
    {
        int version = picker.Version;
        var setting = picker.Setting;
        try
        {
            string confirmed = await _client.SetPostprocessingModelAsync(setting, requested);
            if (version != picker.Version) return;
            picker.Select(confirmed);
            string selection = confirmed.Length == 0 ? "跟随润色模型" : confirmed;
            _client.ReportLocalLog(
                $"{setting.Label}已切换为 {selection}",
                "INFO",
                $"configuration.{setting.LogKey}_changed");
        }
        catch (Exception exception)
        {
            string message = $"切换{setting.Label}失败";
            _client.ReportLocalException(
                $"configuration.{setting.LogKey}_change_failed", message, exception);
            if (version == picker.Version)
            {
                picker.Select(picker.Current);
                ShowStatus(message, InfoBarSeverity.Error);
                await RefreshConfigurationAsync(showError: false);
            }
        }
    }

    private void SynchronizeTrimLongPauses()
    {
        _synchronizingTrim = true;
        TrimLongPausesToggle.IsOn = _trimLongPauses;
        LongPauseBox.Value = _postprocessing.LongPauseMs;
        SpeechPadBox.Value = _postprocessing.SpeechPadMs;
        BoundarySilenceBox.Value = _postprocessing.BoundarySilenceMs;
        AutoSpeedSlider.Value = _postprocessing.AutoSpeed;
        UpdatePostprocessingLabels();
        _synchronizingTrim = false;
        PostprocessingControls.IsEnabled = _trimSettingLoaded && !_trimRequestInFlight
            && _trimGeneration == _client.ReadyGenerationId;
    }

    private async Task RefreshConfigurationAsync(bool showError)
    {
        if (_trimRequestInFlight)
        {
            _refreshAfterTrim = true;
            return;
        }
        long generation = _client.ReadyGenerationId;
        if (generation == 0 || _client.LastSnapshot is null)
        {
            _trimSettingLoaded = false;
            DisableModelPickers();
            PostprocessingControls.IsEnabled = false;
            return;
        }
        int polishVersion = _polish.Version;
        int translationVersion = _translation.Version;
        _trimRequestInFlight = true;
        PostprocessingControls.IsEnabled = false;
        try
        {
            ConfigurationState configuration = await _client.GetConfigurationAsync();
            if (generation != _client.ReadyGenerationId) return;
            _trimGeneration = generation;
            if (polishVersion == _polish.Version) _polish.Select(configuration.LlmModel);
            if (translationVersion == _translation.Version) _translation.Select(configuration.TranslationModel);
            _trimLongPauses = configuration.TrimLongPauses;
            _postprocessing = configuration;
            _trimSettingLoaded = true;
        }
        catch (Exception exception)
        {
            _trimSettingLoaded = false;
            _client.ReportLocalException("settings.configuration_read_failed", "读取后处理设置失败", exception);
            if (showError) ShowStatus("读取后处理设置失败", InfoBarSeverity.Error);
        }
        finally
        {
            _trimRequestInFlight = false;
            SynchronizeTrimLongPauses();
            RunPendingRefresh();
        }
    }

    private void RunPendingRefresh()
    {
        if (!_refreshAfterTrim) return;
        _refreshAfterTrim = false;
        if (IsLoaded) DispatcherQueue.TryEnqueue(async () => await RefreshConfigurationAsync(false));
    }

    private async void TrimLongPauses_Toggled(object sender, RoutedEventArgs e)
    {
        if (_synchronizingTrim) return;
        UpdatePostprocessingLabels();
        await PersistPostprocessingAsync();
    }

    private async void Postprocessing_ValueChanged(object sender, Microsoft.UI.Xaml.Controls.Primitives.RangeBaseValueChangedEventArgs e)
    {
        if (_synchronizingTrim) return;
        UpdatePostprocessingLabels();
        await PersistPostprocessingAsync();
    }

    private async void Postprocessing_NumberChanged(NumberBox sender, NumberBoxValueChangedEventArgs args)
    {
        if (_synchronizingTrim || !double.IsFinite(args.NewValue)) return;
        double rounded = Math.Clamp(Math.Round(args.NewValue, MidpointRounding.AwayFromZero), sender.Minimum, sender.Maximum);
        if (sender.Value != rounded)
        {
            _synchronizingTrim = true;
            sender.Value = rounded;
            _synchronizingTrim = false;
        }
        await PersistPostprocessingAsync();
    }

    private void UpdatePostprocessingLabels()
    {
        AutoSpeedValue.Text = $"{AutoSpeedSlider.Value:0.##}×";
        TrimParameterControls.IsEnabled = TrimLongPausesToggle.IsOn;
    }

    private async Task PersistPostprocessingAsync()
    {
        if (!_trimSettingLoaded || _trimGeneration != _client.ReadyGenerationId) return;
        _pendingPostprocessing = new(
            TrimLongPausesToggle.IsOn, NumberValueOrConfirmed(LongPauseBox, _postprocessing.LongPauseMs),
            NumberValueOrConfirmed(SpeechPadBox, _postprocessing.SpeechPadMs), NumberValueOrConfirmed(BoundarySilenceBox, _postprocessing.BoundarySilenceMs),
            Math.Round(AutoSpeedSlider.Value, 2));
        if (_trimRequestInFlight) return;
        _trimRequestInFlight = true;
        try
        {
            while (_pendingPostprocessing is { } requested)
            {
                _pendingPostprocessing = null;
                try
                {
                    var confirmed = await _client.SetRecordingPostprocessingAsync(
                        requested.Trim, requested.Pause, requested.Pad, requested.Boundary, requested.Speed);
                    if (_trimGeneration != _client.ReadyGenerationId) break;
                    _postprocessing = confirmed;
                    _trimLongPauses = _postprocessing.TrimLongPauses;
                }
                catch (TimeoutException exception)
                {
                    _client.ReportLocalException("settings.postprocessing_timeout", "录音后处理设置确认超时", exception);
                    PostprocessingControls.IsEnabled = false;
                    ShowStatus("设置确认超时，正在重新读取", InfoBarSeverity.Warning);
                    // Commands execute in order. Read behind the timed-out write
                    // before considering a newer edit, never replay the timed-out one.
                    try
                    {
                        if (_trimGeneration != _client.ReadyGenerationId) break;
                        var current = await _client.GetConfigurationAsync();
                        if (_trimGeneration != _client.ReadyGenerationId) break;
                        _postprocessing = current;
                        _trimLongPauses = current.TrimLongPauses;
                        ShowStatus("已重新读取录音后处理设置", InfoBarSeverity.Informational);
                    }
                    catch (Exception readError)
                    {
                        _trimSettingLoaded = false;
                        _client.ReportLocalException("settings.postprocessing_reconcile_failed", "读取录音后处理设置失败", readError);
                        ShowStatus("未能确认设置，请刷新", InfoBarSeverity.Error);
                        break;
                    }
                }
                catch (Exception exception)
                {
                    _client.ReportLocalException("settings.postprocessing_save_failed", "保存录音后处理设置失败", exception);
                    ShowStatus("保存录音后处理设置失败", InfoBarSeverity.Error);
                    if (_trimGeneration != _client.ReadyGenerationId) break;
                }
            }
        }
        finally
        {
            _pendingPostprocessing = null;
            _trimRequestInFlight = false;
            if (_trimSettingLoaded) SynchronizeTrimLongPauses();
            RunPendingRefresh();
        }
    }

    private static int NumberValueOrConfirmed(NumberBox box, int confirmed) =>
        double.IsFinite(box.Value) ? (int)Math.Round(box.Value, MidpointRounding.AwayFromZero) : confirmed;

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

    private void OpenPolishConfigInZed_Click(object sender, RoutedEventArgs e)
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
        LaunchExternalTool("zed.exe", polishConfigPath, root, "Zed");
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
        LaunchExternalTool("zed.exe", segment, sessionDirectory, "Zed");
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
