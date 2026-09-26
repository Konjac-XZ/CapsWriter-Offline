using System.Collections.ObjectModel;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;

namespace CapsWriter_WinUI.Pages;

public sealed partial class ReflectionPage : Page
{
    private const int PreferencePageSize = 20;
    private readonly PythonServiceClient _client;
    private readonly DispatcherQueueTimer _preferenceSearchTimer;
    private IReadOnlyList<LearnedPreferenceState> _allPreferences = [];
    private ScrollViewer? _preferencesScrollViewer;
    private int _filteredPreferenceTotal;
    private bool _preferenceControlsReady;
    private bool _subscribed;
    private bool _loadingPreferences;
    private bool _mutatingPreferences;
    private bool _startingLearning;
    private bool _pageLoaded;
    private double _lastAppliedReflectionCompletion = double.MinValue;
    private double? _pendingReflectionCompletion;
    private Task? _automaticPreferenceRefreshTask;

    public ObservableCollection<LearnedPreferenceState> Preferences { get; } = [];

    public ReflectionPage()
    {
        InitializeComponent();
        PreferencesList.ItemsSource = Preferences;
        _client = ((App)Application.Current).ServiceClient;
        _preferenceSearchTimer = DispatcherQueue.CreateTimer();
        _preferenceSearchTimer.Interval = TimeSpan.FromMilliseconds(300);
        _preferenceSearchTimer.IsRepeating = false;
        _preferenceSearchTimer.Tick += PreferenceSearchTimer_Tick;
        ReviewFilter.SelectedIndex = 0;
        PreferenceSort.SelectedIndex = 0;
        _preferenceControlsReady = true;
    }

    private async void Page_Loaded(object sender, RoutedEventArgs e)
    {
        _pageLoaded = true;
        double? reflectionCompletion = null;
        if (!_subscribed)
        {
            _client.SnapshotReceived += Client_SnapshotReceived;
            _subscribed = true;
        }
        if (_client.LastSnapshot is { } snapshot)
        {
            Apply(snapshot.Reflection);
            reflectionCompletion = SuccessfulReflectionCompletion(snapshot.Reflection);
        }
        if (await LoadPreferencesAsync())
        {
            AcknowledgeReflectionCompletion(reflectionCompletion);
        }
        TryStartAutomaticPreferenceRefresh();
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e)
    {
        _pageLoaded = false;
        _pendingReflectionCompletion = null;
        _preferenceSearchTimer.Stop();
        if (!_subscribed)
        {
            return;
        }
        _client.SnapshotReceived -= Client_SnapshotReceived;
        _subscribed = false;
        if (_preferencesScrollViewer is not null)
        {
            _preferencesScrollViewer.ViewChanged -= PreferencesScrollViewer_ViewChanged;
            _preferencesScrollViewer = null;
        }
    }

    private void Client_SnapshotReceived(object? sender, ServiceSnapshot snapshot) =>
        DispatcherQueue.TryEnqueue(() =>
        {
            Apply(snapshot.Reflection);
            QueueAutomaticPreferenceRefresh(snapshot.Reflection);
        });

    private void Apply(ReflectionState state)
    {
        string phase = state.Enabled ? FormatPhase(state.Phase) : "已关闭";
        PhaseText.Text = state.Enabled
            && string.Equals(state.Phase, "processing", StringComparison.Ordinal)
                ? $"{phase}（{state.ActiveEventCount} 个）"
                : phase;
        PendingText.Text = (state.Storage?.Corrections.Pending ?? 0).ToString();
        PreferenceText.Text = (state.Storage?.Preferences.Values.Sum() ?? 0).ToString();
        UpdateStartLearningButtonState(state);
    }

    private void QueueAutomaticPreferenceRefresh(ReflectionState state)
    {
        if (SuccessfulReflectionCompletion(state) is not double completion
            || completion <= _lastAppliedReflectionCompletion)
        {
            return;
        }
        _pendingReflectionCompletion = Math.Max(
            _pendingReflectionCompletion ?? double.MinValue,
            completion);
        TryStartAutomaticPreferenceRefresh();
    }

    private void TryStartAutomaticPreferenceRefresh()
    {
        if (!_pageLoaded
            || _loadingPreferences
            || _mutatingPreferences
            || _pendingReflectionCompletion is null
            || _pendingReflectionCompletion <= _lastAppliedReflectionCompletion
            || _automaticPreferenceRefreshTask is { IsCompleted: false })
        {
            return;
        }
        _automaticPreferenceRefreshTask = RefreshPreferencesAfterReflectionAsync();
    }

    private async Task RefreshPreferencesAfterReflectionAsync()
    {
        bool restartIfPending = true;
        try
        {
            while (_pageLoaded
                && !_mutatingPreferences
                && _pendingReflectionCompletion is double completion)
            {
                _pendingReflectionCompletion = null;
                if (completion <= _lastAppliedReflectionCompletion)
                {
                    continue;
                }
                int requestedCount = LearnedPreferenceRefreshPolicy.GetRequestCount(
                    _allPreferences.Count,
                    PreferencePageSize);
                bool refreshed = await LoadPreferencesAsync(
                    requestedCount,
                    showProgress: false,
                    preserveExistingOnFailure: true,
                    preserveLoadedPrefix: true);
                if (!refreshed)
                {
                    if (_pageLoaded)
                    {
                        _pendingReflectionCompletion = Math.Max(
                            _pendingReflectionCompletion ?? double.MinValue,
                            completion);
                    }
                    restartIfPending = false;
                    break;
                }
                AcknowledgeReflectionCompletion(completion);
            }
        }
        finally
        {
            _automaticPreferenceRefreshTask = null;
            if (restartIfPending)
            {
                TryStartAutomaticPreferenceRefresh();
            }
        }
    }

    private void AcknowledgeReflectionCompletion(double? completion)
    {
        if (completion is not double value)
        {
            return;
        }
        _lastAppliedReflectionCompletion = Math.Max(
            _lastAppliedReflectionCompletion,
            value);
        if (_pendingReflectionCompletion <= _lastAppliedReflectionCompletion)
        {
            _pendingReflectionCompletion = null;
        }
    }

    private static double? SuccessfulReflectionCompletion(ReflectionState state) =>
        LearnedPreferenceRefreshPolicy.CanChangePreferences(state.LastOutcome)
        && state.LastCompletedAt is double completion
            ? completion
            : null;

    private async void ReloadPreferences_Click(object sender, RoutedEventArgs e) =>
        await LoadPreferencesAsync();

    private async void StartLearning_Click(object sender, RoutedEventArgs e)
    {
        if (_startingLearning)
        {
            return;
        }
        _startingLearning = true;
        StartLearningButton.IsEnabled = false;
        try
        {
            System.Text.Json.JsonElement result = await _client.StartPersonalizationLearningAsync();
            bool accepted = result.TryGetProperty("accepted", out System.Text.Json.JsonElement acceptedValue)
                && acceptedValue.ValueKind is System.Text.Json.JsonValueKind.True;
            if (!accepted)
            {
                string reason = result.TryGetProperty("reason", out System.Text.Json.JsonElement reasonValue)
                    ? reasonValue.GetString() ?? "unknown"
                    : "unknown";
                throw new InvalidOperationException($"Python 后端未接受学习请求：{reason}");
            }
            bool queued = result.TryGetProperty("queued", out System.Text.Json.JsonElement queuedValue)
                && queuedValue.ValueKind is System.Text.Json.JsonValueKind.True;
            PhaseText.Text = queued ? "等待当前学习完成" : "正在检查";
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "personalization.manual_start_failed",
                "开始学习失败",
                exception);
            ContentDialog error = new()
            {
                XamlRoot = XamlRoot,
                Title = "开始学习失败",
                Content = $"操作失败（事件 {eventId}）",
                CloseButtonText = "关闭",
            };
            await error.ShowAsync();
        }
        finally
        {
            _startingLearning = false;
            UpdateStartLearningButtonState(_client.LastSnapshot?.Reflection);
        }
    }

    private void UpdateStartLearningButtonState(ReflectionState? state)
    {
        StartLearningButton.IsEnabled = !_startingLearning
            && state?.Enabled is true
            && !string.Equals(state.Phase, "processing", StringComparison.Ordinal);
    }

    private async void ClearPersonalization_Click(object sender, RoutedEventArgs e)
    {
        if (_mutatingPreferences)
        {
            return;
        }
        ContentDialog confirmation = new()
        {
            XamlRoot = XamlRoot,
            Title = "清空全部学习数据？",
            Content = "这会删除修正队列、已学习偏好和反思运行记录；最近上屏内容、每日统计和任务约束不会受影响",
            PrimaryButtonText = "清空",
            CloseButtonText = "取消",
            DefaultButton = ContentDialogButton.Close,
        };
        if (await confirmation.ShowAsync() != ContentDialogResult.Primary)
        {
            return;
        }
        await RunPreferenceMutationAsync(
            () => _client.ClearPersonalizationAsync(),
            "清空学习数据失败");
    }

    private async void DeletePreference_Click(object sender, RoutedEventArgs e)
    {
        LearnedPreferenceState? preference = FindPreference(sender);
        if (preference is null || _mutatingPreferences)
        {
            return;
        }
        await RunPreferenceMutationAsync(
            () => _client.DeleteLearnedPreferenceAsync(preference.Id),
            "删除偏好失败");
    }

    private async void ToggleReview_Click(object sender, RoutedEventArgs e)
    {
        LearnedPreferenceState? preference = FindPreference(sender);
        if (preference is null || _mutatingPreferences)
        {
            return;
        }
        await RunPreferenceMutationAsync(
            () => _client.SetLearnedPreferenceReviewedAsync(preference.Id, !preference.UserReviewed),
            "更新审核状态失败");
    }

    private async void AddPreference_Click(object sender, RoutedEventArgs e)
    {
        if (_mutatingPreferences)
        {
            return;
        }
        LearnedPreferenceState? created = await ShowPreferenceEditorAsync(
            new LearnedPreferenceState
            {
                Kind = "terminology",
                Status = "active",
            },
            "手动添加偏好");
        if (created is null)
        {
            return;
        }
        await RunPreferenceMutationAsync(
            () => _client.CreateLearnedPreferenceAsync(created),
            "添加偏好失败");
    }

    private async void EditPreference_Click(object sender, RoutedEventArgs e)
    {
        LearnedPreferenceState? preference = FindPreference(sender);
        if (preference is null || _mutatingPreferences)
        {
            return;
        }
        LearnedPreferenceState? updated = await ShowPreferenceEditorAsync(
            preference,
            "编辑学习偏好");
        if (updated is null)
        {
            return;
        }
        updated.Id = preference.Id;
        await RunPreferenceMutationAsync(
            () => _client.UpdateLearnedPreferenceAsync(updated),
            "保存偏好失败");
    }

    private async Task<LearnedPreferenceState?> ShowPreferenceEditorAsync(
        LearnedPreferenceState preference,
        string title)
    {
        TextBox preferredValueBox = new()
        {
            Header = "首选内容",
            Text = preference.PreferredValue,
            MaxLength = 200,
        };
        TextBox avoidValuesBox = new()
        {
            Header = "避免内容（每行一项）",
            AcceptsReturn = true,
            TextWrapping = TextWrapping.Wrap,
            MinHeight = 72,
        };
        // Assign Text only after AcceptsReturn is enabled. Setting multiline text
        // while the control is still single-line truncates it at the first break.
        avoidValuesBox.Text = string.Join(Environment.NewLine, preference.AvoidValues);
        TextBox keywordsBox = new()
        {
            Header = "检索触发词（每行一项）",
            AcceptsReturn = true,
            TextWrapping = TextWrapping.Wrap,
            MinHeight = 72,
        };
        keywordsBox.Text = string.Join(Environment.NewLine, preference.Keywords);
        ComboBox kindBox = BuildOptionBox(
            "类型",
            new (string Value, string Label)[]
            {
                ("terminology", "术语"),
                ("spelling", "拼写"),
                ("casing", "大小写"),
                ("punctuation", "标点"),
                ("formatting", "格式"),
                ("style", "风格"),
                ("avoidance", "规避"),
            },
            preference.Kind);
        ComboBox statusBox = BuildOptionBox(
            "状态",
            new (string Value, string Label)[]
            {
                ("active", "生效"),
                ("candidate", "候选"),
                ("superseded", "已替代"),
            },
            preference.Status);
        StackPanel editor = new() { Spacing = 10, MinWidth = 440 };
        editor.Children.Add(preferredValueBox);
        editor.Children.Add(kindBox);
        editor.Children.Add(statusBox);
        editor.Children.Add(avoidValuesBox);
        editor.Children.Add(keywordsBox);

        ContentDialog dialog = new()
        {
            XamlRoot = XamlRoot,
            Title = title,
            Content = editor,
            PrimaryButtonText = "保存",
            CloseButtonText = "取消",
            DefaultButton = ContentDialogButton.Primary,
        };
        if (await dialog.ShowAsync() != ContentDialogResult.Primary)
        {
            return null;
        }

        return new LearnedPreferenceState
        {
            Kind = SelectedOption(kindBox),
            PreferredValue = preferredValueBox.Text.Trim(),
            AvoidValues = ParseLines(avoidValuesBox.Text),
            Keywords = ParseLines(keywordsBox.Text),
            Status = SelectedOption(statusBox),
        };
    }

    private async Task RunPreferenceMutationAsync(
        Func<Task<System.Text.Json.JsonElement>> operation,
        string errorTitle)
    {
        _mutatingPreferences = true;
        PreferencesProgress.IsActive = true;
        try
        {
            await operation();
            await LoadPreferencesAsync(Math.Max(PreferencePageSize, _allPreferences.Count));
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "personalization.mutation_failed",
                errorTitle,
                exception);
            ContentDialog error = new()
            {
                XamlRoot = XamlRoot,
                Title = errorTitle,
                Content = $"操作失败（事件 {eventId}）",
                CloseButtonText = "关闭",
            };
            await error.ShowAsync();
        }
        finally
        {
            PreferencesProgress.IsActive = false;
            _mutatingPreferences = false;
            TryStartAutomaticPreferenceRefresh();
        }
    }

    private LearnedPreferenceState? FindPreference(object sender)
    {
        if (sender is not Button button || button.Tag is null)
        {
            return null;
        }
        if (!int.TryParse(button.Tag.ToString(), out int id))
        {
            return null;
        }
        return _allPreferences.FirstOrDefault(preference => preference.Id == id);
    }

    private static ComboBox BuildOptionBox(
        string header,
        IEnumerable<(string Value, string Label)> options,
        string selectedValue)
    {
        ComboBox comboBox = new() { Header = header, HorizontalAlignment = HorizontalAlignment.Stretch };
        foreach ((string value, string label) in options)
        {
            comboBox.Items.Add(new ComboBoxItem { Content = label, Tag = value });
        }
        comboBox.SelectedItem = comboBox.Items
            .OfType<ComboBoxItem>()
            .FirstOrDefault(item => string.Equals(item.Tag?.ToString(), selectedValue, StringComparison.Ordinal))
            ?? comboBox.Items[0];
        return comboBox;
    }

    private static string SelectedOption(ComboBox comboBox) =>
        (comboBox.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? string.Empty;

    private static List<string> ParseLines(string text) =>
        text.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries)
            .Select(value => value.Trim())
            .Where(value => value.Length > 0)
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .ToList();

    private async Task<bool> LoadPreferencesAsync(
        int requestedCount = PreferencePageSize,
        bool showProgress = true,
        bool preserveExistingOnFailure = false,
        bool preserveLoadedPrefix = false)
    {
        if (_loadingPreferences)
        {
            return false;
        }
        _loadingPreferences = true;
        if (showProgress)
        {
            PreferencesProgress.IsActive = true;
        }
        ReviewFilter.IsEnabled = false;
        PreferenceSort.IsEnabled = false;
        if (!preserveExistingOnFailure)
        {
            EmptyPreferencesText.Visibility = Visibility.Collapsed;
        }
        try
        {
            string review = SelectedTag(ReviewFilter, "unreviewed");
            string sort = SelectedTag(PreferenceSort, "updated_desc");
            LearnedPreferencesResult result = await _client.GetLearnedPreferencesAsync(
                Math.Clamp(requestedCount, PreferencePageSize, 500),
                0,
                "all",
                review,
                sort,
                PreferenceSearchBox.Text.Trim());
            if (!showProgress && !_pageLoaded)
            {
                return false;
            }
            if (preserveLoadedPrefix)
            {
                int retainedCount = LearnedPreferenceRefreshPolicy.GetRetainedPrefixCount(
                    _allPreferences.Select(preference => preference.Id).ToList(),
                    result.Items.Select(preference => preference.Id).ToList(),
                    _allPreferences.Count);
                _allPreferences = result.Items.Take(retainedCount).ToList();
            }
            else
            {
                _allPreferences = result.Items;
            }
            _filteredPreferenceTotal = result.FilteredTotal;
            SynchronizePreferences(_allPreferences);
            UpdatePreferenceListState();
            PreferenceText.Text = result.Total.ToString();
            return true;
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                preserveExistingOnFailure
                    ? "personalization.preferences_refresh_failed"
                    : "personalization.preferences_read_failed",
                "读取偏好失败",
                exception,
                level: preserveExistingOnFailure ? "WARNING" : "ERROR");
            if (preserveExistingOnFailure)
            {
                return false;
            }
            _allPreferences = [];
            _filteredPreferenceTotal = 0;
            Preferences.Clear();
            DisplayedPreferenceCountText.Text = string.Empty;
            EmptyPreferencesText.Text = $"读取偏好失败（事件 {eventId}）";
            EmptyPreferencesText.Visibility = Visibility.Visible;
            return false;
        }
        finally
        {
            if (showProgress)
            {
                PreferencesProgress.IsActive = false;
            }
            ReviewFilter.IsEnabled = true;
            PreferenceSort.IsEnabled = true;
            _loadingPreferences = false;
            TryStartAutomaticPreferenceRefresh();
        }
    }

    private async void ReviewFilter_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_preferenceControlsReady)
        {
            await LoadPreferencesAsync();
        }
    }

    private async void PreferenceSort_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_preferenceControlsReady)
        {
            await LoadPreferencesAsync();
        }
    }

    private void OpenPreferenceSearch_Click(object sender, RoutedEventArgs e)
    {
        OpenPreferenceSearchButton.Visibility = Visibility.Collapsed;
        ReviewFilter.Visibility = Visibility.Collapsed;
        PreferenceSort.Visibility = Visibility.Collapsed;
        PreferenceSearchPanel.Visibility = Visibility.Visible;
        PreferenceSearchBox.Focus(FocusState.Programmatic);
    }

    private async void ClosePreferenceSearch_Click(object sender, RoutedEventArgs e)
    {
        _preferenceSearchTimer.Stop();
        bool hadQuery = !string.IsNullOrWhiteSpace(PreferenceSearchBox.Text);
        PreferenceSearchBox.Text = string.Empty;
        PreferenceSearchPanel.Visibility = Visibility.Collapsed;
        OpenPreferenceSearchButton.Visibility = Visibility.Visible;
        ReviewFilter.Visibility = Visibility.Visible;
        PreferenceSort.Visibility = Visibility.Visible;
        if (hadQuery)
        {
            if (_loadingPreferences)
            {
                _preferenceSearchTimer.Start();
            }
            else
            {
                await LoadPreferencesAsync();
            }
        }
    }

    private void PreferenceSearchBox_TextChanged(
        AutoSuggestBox sender,
        AutoSuggestBoxTextChangedEventArgs args)
    {
        if (!_preferenceControlsReady
            || args.Reason is not AutoSuggestionBoxTextChangeReason.UserInput)
        {
            return;
        }
        _preferenceSearchTimer.Stop();
        _preferenceSearchTimer.Start();
    }

    private async void PreferenceSearchTimer_Tick(DispatcherQueueTimer sender, object args)
    {
        sender.Stop();
        if (_loadingPreferences)
        {
            sender.Start();
            return;
        }
        await LoadPreferencesAsync();
    }

    private async Task LoadNextPreferencePageAsync()
    {
        if (_loadingPreferences || _allPreferences.Count >= _filteredPreferenceTotal)
        {
            return;
        }
        _loadingPreferences = true;
        PreferencesProgress.IsActive = true;
        ReviewFilter.IsEnabled = false;
        PreferenceSort.IsEnabled = false;
        try
        {
            LearnedPreferencesResult result = await _client.GetLearnedPreferencesAsync(
                PreferencePageSize,
                _allPreferences.Count,
                "all",
                SelectedTag(ReviewFilter, "unreviewed"),
                SelectedTag(PreferenceSort, "updated_desc"),
                PreferenceSearchBox.Text.Trim());
            _allPreferences = _allPreferences
                .Concat(result.Items)
                .DistinctBy(preference => preference.Id)
                .ToList();
            _filteredPreferenceTotal = result.FilteredTotal;
            SynchronizePreferences(_allPreferences);
            UpdatePreferenceListState();
            PreferenceText.Text = result.Total.ToString();
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "personalization.preferences_page_failed",
                "继续读取偏好失败",
                exception);
            EmptyPreferencesText.Text = $"继续读取偏好失败（事件 {eventId}）";
            EmptyPreferencesText.Visibility = Visibility.Visible;
        }
        finally
        {
            PreferencesProgress.IsActive = false;
            ReviewFilter.IsEnabled = true;
            PreferenceSort.IsEnabled = true;
            _loadingPreferences = false;
            TryStartAutomaticPreferenceRefresh();
        }
    }

    private void UpdatePreferenceListState()
    {
        DisplayedPreferenceCountText.Text = $"{Preferences.Count} / {_filteredPreferenceTotal}";
        bool hasFilter = !string.IsNullOrWhiteSpace(PreferenceSearchBox.Text)
            || !string.Equals(SelectedTag(ReviewFilter, "unreviewed"), "all", StringComparison.Ordinal);
        EmptyPreferencesText.Text = hasFilter ? "没有匹配的偏好" : "还没有学习到偏好";
        EmptyPreferencesText.Visibility = Preferences.Count == 0
            ? Visibility.Visible
            : Visibility.Collapsed;
    }

    private static string SelectedTag(ComboBox comboBox, string fallback) =>
        (comboBox.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? fallback;

    private void PreferencesList_Loaded(object sender, RoutedEventArgs e)
    {
        if (_preferencesScrollViewer is not null)
        {
            return;
        }
        _preferencesScrollViewer = FindDescendant<ScrollViewer>(PreferencesList);
        if (_preferencesScrollViewer is not null)
        {
            _preferencesScrollViewer.ViewChanged += PreferencesScrollViewer_ViewChanged;
        }
    }

    private async void PreferencesScrollViewer_ViewChanged(
        object? sender,
        ScrollViewerViewChangedEventArgs e)
    {
        if (_preferencesScrollViewer is not null
            && _preferencesScrollViewer.ScrollableHeight > 0
            && _preferencesScrollViewer.VerticalOffset >= _preferencesScrollViewer.ScrollableHeight - 24)
        {
            await LoadNextPreferencePageAsync();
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

    private void SynchronizePreferences(IReadOnlyList<LearnedPreferenceState> target)
    {
        HashSet<int> targetIds = target.Select(preference => preference.Id).ToHashSet();
        for (int index = Preferences.Count - 1; index >= 0; index--)
        {
            if (!targetIds.Contains(Preferences[index].Id))
            {
                Preferences.RemoveAt(index);
            }
        }

        for (int targetIndex = 0; targetIndex < target.Count; targetIndex++)
        {
            LearnedPreferenceState targetPreference = target[targetIndex];
            int currentIndex = -1;
            for (int index = targetIndex; index < Preferences.Count; index++)
            {
                if (Preferences[index].Id == targetPreference.Id)
                {
                    currentIndex = index;
                    break;
                }
            }
            if (currentIndex < 0)
            {
                Preferences.Insert(targetIndex, targetPreference);
                continue;
            }
            if (currentIndex != targetIndex)
            {
                Preferences.Move(currentIndex, targetIndex);
            }
            if (!PreferenceEquals(Preferences[targetIndex], targetPreference))
            {
                Preferences[targetIndex] = targetPreference;
            }
        }
    }

    private static bool PreferenceEquals(
        LearnedPreferenceState left,
        LearnedPreferenceState right) =>
        left.Id == right.Id
        && left.Kind == right.Kind
        && left.PreferredValue == right.PreferredValue
        && left.AvoidValues.SequenceEqual(right.AvoidValues)
        && left.Keywords.SequenceEqual(right.Keywords)
        && left.Status == right.Status
        && left.UserReviewed == right.UserReviewed
        && left.EvidenceCount == right.EvidenceCount
        && left.CreatedAt == right.CreatedAt
        && left.UpdatedAt == right.UpdatedAt
        && left.LastMatchedAt == right.LastMatchedAt
        && left.MatchCount == right.MatchCount;

    private static string FormatPhase(string phase) => phase switch
    {
        "starting" => "正在启动",
        "disabled" => "已关闭",
        "checking" => "检查修正",
        "processing" => "正在学习",
        "waiting_for_provider" => "等待模型",
        "error_waiting_retry" => "等待重试",
        "idle" => "空闲",
        _ => phase,
    };

}
