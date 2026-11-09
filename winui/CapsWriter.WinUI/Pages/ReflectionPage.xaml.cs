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
    private const int RulePageSize = 20;
    private readonly PythonServiceClient _client;
    private readonly DispatcherQueueTimer _ruleSearchTimer;
    private IReadOnlyList<LearnedRuleState> _allRules = [];
    private ScrollViewer? _rulesScrollViewer;
    private int _filteredRuleTotal;
    private bool _ruleControlsReady;
    private bool _subscribed;
    private bool _loadingRules;
    private bool _mutatingRules;
    private bool _startingLearning;
    private bool _discardingCorrections;
    private bool _pageLoaded;
    private double _lastAppliedReflectionCompletion = double.MinValue;
    private double? _pendingReflectionCompletion;
    private Task? _automaticRuleRefreshTask;
    private bool _showingRuleConflicts;
    private readonly HashSet<int> _deferredRuleConflicts = [];

    public ObservableCollection<LearnedRuleState> Rules { get; } = [];

    public ReflectionPage()
    {
        InitializeComponent();
        RulesList.ItemsSource = Rules;
        _client = ((App)Application.Current).ServiceClient;
        _ruleSearchTimer = DispatcherQueue.CreateTimer();
        _ruleSearchTimer.Interval = TimeSpan.FromMilliseconds(300);
        _ruleSearchTimer.IsRepeating = false;
        _ruleSearchTimer.Tick += RuleSearchTimer_Tick;
        ReviewFilter.SelectedIndex = 0;
        RuleSort.SelectedIndex = 0;
        _ruleControlsReady = true;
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
        if (await LoadRulesAsync())
        {
            AcknowledgeReflectionCompletion(reflectionCompletion);
        }
        await ShowPendingRuleConflictsAsync();
        TryStartAutomaticRuleRefresh();
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e)
    {
        _pageLoaded = false;
        _deferredRuleConflicts.Clear();
        _pendingReflectionCompletion = null;
        _ruleSearchTimer.Stop();
        if (!_subscribed)
        {
            return;
        }
        _client.SnapshotReceived -= Client_SnapshotReceived;
        _subscribed = false;
        if (_rulesScrollViewer is not null)
        {
            _rulesScrollViewer.ViewChanged -= RulesScrollViewer_ViewChanged;
            _rulesScrollViewer = null;
        }
    }

    private void Client_SnapshotReceived(object? sender, ServiceSnapshot snapshot) =>
        DispatcherQueue.TryEnqueue(() =>
        {
            Apply(snapshot.Reflection);
            QueueAutomaticRuleRefresh(snapshot.Reflection);
        });

    private void Apply(ReflectionState state)
    {
        string phase = state.Enabled ? FormatPhase(state.Phase) : "已关闭";
        PhaseText.Text = state.Enabled
            && string.Equals(state.Phase, "processing", StringComparison.Ordinal)
                ? $"{phase}（{state.ActiveEventCount} 个）"
                : phase;
        PendingText.Text = (state.Storage?.Corrections.Pending ?? 0).ToString();
        RuleText.Text = (state.Storage?.Rules.Values.Sum() ?? 0).ToString();
        UpdateStartLearningButtonState(state);
    }

    private void QueueAutomaticRuleRefresh(ReflectionState state)
    {
        if (SuccessfulReflectionCompletion(state) is not double completion
            || completion <= _lastAppliedReflectionCompletion)
        {
            return;
        }
        _pendingReflectionCompletion = Math.Max(
            _pendingReflectionCompletion ?? double.MinValue,
            completion);
        TryStartAutomaticRuleRefresh();
    }

    private void TryStartAutomaticRuleRefresh()
    {
        if (!_pageLoaded
            || _loadingRules
            || _mutatingRules
            || _pendingReflectionCompletion is null
            || _pendingReflectionCompletion <= _lastAppliedReflectionCompletion
            || _automaticRuleRefreshTask is { IsCompleted: false })
        {
            return;
        }
        _automaticRuleRefreshTask = RefreshRulesAfterReflectionAsync();
    }

    private async Task RefreshRulesAfterReflectionAsync()
    {
        bool restartIfPending = true;
        try
        {
            while (_pageLoaded
                && !_mutatingRules
                && _pendingReflectionCompletion is double completion)
            {
                _pendingReflectionCompletion = null;
                if (completion <= _lastAppliedReflectionCompletion)
                {
                    continue;
                }
                int requestedCount = LearnedRuleRefreshPolicy.GetRequestCount(
                    _allRules.Count,
                    RulePageSize);
                bool refreshed = await LoadRulesAsync(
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
                await ShowPendingRuleConflictsAsync();
            }
        }
        finally
        {
            _automaticRuleRefreshTask = null;
            if (restartIfPending)
            {
                TryStartAutomaticRuleRefresh();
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
        LearnedRuleRefreshPolicy.CanChangeRules(state.LastOutcome)
        && state.LastCompletedAt is double completion
            ? completion
            : null;

    private async void ReloadRules_Click(object sender, RoutedEventArgs e) =>
        await RefreshRulesAndConflictsAsync();

    private async Task RefreshRulesAndConflictsAsync()
    {
        await LoadRulesAsync();
        await ShowPendingRuleConflictsAsync();
    }

    private async Task ShowPendingRuleConflictsAsync(int? preferredRuleId = null)
    {
        if (!_pageLoaded || _showingRuleConflicts || _mutatingRules)
        {
            return;
        }
        _showingRuleConflicts = true;
        try
        {
            while (_pageLoaded)
            {
                RuleConflictResult result = await _client.GetRuleConflictsAsync();
                RuleConflictState? conflict = result.Items.FirstOrDefault(
                    item => item.NewRule.Id == preferredRuleId)
                    ?? result.Items.FirstOrDefault(
                        item => !_deferredRuleConflicts.Contains(item.NewRule.Id));
                preferredRuleId = null;
                if (conflict is null)
                {
                    break;
                }
                Grid comparison = new() { ColumnSpacing = 12, MinWidth = 440 };
                comparison.ColumnDefinitions.Add(new ColumnDefinition());
                comparison.ColumnDefinitions.Add(new ColumnDefinition());
                StackPanel oldPanel = new() { Spacing = 12 };
                oldPanel.Children.Add(new TextBlock { Text = "当前规则", FontSize = 16 });
                List<Func<LearnedRuleState>> readOldRules = [];
                foreach (LearnedRuleState oldRule in conflict.OldRules)
                {
                    (StackPanel editor, Func<LearnedRuleState> read) = ConflictEditor(oldRule);
                    oldPanel.Children.Add(editor);
                    readOldRules.Add(read);
                }
                Grid.SetColumn(oldPanel, 0);
                comparison.Children.Add(oldPanel);
                StackPanel newPanel = new() { Spacing = 12 };
                newPanel.Children.Add(new TextBlock { Text = "新规则", FontSize = 16 });
                (StackPanel newEditor, Func<LearnedRuleState> readNewRule) =
                    ConflictEditor(conflict.NewRule);
                newPanel.Children.Add(newEditor);
                Grid.SetColumn(newPanel, 1);
                comparison.Children.Add(newPanel);
                Button saveEditsButton = new() { Content = "保存编辑" };
                TextBlock editError = new()
                {
                    TextWrapping = TextWrapping.Wrap,
                    Visibility = Visibility.Collapsed,
                };
                StackPanel content = new() { Spacing = 12, MaxWidth = 620 };
                content.Children.Add(new InfoBar
                {
                    IsOpen = true,
                    IsClosable = false,
                    Severity = InfoBarSeverity.Informational,
                    Title = "冲突原因",
                    Content = new TextBlock
                    {
                        Text = string.Join(Environment.NewLine, conflict.Reasons)
                            + Environment.NewLine
                            + "同一内容不能同时作为首选和避免内容；检索触发词不参与冲突判定。",
                        TextWrapping = TextWrapping.Wrap,
                        IsTextSelectionEnabled = true,
                    },
                });
                content.Children.Add(comparison);
                content.Children.Add(saveEditsButton);
                content.Children.Add(editError);
                ContentDialog dialog = new()
                {
                    XamlRoot = XamlRoot,
                    Title = "规则冲突",
                    Content = new ScrollViewer { Content = content, MaxHeight = 560 },
                    PrimaryButtonText = "使用新规则",
                    SecondaryButtonText = "保留旧规则",
                    CloseButtonText = "稍后",
                    DefaultButton = ContentDialogButton.Close,
                };
                bool savedEdits = false;
                saveEditsButton.Click += async (_, _) =>
                {
                    saveEditsButton.IsEnabled = false;
                    editError.Visibility = Visibility.Collapsed;
                    try
                    {
                        await _client.SaveRuleConflictEditsAsync(
                            conflict.NewRule.Id,
                            readNewRule(),
                            readOldRules.Select(read => read()).ToList());
                        savedEdits = true;
                        dialog.Hide();
                    }
                    catch (Exception exception)
                    {
                        _client.ReportLocalException(
                            "personalization.rule_conflict_edit_failed", "保存冲突规则失败", exception);
                        editError.Text = exception.Message;
                        editError.Visibility = Visibility.Visible;
                        saveEditsButton.IsEnabled = true;
                    }
                };
                ContentDialogResult choice = await dialog.ShowAsync();
                if (!_pageLoaded)
                {
                    break;
                }
                if (savedEdits)
                {
                    await LoadRulesAsync(Math.Max(RulePageSize, _allRules.Count));
                    continue;
                }
                if (choice == ContentDialogResult.None)
                {
                    _deferredRuleConflicts.Add(conflict.NewRule.Id);
                    continue;
                }
                string action = choice == ContentDialogResult.Primary
                    ? "use_new" : "keep_old";
                await _client.ResolveRuleConflictAsync(conflict.NewRule.Id, action);
                await LoadRulesAsync(Math.Max(RulePageSize, _allRules.Count));
            }
        }
        catch (Exception exception)
        {
            _client.ReportLocalException(
                "personalization.rule_conflict_failed", "处理规则冲突失败", exception);
        }
        finally
        {
            _showingRuleConflicts = false;
        }
    }

    private static (StackPanel Editor, Func<LearnedRuleState> Read) ConflictEditor(
        LearnedRuleState rule)
    {
        TextBox preferred = new()
        {
            Header = "首选内容",
            Text = rule.PreferredValue,
            MaxLength = 200,
        };
        TextBox avoid = new()
        {
            Header = "避免内容（每行一项）",
            AcceptsReturn = true,
            TextWrapping = TextWrapping.Wrap,
            MinHeight = 72,
        };
        avoid.Text = string.Join(Environment.NewLine, rule.AvoidValues);
        TextBox keywords = new()
        {
            Header = "检索触发词（每行一项）",
            AcceptsReturn = true,
            TextWrapping = TextWrapping.Wrap,
            MinHeight = 72,
        };
        keywords.Text = string.Join(Environment.NewLine, rule.Keywords);
        StackPanel editor = new() { Spacing = 8 };
        editor.Children.Add(preferred);
        editor.Children.Add(avoid);
        editor.Children.Add(keywords);
        LearnedRuleState Read() => new()
        {
            Id = rule.Id,
            UpdatedAt = rule.UpdatedAt,
            PreferredValue = preferred.Text.Trim(),
            AvoidValues = ParseLines(avoid.Text),
            Keywords = ParseLines(keywords.Text),
        };
        return (editor, Read);
    }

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
        DiscardCorrectionsButton.IsEnabled = !_discardingCorrections
            && (state?.Storage?.Corrections.Pending ?? 0) > 0;
        StartLearningButton.IsEnabled = !_startingLearning
            && !_discardingCorrections
            && state?.Enabled is true
            && !string.Equals(state.Phase, "processing", StringComparison.Ordinal);
    }

    private async void DiscardCorrections_Click(object sender, RoutedEventArgs e)
    {
        if (_discardingCorrections)
        {
            return;
        }
        _discardingCorrections = true;
        UpdateStartLearningButtonState(_client.LastSnapshot?.Reflection);
        try
        {
            await _client.DiscardPendingCorrectionsAsync();
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "personalization.discard_corrections_failed", "忽略待处理修正失败", exception);
            ContentDialog error = new()
            {
                XamlRoot = XamlRoot,
                Title = "忽略待处理修正失败",
                Content = $"操作失败（事件 {eventId}）",
                CloseButtonText = "关闭",
            };
            await error.ShowAsync();
        }
        finally
        {
            _discardingCorrections = false;
            UpdateStartLearningButtonState(_client.LastSnapshot?.Reflection);
        }
    }

    private async void ClearPersonalization_Click(object sender, RoutedEventArgs e)
    {
        if (_mutatingRules)
        {
            return;
        }
        ContentDialog confirmation = new()
        {
            XamlRoot = XamlRoot,
            Title = "清空全部学习数据？",
            Content = "这会删除修正队列、已学习规则和反思运行记录；最近上屏内容、每日统计和任务约束不会受影响",
            PrimaryButtonText = "清空",
            CloseButtonText = "取消",
            DefaultButton = ContentDialogButton.Close,
        };
        if (await confirmation.ShowAsync() != ContentDialogResult.Primary)
        {
            return;
        }
        await RunRuleMutationAsync(
            () => _client.ClearPersonalizationAsync(),
            "清空学习数据失败");
    }

    private async void DeleteRule_Click(object sender, RoutedEventArgs e)
    {
        LearnedRuleState? rule = FindRule(sender);
        if (rule is null || _mutatingRules)
        {
            return;
        }
        await RunRuleMutationAsync(
            () => _client.DeleteLearnedRuleAsync(rule.Id),
            "删除规则失败");
    }

    private async void ToggleReview_Click(object sender, RoutedEventArgs e)
    {
        LearnedRuleState? rule = FindRule(sender);
        if (rule is null || _mutatingRules)
        {
            return;
        }
        await RunRuleMutationAsync(
            () => _client.SetLearnedRuleReviewedAsync(rule.Id, !rule.UserReviewed),
            "更新审核状态失败");
    }

    private async void ToggleRuleEnabled_Click(object sender, RoutedEventArgs e)
    {
        LearnedRuleState? rule = FindRule(sender);
        if (rule is null || _mutatingRules)
        {
            return;
        }
        if (rule.Status == "pending_conflict")
        {
            _deferredRuleConflicts.Remove(rule.Id);
            await ShowPendingRuleConflictsAsync(rule.Id);
            return;
        }
        bool enable = rule.Status != "active";
        if (enable)
        {
            _deferredRuleConflicts.Remove(rule.Id);
        }
        await RunRuleMutationAsync(
            () => _client.SetLearnedRuleEnabledAsync(rule.Id, enable),
            enable ? "启用规则失败" : "停用规则失败",
            enable ? rule.Id : null);
    }

    private async void AddRule_Click(object sender, RoutedEventArgs e)
    {
        if (_mutatingRules)
        {
            return;
        }
        LearnedRuleState? created = await ShowRuleEditorAsync(
            new LearnedRuleState
            {
                Status = "active",
            },
            "手动添加规则");
        if (created is null)
        {
            return;
        }
        await RunRuleMutationAsync(
            () => _client.CreateLearnedRuleAsync(created),
            "添加规则失败");
    }

    private async void EditRule_Click(object sender, RoutedEventArgs e)
    {
        LearnedRuleState? rule = FindRule(sender);
        if (rule is null || _mutatingRules)
        {
            return;
        }
        LearnedRuleState? updated = await ShowRuleEditorAsync(
            rule,
            "编辑学习规则");
        if (updated is null)
        {
            return;
        }
        updated.Id = rule.Id;
        await RunRuleMutationAsync(
            () => _client.UpdateLearnedRuleAsync(updated),
            "保存规则失败");
    }

    private async Task<LearnedRuleState?> ShowRuleEditorAsync(
        LearnedRuleState rule,
        string title)
    {
        TextBox preferredValueBox = new()
        {
            Header = "首选内容",
            Text = rule.PreferredValue,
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
        avoidValuesBox.Text = string.Join(Environment.NewLine, rule.AvoidValues);
        TextBox keywordsBox = new()
        {
            Header = "检索触发词（每行一项）",
            AcceptsReturn = true,
            TextWrapping = TextWrapping.Wrap,
            MinHeight = 72,
        };
        keywordsBox.Text = string.Join(Environment.NewLine, rule.Keywords);
        StackPanel editor = new() { Spacing = 10, MinWidth = 440 };
        editor.Children.Add(preferredValueBox);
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

        return new LearnedRuleState
        {
            PreferredValue = preferredValueBox.Text.Trim(),
            AvoidValues = ParseLines(avoidValuesBox.Text),
            Keywords = ParseLines(keywordsBox.Text),
            Status = rule.Status,
        };
    }

    private async Task RunRuleMutationAsync(
        Func<Task<System.Text.Json.JsonElement>> operation,
        string errorTitle,
        int? preferredConflictId = null)
    {
        _mutatingRules = true;
        RulesProgress.IsActive = true;
        try
        {
            await operation();
            await LoadRulesAsync(Math.Max(RulePageSize, _allRules.Count));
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
            RulesProgress.IsActive = false;
            _mutatingRules = false;
            TryStartAutomaticRuleRefresh();
            await ShowPendingRuleConflictsAsync(preferredConflictId);
        }
    }

    private LearnedRuleState? FindRule(object sender)
    {
        if (sender is not Button button || button.Tag is null)
        {
            return null;
        }
        if (!int.TryParse(button.Tag.ToString(), out int id))
        {
            return null;
        }
        return _allRules.FirstOrDefault(rule => rule.Id == id);
    }

    private static List<string> ParseLines(string text) =>
        text.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries)
            .Select(value => value.Trim())
            .Where(value => value.Length > 0)
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .ToList();

    private async Task<bool> LoadRulesAsync(
        int requestedCount = RulePageSize,
        bool showProgress = true,
        bool preserveExistingOnFailure = false,
        bool preserveLoadedPrefix = false)
    {
        if (_loadingRules)
        {
            return false;
        }
        _loadingRules = true;
        if (showProgress)
        {
            RulesProgress.IsActive = true;
        }
        ReviewFilter.IsEnabled = false;
        RuleSort.IsEnabled = false;
        if (!preserveExistingOnFailure)
        {
            EmptyRulesText.Visibility = Visibility.Collapsed;
        }
        try
        {
            string review = SelectedTag(ReviewFilter, "unreviewed");
            string sort = SelectedTag(RuleSort, "updated_desc");
            LearnedRulesResult result = await _client.GetLearnedRulesAsync(
                Math.Clamp(requestedCount, RulePageSize, 500),
                0,
                "all",
                review,
                sort,
                RuleSearchBox.Text.Trim());
            if (!showProgress && !_pageLoaded)
            {
                return false;
            }
            if (preserveLoadedPrefix)
            {
                int retainedCount = LearnedRuleRefreshPolicy.GetRetainedPrefixCount(
                    _allRules.Select(rule => rule.Id).ToList(),
                    result.Items.Select(rule => rule.Id).ToList(),
                    _allRules.Count);
                _allRules = result.Items.Take(retainedCount).ToList();
            }
            else
            {
                _allRules = result.Items;
            }
            _filteredRuleTotal = result.FilteredTotal;
            SynchronizeRules(_allRules);
            UpdateRuleListState();
            RuleText.Text = result.Total.ToString();
            return true;
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                preserveExistingOnFailure
                    ? "personalization.rules_refresh_failed"
                    : "personalization.rules_read_failed",
                "读取规则失败",
                exception,
                level: preserveExistingOnFailure ? "WARNING" : "ERROR");
            if (preserveExistingOnFailure)
            {
                return false;
            }
            _allRules = [];
            _filteredRuleTotal = 0;
            Rules.Clear();
            DisplayedRuleCountText.Text = string.Empty;
            EmptyRulesText.Text = $"读取规则失败（事件 {eventId}）";
            EmptyRulesText.Visibility = Visibility.Visible;
            return false;
        }
        finally
        {
            if (showProgress)
            {
                RulesProgress.IsActive = false;
            }
            ReviewFilter.IsEnabled = true;
            RuleSort.IsEnabled = true;
            _loadingRules = false;
            TryStartAutomaticRuleRefresh();
        }
    }

    private async void ReviewFilter_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_ruleControlsReady)
        {
            await LoadRulesAsync();
        }
    }

    private async void RuleSort_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_ruleControlsReady)
        {
            await LoadRulesAsync();
        }
    }

    private void OpenRuleSearch_Click(object sender, RoutedEventArgs e)
    {
        OpenRuleSearchButton.Visibility = Visibility.Collapsed;
        ReviewFilter.Visibility = Visibility.Collapsed;
        RuleSort.Visibility = Visibility.Collapsed;
        RuleSearchPanel.Visibility = Visibility.Visible;
        RuleSearchBox.Focus(FocusState.Programmatic);
    }

    private async void CloseRuleSearch_Click(object sender, RoutedEventArgs e)
    {
        _ruleSearchTimer.Stop();
        bool hadQuery = !string.IsNullOrWhiteSpace(RuleSearchBox.Text);
        RuleSearchBox.Text = string.Empty;
        RuleSearchPanel.Visibility = Visibility.Collapsed;
        OpenRuleSearchButton.Visibility = Visibility.Visible;
        ReviewFilter.Visibility = Visibility.Visible;
        RuleSort.Visibility = Visibility.Visible;
        if (hadQuery)
        {
            if (_loadingRules)
            {
                _ruleSearchTimer.Start();
            }
            else
            {
                await LoadRulesAsync();
            }
        }
    }

    private void RuleSearchBox_TextChanged(
        AutoSuggestBox sender,
        AutoSuggestBoxTextChangedEventArgs args)
    {
        if (!_ruleControlsReady
            || args.Reason is not AutoSuggestionBoxTextChangeReason.UserInput)
        {
            return;
        }
        _ruleSearchTimer.Stop();
        _ruleSearchTimer.Start();
    }

    private async void RuleSearchTimer_Tick(DispatcherQueueTimer sender, object args)
    {
        sender.Stop();
        if (_loadingRules)
        {
            sender.Start();
            return;
        }
        await LoadRulesAsync();
    }

    private async Task LoadNextRulePageAsync()
    {
        if (_loadingRules || _allRules.Count >= _filteredRuleTotal)
        {
            return;
        }
        _loadingRules = true;
        RulesProgress.IsActive = true;
        ReviewFilter.IsEnabled = false;
        RuleSort.IsEnabled = false;
        try
        {
            LearnedRulesResult result = await _client.GetLearnedRulesAsync(
                RulePageSize,
                _allRules.Count,
                "all",
                SelectedTag(ReviewFilter, "unreviewed"),
                SelectedTag(RuleSort, "updated_desc"),
                RuleSearchBox.Text.Trim());
            _allRules = _allRules
                .Concat(result.Items)
                .DistinctBy(rule => rule.Id)
                .ToList();
            _filteredRuleTotal = result.FilteredTotal;
            SynchronizeRules(_allRules);
            UpdateRuleListState();
            RuleText.Text = result.Total.ToString();
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "personalization.rules_page_failed",
                "继续读取规则失败",
                exception);
            EmptyRulesText.Text = $"继续读取规则失败（事件 {eventId}）";
            EmptyRulesText.Visibility = Visibility.Visible;
        }
        finally
        {
            RulesProgress.IsActive = false;
            ReviewFilter.IsEnabled = true;
            RuleSort.IsEnabled = true;
            _loadingRules = false;
            TryStartAutomaticRuleRefresh();
        }
    }

    private void UpdateRuleListState()
    {
        DisplayedRuleCountText.Text = $"{Rules.Count} / {_filteredRuleTotal}";
        bool hasFilter = !string.IsNullOrWhiteSpace(RuleSearchBox.Text)
            || !string.Equals(SelectedTag(ReviewFilter, "unreviewed"), "all", StringComparison.Ordinal);
        EmptyRulesText.Text = hasFilter ? "没有匹配的规则" : "还没有学习到规则";
        EmptyRulesText.Visibility = Rules.Count == 0
            ? Visibility.Visible
            : Visibility.Collapsed;
    }

    private static string SelectedTag(ComboBox comboBox, string fallback) =>
        (comboBox.SelectedItem as ComboBoxItem)?.Tag?.ToString() ?? fallback;

    private void RulesList_Loaded(object sender, RoutedEventArgs e)
    {
        if (_rulesScrollViewer is not null)
        {
            return;
        }
        _rulesScrollViewer = FindDescendant<ScrollViewer>(RulesList);
        if (_rulesScrollViewer is not null)
        {
            _rulesScrollViewer.ViewChanged += RulesScrollViewer_ViewChanged;
        }
    }

    private async void RulesScrollViewer_ViewChanged(
        object? sender,
        ScrollViewerViewChangedEventArgs e)
    {
        if (_rulesScrollViewer is not null
            && _rulesScrollViewer.ScrollableHeight > 0
            && _rulesScrollViewer.VerticalOffset >= _rulesScrollViewer.ScrollableHeight - 24)
        {
            await LoadNextRulePageAsync();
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

    private void SynchronizeRules(IReadOnlyList<LearnedRuleState> target)
    {
        HashSet<int> targetIds = target.Select(rule => rule.Id).ToHashSet();
        for (int index = Rules.Count - 1; index >= 0; index--)
        {
            if (!targetIds.Contains(Rules[index].Id))
            {
                Rules.RemoveAt(index);
            }
        }

        for (int targetIndex = 0; targetIndex < target.Count; targetIndex++)
        {
            LearnedRuleState targetRule = target[targetIndex];
            int currentIndex = -1;
            for (int index = targetIndex; index < Rules.Count; index++)
            {
                if (Rules[index].Id == targetRule.Id)
                {
                    currentIndex = index;
                    break;
                }
            }
            if (currentIndex < 0)
            {
                Rules.Insert(targetIndex, targetRule);
                continue;
            }
            if (currentIndex != targetIndex)
            {
                Rules.Move(currentIndex, targetIndex);
            }
            if (!RuleEquals(Rules[targetIndex], targetRule))
            {
                Rules[targetIndex] = targetRule;
            }
        }
    }

    private static bool RuleEquals(
        LearnedRuleState left,
        LearnedRuleState right) =>
        left.Id == right.Id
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
