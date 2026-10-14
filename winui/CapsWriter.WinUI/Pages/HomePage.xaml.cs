using System.Collections.ObjectModel;
using System.Globalization;
using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Windows.ApplicationModel.DataTransfer;

namespace CapsWriter_WinUI.Pages;

public sealed partial class HomePage : Page
{
    private const string PauseGlyph = "\uE769";
    private const string PlayGlyph = "\uE768";
    private readonly PythonServiceClient _client;
    private readonly DispatcherQueueTimer _constraintTimer;
    private readonly LatestAudioPlayer _audioPlayer;
    private bool _subscribed;
    private bool _applyingSnapshot;
    private bool _constraintDirty;
    private string? _lastSnapshotConstraint;
    private string? _requestedModelKey;
    private string? _requestedInputDeviceId;
    private IReadOnlyList<ModelState>? _pendingModelOptions;
    private string? _pendingActiveModelKey;
    private bool _hasPendingModelSnapshot;
    private string? _pendingPolishModel;
    private bool _hasPendingPolishModel;
    private bool _disablePolishModelWhenClosed;
    private bool _synchronizingPolishModel;
    private bool _polishModelRequestInFlight;
    private string _currentPolishModel = string.Empty;
    private ScrollViewer? _logScrollViewer;

    public ObservableCollection<LogEntry> LogEntries { get; } = [];
    public ObservableCollection<ModelState> ModelOptions { get; } = [];
    public ObservableCollection<InputDeviceState> InputDeviceOptions { get; } = [];

    public HomePage()
    {
        InitializeComponent();
        ModelComboBox.ItemsSource = ModelOptions;
        _client = ((App)Application.Current).ServiceClient;
        _audioPlayer = ((App)Application.Current).AudioPlayer;
        _constraintTimer = DispatcherQueue.CreateTimer();
        _constraintTimer.Interval = TimeSpan.FromMilliseconds(400);
        _constraintTimer.IsRepeating = false;
        _constraintTimer.Tick += ConstraintTimer_Tick;
    }

    private async void Page_Loaded(object sender, RoutedEventArgs e)
    {
        if (!_subscribed)
        {
            _client.LogReceived += Client_LogReceived;
            _client.SnapshotReceived += Client_SnapshotReceived;
            _client.ConnectionStateChanged += Client_ConnectionStateChanged;
            _client.DailyInputCountChanged += Client_DailyInputCountChanged;
            _audioPlayer.PlaybackStateChanged += AudioPlayer_PlaybackStateChanged;
            _audioPlayer.PlaybackFailed += AudioPlayer_PlaybackFailed;
            _subscribed = true;
        }
        SetLogAreaState(_client.ConnectionState);
        foreach (LogEntry entry in _client.RecentLogs)
        {
            AddLogEntry(entry);
        }
        // Navigation always resumes following after the restored logs are laid out.
        DispatcherQueue.TryEnqueue(DispatcherQueuePriority.Low, ResumeLogFollowing);
        if (_client.LastSnapshot is { } snapshot)
        {
            ApplySnapshot(snapshot);
        }
        await RefreshPolishModelAsync();
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e)
    {
        if (_logScrollViewer is not null)
        {
            _logScrollViewer.ViewChanging -= LogScrollViewer_ViewChanging;
            _logScrollViewer = null;
        }
        if (!_subscribed)
        {
            return;
        }
        _client.LogReceived -= Client_LogReceived;
        _client.SnapshotReceived -= Client_SnapshotReceived;
        _client.ConnectionStateChanged -= Client_ConnectionStateChanged;
        _client.DailyInputCountChanged -= Client_DailyInputCountChanged;
        _audioPlayer.PlaybackStateChanged -= AudioPlayer_PlaybackStateChanged;
        _audioPlayer.PlaybackFailed -= AudioPlayer_PlaybackFailed;
        _subscribed = false;
    }

    private void Client_LogReceived(object? sender, LogEntry entry) =>
        DispatcherQueue.TryEnqueue(() => AddLogEntry(entry));

    private void Client_SnapshotReceived(object? sender, ServiceSnapshot snapshot) =>
        DispatcherQueue.TryEnqueue(() => ApplySnapshot(snapshot));

    private void Client_ConnectionStateChanged(object? sender, string state) =>
        DispatcherQueue.TryEnqueue(async () =>
        {
            SetLogAreaState(state);
            InputDeviceButton.IsEnabled = _client.IsRunning && InputDeviceOptions.Count > 0;
            if (_client.IsRunning)
            {
                await RefreshPolishModelAsync();
            }
            else
            {
                SetPolishModelEnabled(false);
            }
        });

    private void Client_DailyInputCountChanged(object? sender, int count) =>
        DispatcherQueue.TryEnqueue(() => SetDailyInputCount(count));

    private void AudioPlayer_PlaybackStateChanged(object? sender, bool playing) =>
        DispatcherQueue.TryEnqueue(() =>
        {
            PlaybackIcon.Glyph = playing ? PauseGlyph : PlayGlyph;
            ToolTipService.SetToolTip(PlaybackButton, playing ? "停止播放" : "播放最近录音");
        });

    private void AudioPlayer_PlaybackFailed(object? sender, string message) =>
        DispatcherQueue.TryEnqueue(() =>
            _client.ReportLocalLog($"播放失败：{message}", "ERROR", "audio.playback_failed"));

    private void AddLogEntry(LogEntry entry)
    {
        if (LogEntries.Count >= 500)
        {
            LogEntries.RemoveAt(0);
        }
        LogEntries.Add(entry);
    }

    private void LogList_Loaded(object sender, RoutedEventArgs e)
    {
        if (_logScrollViewer is not null)
        {
            return;
        }
        _logScrollViewer = FindDescendant<ScrollViewer>(LogList);
        if (_logScrollViewer is not null)
        {
            _logScrollViewer.ViewChanging += LogScrollViewer_ViewChanging;
        }
    }

    private void LogScrollViewer_ViewChanging(
        object? sender,
        ScrollViewerViewChangingEventArgs e)
    {
        if (_logScrollViewer is null || LogList.ItemsPanelRoot is not ItemsStackPanel panel)
        {
            return;
        }
        // Follow the tail only while the user is at the bottom. Keeping visible
        // items anchored also preserves history when the 500-entry buffer trims.
        bool atBottom = e.FinalView.VerticalOffset >= _logScrollViewer.ScrollableHeight - 2;
        panel.ItemsUpdatingScrollMode = atBottom
            ? ItemsUpdatingScrollMode.KeepLastItemInView
            : ItemsUpdatingScrollMode.KeepItemsInView;
    }

    private void ResumeLogFollowing()
    {
        if (!IsLoaded
            || LogList.Visibility != Visibility.Visible
            || LogList.ActualHeight <= 0
            || _logScrollViewer is null
            || LogList.ItemsPanelRoot is not ItemsStackPanel panel)
        {
            return;
        }
        panel.ItemsUpdatingScrollMode = ItemsUpdatingScrollMode.KeepLastItemInView;
        if (_logScrollViewer.ScrollableHeight > 0)
        {
            _logScrollViewer.ChangeView(null, _logScrollViewer.ScrollableHeight, null, true);
        }
    }

    private static T? FindDescendant<T>(DependencyObject parent) where T : DependencyObject
    {
        int childCount = VisualTreeHelper.GetChildrenCount(parent);
        for (int index = 0; index < childCount; index++)
        {
            DependencyObject child = VisualTreeHelper.GetChild(parent, index);
            if (child is T match)
            {
                return match;
            }
            if (FindDescendant<T>(child) is { } descendant)
            {
                return descendant;
            }
        }
        return null;
    }

    private void SetLogAreaState(string state)
    {
        bool showLogs = state == "运行中";
        LogHeader.Visibility = showLogs ? Visibility.Visible : Visibility.Collapsed;
        LogList.Visibility = showLogs ? Visibility.Visible : Visibility.Collapsed;
        LogStatusText.Text = state;
        LogStatusText.Visibility = showLogs ? Visibility.Collapsed : Visibility.Visible;
    }

    private void ApplySnapshot(ServiceSnapshot snapshot)
    {
        _applyingSnapshot = true;
        try
        {
            RetryLatestButton.IsEnabled = !snapshot.Service.Recording
                && !snapshot.Service.Transcribing;

            SyncInputDeviceOptions(snapshot.InputDevices);
            string? activeModelKey = snapshot.ActiveModel?.Key;
            if (_requestedModelKey == activeModelKey)
            {
                _requestedModelKey = null;
            }
            ApplyModelPickerSnapshot(snapshot.Models, _requestedModelKey ?? activeModelKey);
            string? selectedInputId = snapshot.InputDevices.FirstOrDefault(item => item.Selected)?.Id;
            if (_requestedInputDeviceId == selectedInputId)
            {
                _requestedInputDeviceId = null;
            }
            SelectInputDevice(
                _requestedInputDeviceId ?? selectedInputId,
                snapshot.ActiveInputDeviceName);
            ModelState? active = snapshot.ActiveModel;
            ApplyRealtimeToggleState(active);
            SetDailyInputCount(snapshot.DailyInputCount);
            DailyDurationText.Text = FormatDuration(snapshot.DailyAudioDurationSeconds);
            DailyDensityText.Text = FormatDensity(snapshot.DailyInputDensity);
            AverageLevelText.Text = FormatAudioLevel(snapshot.LatestAudioLevels.AverageDbfs);
            PeakLevelText.Text = FormatAudioLevel(snapshot.LatestAudioLevels.PeakDbfs);
            TranscriptionSpeedText.Text = FormatRatio(snapshot.LatestRequestMetrics.TranscriptionSpeedRatio);
            TranscriptionTtftText.Text = FormatMilliseconds(snapshot.LatestRequestMetrics.TranscriptionTtftMs);
            PolishElapsedText.Text = FormatMilliseconds(snapshot.LatestRequestMetrics.PolishElapsedMs);
            PolishTtftText.Text = FormatMilliseconds(snapshot.LatestRequestMetrics.PolishTtftMs);

            if (!_constraintDirty && SessionConstraintBox.FocusState == FocusState.Unfocused)
            {
                _lastSnapshotConstraint = snapshot.SessionConstraint;
                if (!string.Equals(
                        SessionConstraintBox.Text,
                        snapshot.SessionConstraint,
                        StringComparison.Ordinal))
                {
                    SessionConstraintBox.Text = snapshot.SessionConstraint;
                }
                bool hasConstraint = !string.IsNullOrWhiteSpace(snapshot.SessionConstraint);
                SetConstraintState(hasConstraint ? "已生效" : "未设置", hasConstraint);
            }
        }
        finally
        {
            _applyingSnapshot = false;
        }
    }

    private void SessionConstraintBox_TextChanged(object sender, TextChangedEventArgs e)
    {
        if (_applyingSnapshot)
        {
            return;
        }
        // Snapshot hydration is display-only. This equality guard also protects
        // against a deferred TextChanged notification after _applyingSnapshot
        // has been cleared: a snapshot value must never be written back merely
        // because the page displayed it.
        if (!_constraintDirty
            && string.Equals(
                SessionConstraintBox.Text,
                _lastSnapshotConstraint,
                StringComparison.Ordinal))
        {
            return;
        }
        _constraintDirty = true;
        SetConstraintState("待应用");
        _constraintTimer.Stop();
        _constraintTimer.Start();
    }

    private async void ConstraintTimer_Tick(DispatcherQueueTimer sender, object args)
    {
        try
        {
            SetConstraintState("正在应用…");
            await _client.SetSessionConstraintAsync(SessionConstraintBox.Text);
            _constraintDirty = false;
            bool hasConstraint = !string.IsNullOrWhiteSpace(SessionConstraintBox.Text);
            SetConstraintState(hasConstraint ? "已生效" : "未设置", hasConstraint);
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "configuration.session_constraint_failed",
                "应用会话约束失败",
                exception);
            SetConstraintState($"应用失败（事件 {eventId}）");
        }
    }

    private void SetConstraintState(string text, bool isEffective = false)
    {
        ConstraintStateText.Text = text;
        ConstraintStateText.Visibility = isEffective
            ? Visibility.Collapsed
            : Visibility.Visible;
    }

    private void SyncModelOptions(IReadOnlyList<ModelState> models)
    {
        bool unchanged = ModelOptions.Count == models.Count;
        for (int index = 0; unchanged && index < models.Count; index++)
        {
            ModelState current = ModelOptions[index];
            ModelState incoming = models[index];
            unchanged = current.Key == incoming.Key
                && current.ModelName == incoming.ModelName
                && current.ProviderName == incoming.ProviderName
                && current.InputMode == incoming.InputMode
                && current.InputModes.SequenceEqual(incoming.InputModes);
        }
        if (unchanged)
        {
            return;
        }

        ModelOptions.Clear();
        foreach (ModelState model in models)
        {
            ModelOptions.Add(model);
        }
    }

    private void ApplyModelPickerSnapshot(IReadOnlyList<ModelState> models, string? activeModelKey)
    {
        if (ModelComboBox.IsDropDownOpen)
        {
            _pendingModelOptions = models.ToArray();
            _pendingActiveModelKey = activeModelKey;
            _hasPendingModelSnapshot = true;
            return;
        }

        SyncModelOptions(models);
        SelectModel(activeModelKey);
    }

    private void ModelComboBox_DropDownClosed(object sender, object e)
    {
        if (!_hasPendingModelSnapshot || _pendingModelOptions is not { } models)
        {
            return;
        }

        string? activeModelKey = _pendingActiveModelKey;
        _pendingModelOptions = null;
        _pendingActiveModelKey = null;
        _hasPendingModelSnapshot = false;

        bool wasApplyingSnapshot = _applyingSnapshot;
        _applyingSnapshot = true;
        try
        {
            SyncModelOptions(models);
            SelectModel(activeModelKey);
        }
        finally
        {
            _applyingSnapshot = wasApplyingSnapshot;
        }
    }

    private void SelectModel(string? key)
    {
        if ((ModelComboBox.SelectedItem as ModelState)?.Key == key)
        {
            return;
        }
        ModelComboBox.SelectedItem = ModelOptions.FirstOrDefault(model => model.Key == key);
    }

    private async Task RefreshPolishModelAsync()
    {
        if (_polishModelRequestInFlight)
        {
            return;
        }
        if (!_client.IsRunning)
        {
            SetPolishModelEnabled(false);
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
            _client.ReportLocalException(
                "configuration.polish_model_read_failed",
                "读取润色模型失败",
                exception);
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
            _client.ReportLocalLog(
                $"润色模型已切换为 {confirmed}",
                "INFO",
                "configuration.polish_model_changed");
        }
        catch (Exception exception)
        {
            SelectPolishModel(previous);
            _client.ReportLocalException(
                "configuration.polish_model_change_failed",
                "切换润色模型失败",
                exception);
        }
        finally
        {
            SetPolishModelBusy(false);
        }
    }

    private void SelectPolishModel(string model)
    {
        if (PolishModelComboBox.IsDropDownOpen)
        {
            _pendingPolishModel = model;
            _hasPendingPolishModel = true;
            return;
        }

        _pendingPolishModel = null;
        _hasPendingPolishModel = false;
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

    private void PolishModelComboBox_DropDownClosed(object sender, object e)
    {
        if (_hasPendingPolishModel && _pendingPolishModel is { } model)
        {
            _pendingPolishModel = null;
            _hasPendingPolishModel = false;
            SelectPolishModel(model);
        }

        if (_disablePolishModelWhenClosed)
        {
            _disablePolishModelWhenClosed = false;
            PolishModelComboBox.IsEnabled = false;
        }
    }

    private void SetPolishModelBusy(bool busy)
    {
        _polishModelRequestInFlight = busy;
        SetPolishModelEnabled(_client.IsRunning);
    }

    private void SetPolishModelEnabled(bool enabled)
    {
        if (!enabled && PolishModelComboBox.IsDropDownOpen)
        {
            _disablePolishModelWhenClosed = true;
            return;
        }

        _disablePolishModelWhenClosed = false;
        PolishModelComboBox.IsEnabled = enabled;
    }

    private void SyncInputDeviceOptions(IReadOnlyList<InputDeviceState> devices)
    {
        if (InputDeviceOptions.Count == devices.Count
            && InputDeviceOptions.Select(item => (item.Id, item.Name))
                .SequenceEqual(devices.Select(item => (item.Id, item.Name))))
        {
            return;
        }
        InputDeviceOptions.Clear();
        InputDeviceMenuFlyout.Items.Clear();
        foreach (InputDeviceState device in devices)
        {
            InputDeviceOptions.Add(device);
            RadioMenuFlyoutItem item = new()
            {
                Text = device.Name,
                Tag = device.Id,
                GroupName = "InputDevices",
            };
            item.Click += InputDeviceMenuItem_Click;
            InputDeviceMenuFlyout.Items.Add(item);
        }
        InputDeviceButton.IsEnabled = _client.IsRunning && InputDeviceOptions.Count > 0;
    }

    private void SelectInputDevice(string? id, string? activeName = null)
    {
        InputDeviceState? selected = InputDeviceOptions.FirstOrDefault(item => item.Id == id);
        foreach (RadioMenuFlyoutItem item in InputDeviceMenuFlyout.Items.OfType<RadioMenuFlyoutItem>())
        {
            item.IsChecked = string.Equals(item.Tag as string, id, StringComparison.Ordinal);
        }
        string fullName = string.IsNullOrWhiteSpace(activeName) ? selected?.Name ?? "" : activeName;
        int detailsStart = fullName.IndexOf(" (", StringComparison.Ordinal);
        CurrentMicrophoneText.Text = detailsStart > 0
            ? fullName[..detailsStart]
            : fullName.Length > 0 ? fullName : "未选择";
        ToolTipService.SetToolTip(CurrentMicrophoneText, fullName);
        ToolTipService.SetToolTip(
            InputDeviceButton,
            fullName.Length > 0 ? $"选择麦克风：{fullName}" : "选择麦克风");
    }

    private void ApplyRealtimeToggleState(ModelState? model)
    {
        bool supportsRealtime = model?.InputModes.Contains("live_audio") == true;
        bool supportsFile = model?.InputModes.Contains("file_upload") == true;
        bool canChangeMode = supportsRealtime && supportsFile;

        RealtimeToggle.Visibility = Visibility.Visible;
        RealtimeToggle.IsEnabled = canChangeMode;
        RealtimeToggle.IsOn = supportsRealtime
            && (!supportsFile || model?.InputMode == "live_audio");

        string toolTip = model is null
            ? "当前没有可用的转录模型"
            : canChangeMode
                ? "切换实时音频或录音结束后上传文件"
                : supportsRealtime
                    ? "当前模型仅支持实时音频，无法切换为文件上传"
                    : supportsFile
                        ? "当前模型仅支持文件上传，无法切换为实时音频"
                        : "当前模型没有可用的音频输入模式";
        ToolTipService.SetToolTip(RealtimeToggle, toolTip);
    }

    private void ClearLog()
    {
        LogEntries.Clear();
        if (LogList.ItemsPanelRoot is ItemsStackPanel panel)
        {
            panel.ItemsUpdatingScrollMode = ItemsUpdatingScrollMode.KeepLastItemInView;
        }
    }

    private void ClearLog_Click(object sender, RoutedEventArgs e) => ClearLog();

    private void ClearLogAccelerator_Invoked(
        KeyboardAccelerator sender,
        KeyboardAcceleratorInvokedEventArgs args)
    {
        ClearLog();
        args.Handled = true;
    }

    private void SetDailyInputCount(int count) =>
        DailyInputText.Text = $"{Math.Max(0, count):N0} 字";

    private static string FormatAudioLevel(double? level) =>
        level is double value && double.IsFinite(value)
            ? $"{value.ToString("F1", CultureInfo.InvariantCulture)} dBFS"
            : "N/A";

    private static string FormatDuration(double? seconds)
    {
        if (seconds is not double value
            || !double.IsFinite(value)
            || value < 0
            || value > TimeSpan.MaxValue.TotalSeconds)
        {
            return "N/A";
        }
        TimeSpan duration = TimeSpan.FromSeconds(Math.Round(value));
        return duration.TotalHours >= 1
            ? $"{(int)duration.TotalHours}:{duration.Minutes:00}:{duration.Seconds:00}"
            : $"{duration.Minutes}:{duration.Seconds:00}";
    }

    private static string FormatDensity(double? density) =>
        density is double value && double.IsFinite(value) && value >= 0
            ? $"{value.ToString("F1", CultureInfo.InvariantCulture)} 字/min"
            : "N/A";

    private static string FormatRatio(double? ratio) =>
        ratio is double value && double.IsFinite(value) && value >= 0
            ? $"{value.ToString("F1", CultureInfo.InvariantCulture)}x"
            : "N/A";

    private static string FormatMilliseconds(double? milliseconds) =>
        milliseconds is double value && double.IsFinite(value) && value >= 0
            ? $"{(value / 1000).ToString("F2", CultureInfo.InvariantCulture)} s"
            : "N/A";

    private async void ModelComboBox_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_applyingSnapshot || ModelComboBox.SelectedItem is not ModelState model)
        {
            return;
        }
        if (_client.LastSnapshot?.ActiveModel?.Key == model.Key)
        {
            return;
        }
        _requestedModelKey = model.Key;
        try
        {
            await _client.SetActiveModelAsync(model);
        }
        catch (Exception exception)
        {
            _requestedModelKey = null;
            _applyingSnapshot = true;
            try
            {
                SelectModel(_client.LastSnapshot?.ActiveModel?.Key);
            }
            finally
            {
                _applyingSnapshot = false;
            }
            _client.ReportLocalException(
                "configuration.model_switch_failed",
                "切换模型失败",
                exception);
        }
    }

    private async void InputDeviceMenuItem_Click(object sender, RoutedEventArgs e)
    {
        if (_applyingSnapshot
            || sender is not RadioMenuFlyoutItem { Tag: string deviceId })
        {
            return;
        }
        string? selectedId = _client.LastSnapshot?.InputDevices.FirstOrDefault(item => item.Selected)?.Id;
        if (selectedId == deviceId)
        {
            return;
        }
        _requestedInputDeviceId = deviceId;
        try
        {
            await _client.SetInputDeviceAsync(deviceId);
        }
        catch (Exception exception)
        {
            _requestedInputDeviceId = null;
            _applyingSnapshot = true;
            try
            {
                SelectInputDevice(selectedId, _client.LastSnapshot?.ActiveInputDeviceName);
            }
            finally
            {
                _applyingSnapshot = false;
            }
            _client.ReportLocalException(
                "configuration.input_device_switch_failed",
                "切换输入设备失败",
                exception);
        }
    }

    private async void RealtimeToggle_Toggled(object sender, RoutedEventArgs e)
    {
        if (_applyingSnapshot
            || !RealtimeToggle.IsEnabled
            || ModelComboBox.SelectedItem is not ModelState model)
        {
            return;
        }
        try
        {
            await _client.SetModelModeAsync(model, RealtimeToggle.IsOn ? "live_audio" : "file_upload");
        }
        catch (Exception exception)
        {
            _client.ReportLocalException(
                "configuration.mode_switch_failed",
                "切换音频模式失败",
                exception);
        }
    }

    private async void RetryLatest_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            await _client.RetryLatestAsync();
            AddLogEntry(LogEntry.Local(
                "INFO",
                "transcription.retry_submitted",
                "已开始重试最近一次录音"));
        }
        catch (Exception exception)
        {
            _client.ReportLocalException("transcription.retry_failed", "重试失败", exception);
        }
    }

    private async void CopyLatestResult_Click(object sender, RoutedEventArgs e)
    {
        CopyLatestResultButton.IsEnabled = false;
        try
        {
            string? text = await _client.GetLastRequestResultAsync();
            if (string.IsNullOrWhiteSpace(text))
            {
                _client.ReportLocalLog(
                    "没有可复制的最终结果",
                    "DEBUG",
                    "clipboard.latest_result_unavailable");
                return;
            }
            DataPackage dataPackage = new();
            dataPackage.SetText(text);
            Clipboard.SetContent(dataPackage);
            try
            {
                Clipboard.Flush();
            }
            catch (Exception exception)
            {
                _client.ReportLocalException(
                    "clipboard.flush_failed",
                    "剪贴板持久化失败，但最后结果仍可使用",
                    exception,
                    level: "WARNING");
            }
            _client.ReportLocalLog(
                $"已复制最后结果：text_length={text.Length}",
                "DEBUG",
                "clipboard.latest_result_copied");
        }
        catch (Exception exception)
        {
            _client.ReportLocalException(
                "clipboard.latest_result_copy_failed",
                "复制最后结果失败",
                exception);
        }
        finally
        {
            CopyLatestResultButton.IsEnabled = true;
        }
    }

    private async void Playback_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            await _audioPlayer.ToggleAsync(_client);
        }
        catch (Exception exception)
        {
            _client.ReportLocalException(
                "audio.latest_playback_failed",
                "播放最近录音失败",
                exception);
        }
    }
}

public sealed class ModelComboBoxTemplateSelector : DataTemplateSelector
{
    public DataTemplate SelectedItemTemplate { get; set; } = null!;

    public DataTemplate MenuItemTemplate { get; set; } = null!;

    protected override DataTemplate SelectTemplateCore(object item) => MenuItemTemplate;

    protected override DataTemplate SelectTemplateCore(object item, DependencyObject container) =>
        container is ComboBoxItem ? MenuItemTemplate : SelectedItemTemplate;
}
