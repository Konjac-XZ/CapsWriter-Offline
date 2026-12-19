using System.Collections.ObjectModel;
using System.Globalization;
using System.Text;
using CapsWriter.Diagnostics;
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
    private int _constraintVersion;
    private int _logRefreshQueued;
    private int _modelVersion;
    private int _inputVersion;
    private string? _lastSnapshotConstraint;
    private IReadOnlyList<ModelState>? _pendingModelOptions;
    private string? _pendingActiveModelKey;
    private bool _hasPendingModelSnapshot;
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

    private void Monitor_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        bool stacked = MonitorScroll.ActualWidth < 520;
        Grid.SetRow(StatusCard, stacked ? 1 : 0);
        Grid.SetColumn(StatusCard, stacked ? 0 : 1);
        StatusCard.Width = stacked ? double.NaN : 242;
        StatusCard.Margin = stacked ? new Thickness(0, 10, 0, 0) : new Thickness(10, 0, 0, 0);
        // Bound the virtualized log even when the outer viewer needs to scroll.
        LogCard.Height = Math.Max(160, MonitorScroll.ActualHeight - DetailsGrid.ActualHeight - 10);
    }

    private void Toolbar_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        const double actionsWidth = 166 + 8 + 4 * 32 + 3 * 8;
        double modelSpace = e.NewSize.Width - 8 - actionsWidth;
        bool wrap = modelSpace < 166;
        ModelColumn.Width = new GridLength(Math.Min(220, wrap ? e.NewSize.Width : modelSpace));
        Grid.SetRow(Actions, wrap ? 1 : 0);
        Grid.SetColumn(Actions, wrap ? 0 : 1);
        Grid.SetColumnSpan(Actions, wrap ? 2 : 1);
        Actions.Margin = wrap ? new Thickness(0, 8, 0, 0) : new Thickness(8, 0, 0, 0);
        bool stackButtons = e.NewSize.Width < actionsWidth;
        Grid.SetRow(ActionButtons, stackButtons ? 1 : 0);
        Grid.SetColumn(ActionButtons, stackButtons ? 0 : 1);
    }

    private void Page_Loaded(object sender, RoutedEventArgs e)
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
        UpdateConnectionState();
        SetPlaybackState(_audioPlayer.IsPlaying);
        LogEntries.Clear();
        RefreshLogs();
        // Navigation always resumes following after the restored logs are laid out.
        DispatcherQueue.TryEnqueue(DispatcherQueuePriority.Low, ResumeLogFollowing);
        if (_client.LastSnapshot is { } snapshot)
        {
            ApplySnapshot(snapshot);
        }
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

    private void Client_LogReceived(object? sender, LogEntry entry)
    {
        // The client owns the bounded queue. Notifications are wakeups only:
        // a callback racing with Page_Loaded must not replay the same entry.
        if (Interlocked.Exchange(ref _logRefreshQueued, 1) != 0) return;
        if (!DispatcherQueue.TryEnqueue(DispatcherQueuePriority.Low, () =>
        {
            Interlocked.Exchange(ref _logRefreshQueued, 0);
            if (_subscribed) RefreshLogs();
        }))
        {
            Interlocked.Exchange(ref _logRefreshQueued, 0);
        }
    }

    private void Client_SnapshotReceived(object? sender, ServiceSnapshot snapshot) =>
        DispatcherQueue.TryEnqueue(() =>
        {
            if (_subscribed && ReferenceEquals(snapshot, _client.LastSnapshot))
            {
                ApplySnapshot(snapshot);
            }
        });

    private void Client_ConnectionStateChanged(object? sender, string state) =>
        DispatcherQueue.TryEnqueue(() =>
        {
            if (!_subscribed || state != _client.ConnectionState) return;
            UpdateConnectionState();
        });

    private void Client_DailyInputCountChanged(object? sender, int count) =>
        DispatcherQueue.TryEnqueue(() => SetDailyInputCount(count));

    private void AudioPlayer_PlaybackStateChanged(object? sender, bool playing) =>
        DispatcherQueue.TryEnqueue(() => SetPlaybackState(playing));

    private void SetPlaybackState(bool playing)
    {
        PlaybackIcon.Glyph = playing ? PauseGlyph : PlayGlyph;
        ToolTipService.SetToolTip(PlaybackButton, playing ? "停止播放" : "播放最近录音");
    }

    private void AudioPlayer_PlaybackFailed(object? sender, string message) =>
        DispatcherQueue.TryEnqueue(() =>
            _client.ReportLocalLog($"播放失败：{message}", "ERROR", "audio.playback_failed"));

    private void RefreshLogs()
    {
        var (reset, items) = _client.ReadLogsAfter(LogEntries.Count == 0 ? null : LogEntries[^1]);
        if (reset) LogEntries.Clear();
        foreach (LogEntry entry in items)
        {
            if (LogEntries.Count >= 500) LogEntries.RemoveAt(0);
            LogEntries.Add(entry);
        }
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

    private void UpdateConnectionState()
    {
        string state = _client.ConnectionState;
        LogStatusText.Text = state == "运行中" ? string.Empty : state;
        ToolTipService.SetToolTip(LogStatusText, LogStatusText.Text);
        if (_client.LastSnapshot is null)
        {
            SessionConstraintBox.IsEnabled = false;
            InputDeviceButton.IsEnabled = false;
            ModelComboBox.IsEnabled = false;
            RecognitionModeComboBox.IsEnabled = false;
            RetryLatestButton.IsEnabled = false;
        }
    }

    private void ApplySnapshot(ServiceSnapshot snapshot)
    {
        _applyingSnapshot = true;
        try
        {
            RetryLatestButton.IsEnabled = !snapshot.Service.Recording
                && !snapshot.Service.Transcribing;

            SyncInputDeviceOptions(snapshot.InputDevices);
            InputDeviceButton.IsEnabled = InputDeviceOptions.Count > 0;
            ModelComboBox.IsEnabled = snapshot.Models.Count > 0;
            ApplyModelPickerSnapshot(snapshot.Models, snapshot.ActiveModel?.Key);
            string? selectedInputId = snapshot.InputDevices.FirstOrDefault(item => item.Selected)?.Id;
            SelectInputDevice(selectedInputId, snapshot.ActiveInputDeviceName);
            ApplyRecognitionMode(snapshot.ActiveModel);
            SetDailyInputCount(snapshot.DailyInputCount);
            DailyDeliveryCountText.Text = $"{Math.Max(0, snapshot.DailyDeliveryCount):N0} 次";
            DailyDurationText.Text = FormatDuration(snapshot.DailyAudioDurationSeconds);
            DailyDensityText.Text = FormatDensity(snapshot.DailyInputDensity);
            AverageLevelText.Text = FormatAudioLevel(snapshot.LatestAudioLevels.AverageDbfs);
            PeakLevelText.Text = FormatAudioLevel(snapshot.LatestAudioLevels.PeakDbfs);
            TranscriptionTtftText.Text = FormatMilliseconds(snapshot.LatestRequestMetrics.TranscriptionTtftMs);
            PolishTtftText.Text = FormatMilliseconds(snapshot.LatestRequestMetrics.PolishTtftMs);

            SessionConstraintBox.IsEnabled = true;
            if (!_constraintDirty && SessionConstraintBox.FocusState == FocusState.Unfocused)
            {
                if (!string.Equals(
                        SessionConstraintBox.Text,
                        snapshot.SessionConstraint,
                        StringComparison.Ordinal))
                {
                    SessionConstraintBox.Text = snapshot.SessionConstraint;
                }
                _lastSnapshotConstraint = SessionConstraintBox.Text;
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
        _constraintVersion++;
        _constraintTimer.Stop();
        // Python slices Unicode code points, whereas MaxLength counts UTF-16 units.
        if (SessionConstraintBox.Text.EnumerateRunes().Count() > 8000)
        {
            SetConstraintState("超过 8000 字");
            return;
        }
        SetConstraintState("待应用");
        _constraintTimer.Start();
    }

    private async void ConstraintTimer_Tick(DispatcherQueueTimer sender, object args)
    {
        int version = _constraintVersion;
        string text = SessionConstraintBox.Text;
        try
        {
            SetConstraintState("正在应用…");
            var result = await _client.SetSessionConstraintAsync(text);
            if (version != _constraintVersion || text != SessionConstraintBox.Text) return;
            string? confirmed = result.GetProperty("session_constraint").GetString();
            if (confirmed != text.Trim())
            {
                throw new InvalidDataException("任务指示与后端确认值不一致");
            }
            _lastSnapshotConstraint = text;
            _constraintDirty = false;
            bool hasConstraint = !string.IsNullOrWhiteSpace(confirmed);
            SetConstraintState(hasConstraint ? "已生效" : "未设置", hasConstraint);
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "configuration.session_constraint_failed",
                "应用会话约束失败",
                exception);
            if (version == _constraintVersion && text == SessionConstraintBox.Text)
            {
                SetConstraintState($"应用失败（事件 {eventId}）");
            }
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
                && current.FinalRedecode == incoming.FinalRedecode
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

    private void ApplyRecognitionMode(ModelState? model)
    {
        var options = RecognitionModeOption.ForModel(model?.InputModes, model?.FinalRedecode);
        RecognitionModeComboBox.ItemsSource = options;
        RecognitionModeComboBox.IsEnabled = options.Count > 1;
        RecognitionModeComboBox.SelectedItem = options.FirstOrDefault(
            option => option.Matches(model?.InputMode, model?.FinalRedecode))
            ?? options.FirstOrDefault();
    }

    private void ClearLog()
    {
        _client.ClearLogs();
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
        // The previous snapshot can still name A during a user-initiated A → B → A.
        // Submit each intent and let the post-command snapshot settle the selection.
        int version = ++_modelVersion;
        _pendingActiveModelKey = model.Key;
        try
        {
            await _client.SetActiveModelAsync(model);
        }
        catch (Exception exception)
        {
            _client.ReportLocalException(
                "configuration.model_switch_failed",
                "切换模型失败",
                exception);
            if (version == _modelVersion && _client.LastSnapshot is { } snapshot)
            {
                ApplySnapshot(snapshot);
            }
        }
    }

    private async void InputDeviceMenuItem_Click(object sender, RoutedEventArgs e)
    {
        if (_applyingSnapshot
            || sender is not RadioMenuFlyoutItem { Tag: string deviceId })
        {
            return;
        }
        int version = ++_inputVersion;
        try
        {
            await _client.SetInputDeviceAsync(deviceId);
        }
        catch (Exception exception)
        {
            _client.ReportLocalException(
                "configuration.input_device_switch_failed",
                "切换输入设备失败",
                exception);
            if (version == _inputVersion && _client.LastSnapshot is { } snapshot)
            {
                ApplySnapshot(snapshot);
            }
        }
    }

    private async void RecognitionModeComboBox_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_applyingSnapshot
            || !RecognitionModeComboBox.IsEnabled
            || RecognitionModeComboBox.SelectedItem is not RecognitionModeOption option
            || ModelComboBox.SelectedItem is not ModelState model)
        {
            return;
        }
        try
        {
            await _client.SetModelModeAsync(model, option);
        }
        catch (Exception exception)
        {
            _client.ReportLocalException(
                "configuration.mode_switch_failed",
                "切换识别模式失败",
                exception);
            if (_client.LastSnapshot is { } snapshot)
            {
                ApplySnapshot(snapshot);
            }
        }
    }

    private async void RetryLatest_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            await _client.RetryLatestAsync();
            _client.ReportLocalLog(
                "已开始重试最近一次录音",
                "INFO",
                "transcription.retry_submitted");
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
