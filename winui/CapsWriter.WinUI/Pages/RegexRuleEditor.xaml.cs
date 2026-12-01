using System.Collections.ObjectModel;
using System.ComponentModel;
using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Automation;
using Microsoft.UI.Xaml.Automation.Peers;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Data;
using Microsoft.UI.Xaml.Media;

namespace CapsWriter_WinUI.Pages;

public sealed partial class RegexRuleEditor : UserControl
{
    private const double CompactWidth = 480;
    private readonly PythonServiceClient _client;
    private readonly DispatcherQueueTimer _saveTimer;
    private IReadOnlyList<RegexReplacementRule> _savedRules = [];
    private long _editVersion;
    private bool _loaded;
    private bool _saving;
    private bool _editing;
    private bool _conflicted;
    private bool _reloading;
    private string? _saveMessage;
    private TextBlock? _dialogStatus;
    private InfoBar? _dialogError;

    private ObservableCollection<RegexRuleRow> Rows { get; } = [];
    private bool IsDirty => !Rows.Select(row => row.Rule).SequenceEqual(_savedRules);
    private string Stage => (string)Tag;

    public RegexRuleEditor()
    {
        InitializeComponent();
        _client = ((App)Application.Current).ServiceClient;
        _saveTimer = DispatcherQueue.CreateTimer();
        _saveTimer.Interval = TimeSpan.FromMilliseconds(350);
        _saveTimer.IsRepeating = false;
        _saveTimer.Tick += async (_, _) => await SaveAsync();
        RulesList.ItemsSource = Rows;
    }

    internal void LoadRules(IReadOnlyList<RegexReplacementRule> rules)
    {
        _saveTimer.Stop();
        foreach (RegexRuleRow row in Rows)
        {
            row.RuleChanged -= Row_RuleChanged;
        }
        Rows.Clear();
        _savedRules = rules;
        foreach (RegexReplacementRule rule in rules)
        {
            AddRow(rule);
        }
        IsEnabled = true;
        _loaded = true;
        _conflicted = false;
        _saveMessage = null;
        SaveError.IsOpen = false;
        UpdatePositions();
        UpdateState();
    }

    internal IReadOnlyList<RegexReplacementRule>? CaptureCleanBaseline() =>
        _loaded && !_editing && !_saving && !_reloading && !IsDirty ? _savedRules : null;

    internal void ApplyFileRules(
        IReadOnlyList<RegexReplacementRule> rules,
        IReadOnlyList<RegexReplacementRule>? requestedBaseline)
    {
        if (requestedBaseline is not null && ReferenceEquals(requestedBaseline, CaptureCleanBaseline())
            && !rules.SequenceEqual(requestedBaseline))
        {
            LoadRules(rules);
        }
    }

    private void EditorGrid_SizeChanged(object sender, SizeChangedEventArgs e) => UpdateListPresentation();

    private void UpdateListPresentation()
    {
        EmptyState.Visibility = Rows.Count == 0 ? Visibility.Visible : Visibility.Collapsed;
        ColumnHeader.Visibility = Rows.Count > 0 && ActualWidth >= CompactWidth + 2
            ? Visibility.Visible
            : Visibility.Collapsed;
    }

    private void RuleGrid_SizeChanged(object sender, SizeChangedEventArgs e)
    {
        Grid grid = (Grid)sender;
        bool compact = e.NewSize.Width < CompactWidth;
        var pattern = (TextBlock)grid.FindName("PatternText");
        var replacement = (Grid)grid.FindName("ReplacementCell");
        var arrow = (TextBlock)grid.FindName("ReplacementArrow");
        Grid.SetColumnSpan(pattern, compact ? 2 : 1);
        Grid.SetColumn(replacement, compact ? 1 : 2);
        Grid.SetColumnSpan(replacement, compact ? 2 : 1);
        Grid.SetRow(replacement, compact ? 1 : 0);
        arrow.Visibility = compact ? Visibility.Visible : Visibility.Collapsed;
        replacement.ColumnSpacing = compact ? 6 : 0;
    }

    private RegexRuleRow AddRow(RegexReplacementRule rule)
    {
        RegexRuleRow row = new(rule);
        row.RuleChanged += Row_RuleChanged;
        Rows.Add(row);
        return row;
    }

    private async void Add_Click(object sender, RoutedEventArgs e) => await EditRuleAsync(null);

    private async void RulesList_ItemClick(object sender, ItemClickEventArgs e) =>
        await EditRuleAsync((RegexRuleRow)e.ClickedItem);

    private void RulesList_ContainerContentChanging(ListViewBase sender, ContainerContentChangingEventArgs e)
    {
        if (e.InRecycleQueue)
        {
            e.ItemContainer.ClearValue(AutomationProperties.NameProperty);
        }
        else if (e.Phase == 0)
        {
            e.ItemContainer.SetBinding(AutomationProperties.NameProperty, new Binding
            {
                Source = e.Item,
                Path = new PropertyPath(nameof(RegexRuleRow.AccessibleName)),
            });
        }
    }

    private void RowMenu_Click(object sender, RoutedEventArgs e)
    {
        Button button = (Button)sender;
        RegexRuleRow row = (RegexRuleRow)button.DataContext;
        int index = Rows.IndexOf(row);
        MenuFlyout menu = new();
        MenuFlyoutItem edit = new() { Text = "编辑" };
        MenuFlyoutItem up = new() { Text = "上移", IsEnabled = index > 0 };
        MenuFlyoutItem down = new() { Text = "下移", IsEnabled = index < Rows.Count - 1 };
        MenuFlyoutItem remove = new() { Text = "删除" };
        edit.Click += async (_, _) => await EditRuleAsync(row);
        up.Click += (_, _) => MoveRow(row, -1);
        down.Click += (_, _) => MoveRow(row, 1);
        remove.Click += (_, _) => RemoveRow(row);
        menu.Items.Add(edit);
        menu.Items.Add(new MenuFlyoutSeparator());
        menu.Items.Add(up);
        menu.Items.Add(down);
        menu.Items.Add(new MenuFlyoutSeparator());
        menu.Items.Add(remove);
        menu.ShowAt(button);
    }

    private async Task EditRuleAsync(RegexRuleRow? row)
    {
        if (_editing || _reloading || (row is not null && !Rows.Contains(row)))
        {
            return;
        }

        _editing = true;
        try
        {
            RegexReplacementRule original = row?.Rule ?? new(string.Empty, string.Empty, true, true);
            TextBox pattern = CreateInput("正则表达式", original.Pattern);
            TextBox replacement = CreateInput("替换为", original.Replacement);
            string displayedPattern = pattern.Text;
            string displayedReplacement = replacement.Text;
            CheckBox ignoreCase = new() { Content = "忽略大小写", IsChecked = original.IgnoreCase };
            _dialogStatus = new TextBlock { Visibility = Visibility.Collapsed };
            AutomationProperties.SetLiveSetting(_dialogStatus, AutomationLiveSetting.Polite);
            _dialogError = new InfoBar { Severity = InfoBarSeverity.Error, IsClosable = false };
            StackPanel fields = new() { Spacing = 12 };
            fields.Children.Add(pattern);
            fields.Children.Add(replacement);
            fields.Children.Add(ignoreCase);
            fields.Children.Add(_dialogStatus);
            fields.Children.Add(_dialogError);
            ContentDialog dialog = new()
            {
                XamlRoot = XamlRoot,
                Title = row is null ? "添加规则" : $"编辑第 {row.Position} 条规则",
                Content = new ScrollViewer { Content = fields },
                CloseButtonText = "关闭",
            };

            void UpdateRule()
            {
                var updated = (row?.Rule ?? original) with
                {
                    Pattern = ReadInput(pattern, displayedPattern, original.Pattern),
                    Replacement = ReadInput(replacement, displayedReplacement, original.Replacement),
                    IgnoreCase = ignoreCase.IsChecked == true,
                };
                if (row is not null)
                {
                    row.SetRule(updated);
                }
                else if (updated.Pattern.Length > 0)
                {
                    row = AddRow(updated);
                    UpdatePositions();
                    QueueSave();
                }
            }

            pattern.TextChanged += (_, _) => UpdateRule();
            replacement.TextChanged += (_, _) => UpdateRule();
            ignoreCase.Checked += (_, _) => UpdateRule();
            ignoreCase.Unchecked += (_, _) => UpdateRule();
            dialog.Opened += (_, _) => pattern.Focus(FocusState.Programmatic);
            UpdateState();
            await dialog.ShowAsync();
            UpdateRule();
            if (row is not null)
            {
                FocusRow(row);
            }
        }
        finally
        {
            _editing = false;
            _dialogStatus = null;
            _dialogError = null;
        }
        if (_saveTimer.IsRunning)
        {
            _saveTimer.Stop();
            await SaveAsync();
        }
    }

    private static TextBox CreateInput(string header, string text) => new()
    {
        Header = header,
        Text = text,
        AcceptsReturn = true,
        TextWrapping = TextWrapping.Wrap,
        IsSpellCheckEnabled = false,
        IsTextPredictionEnabled = false,
        MinHeight = 68,
        MaxHeight = 148,
        FontFamily = new FontFamily("Consolas"),
    };

    private static string ReadInput(TextBox input, string displayed, string original) =>
        // Keep the original line endings when WinUI normalized only the display.
        input.Text == displayed ? original : input.Text.Replace("\r\n", "\n").Replace('\r', '\n');

    private void MoveRow(RegexRuleRow row, int offset)
    {
        int index = Rows.IndexOf(row);
        int destination = index + offset;
        if (_reloading || index < 0 || destination < 0 || destination >= Rows.Count)
        {
            return;
        }

        Rows.Move(index, destination);
        UpdatePositions();
        QueueSave();
        FocusRow(row);
    }

    private void RemoveRow(RegexRuleRow row)
    {
        int index = Rows.IndexOf(row);
        if (_reloading || index < 0)
        {
            return;
        }

        row.RuleChanged -= Row_RuleChanged;
        Rows.RemoveAt(index);
        UpdatePositions();
        QueueSave();
        if (Rows.Count == 0)
        {
            DispatcherQueue.TryEnqueue(() => AddButton.Focus(FocusState.Programmatic));
        }
        else
        {
            FocusRow(Rows[Math.Min(index, Rows.Count - 1)]);
        }
    }

    private void FocusRow(RegexRuleRow row)
    {
        RulesList.ScrollIntoView(row);
        DispatcherQueue.TryEnqueue(() =>
        {
            if (RulesList.ContainerFromItem(row) is not Control)
            {
                RulesList.UpdateLayout();
            }
            (RulesList.ContainerFromItem(row) as Control ?? RulesList).Focus(FocusState.Programmatic);
        });
    }

    private void UpdatePositions()
    {
        for (int index = 0; index < Rows.Count; index++)
        {
            Rows[index].SetPosition(index + 1);
        }
        UpdateListPresentation();
    }

    private void Row_RuleChanged(object? sender, EventArgs e) => QueueSave();

    private void QueueSave()
    {
        _editVersion++;
        ScheduleSave();
    }

    private void ScheduleSave()
    {
        _saveTimer.Stop();
        bool dirty = IsDirty;
        if (!_saving && !dirty)
        {
            _conflicted = false;
        }
        if (!_conflicted)
        {
            SaveError.IsOpen = false;
            if (dirty)
            {
                _saveTimer.Start();
            }
        }
        UpdateState();
    }

    private void UpdateState()
    {
        AddButton.IsEnabled = !_reloading;
        RulesList.IsEnabled = !_reloading;
        SaveErrorAction.IsEnabled = !_reloading;
        string? status = (_reloading, _saving, IsDirty, SaveError.IsOpen) switch
        {
            (true, _, _, _) => "正在读取…",
            (_, true, _, _) => "正在保存…",
            (_, _, true, true) => "有未保存的更改",
            (_, _, true, false) => "等待保存…",
            _ => _saveMessage,
        };
        SetStatusText(SaveStatus, status);
        if (_dialogStatus is not null && _dialogError is not null)
        {
            SetStatusText(_dialogStatus, status);
            _dialogError.Message = SaveError.Message;
            _dialogError.IsOpen = SaveError.IsOpen;
        }
    }

    private static void SetStatusText(TextBlock textBlock, string? message)
    {
        textBlock.Text = message ?? string.Empty;
        textBlock.Visibility = message is null ? Visibility.Collapsed : Visibility.Visible;
    }

    private async Task SaveAsync()
    {
        if (_saving || _conflicted || !IsDirty)
        {
            return;
        }

        var rules = Rows.Select(row => row.Rule).ToArray();
        long version = _editVersion;
        _saving = true;
        SaveError.IsOpen = false;
        UpdateState();
        try
        {
            using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(5));
            await _client.SetRegexRulesAsync(Stage, rules, _savedRules, timeout.Token);
            _savedRules = rules;
            _saveMessage = "已保存";
        }
        catch (RegexRulesConflictException)
        {
            _conflicted = true;
            ShowSaveError("文件中的规则已更改，本页的更改未保存。", "载入文件版本");
        }
        catch (Exception exception)
        {
            ReportFailure(exception);
            string message = exception is OperationCanceledException
                ? "保存超时，请重试。" : exception.Message;
            ShowSaveError(message, "重试");
        }
        finally
        {
            _saving = false;
            if (version != _editVersion && !_saveTimer.IsRunning)
            {
                ScheduleSave();
            }
            UpdateState();
        }
    }

    private async void SaveErrorAction_Click(object sender, RoutedEventArgs e)
    {
        if (!_conflicted)
        {
            _saveTimer.Stop();
            await SaveAsync();
            return;
        }

        _reloading = true;
        UpdateState();
        try
        {
            using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(5));
            RegexReplacementRulesState state = await _client.GetRegexRulesAsync(timeout.Token);
            LoadRules(Stage == "asr" ? state.Asr : state.Polish);
        }
        catch (Exception exception)
        {
            ReportFailure(exception);
            string message = exception is OperationCanceledException ? "读取超时。" : exception.Message;
            ShowSaveError($"无法载入文件版本：{message}", "载入文件版本");
        }
        finally
        {
            _reloading = false;
            UpdateState();
        }
    }

    private void ReportFailure(Exception exception) => _client.ReportLocalException(
        "regex_rules.save_failed", $"保存正则替换规则失败：{Stage}", exception);

    private void ShowSaveError(string message, string action)
    {
        SaveError.Message = message;
        SaveErrorAction.Content = action;
        SaveError.IsOpen = true;
    }
}

public sealed class RegexRuleRow(RegexReplacementRule rule) : INotifyPropertyChanged
{
    public event PropertyChangedEventHandler? PropertyChanged;
    internal event EventHandler? RuleChanged;

    internal RegexReplacementRule Rule { get; private set; } = rule;

    public int Position { get; private set; }
    public string PatternPreview => ToSingleLine(Rule.Pattern);
    public string ReplacementPreview => Rule.Replacement.Length == 0 ? "空文本" : ToSingleLine(Rule.Replacement);
    public string AccessibleName => $"第 {Position} 条规则，正则表达式 {PatternPreview}，替换为 {ReplacementPreview}";
    public string ToggleName => $"启用第 {Position} 条规则";
    public string MenuName => $"第 {Position} 条规则的操作";

    public bool Enabled
    {
        get => Rule.Enabled;
        set => SetRule(Rule with { Enabled = value });
    }

    internal void SetRule(RegexReplacementRule value)
    {
        if (Rule == value)
        {
            return;
        }

        Rule = value;
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(null));
        RuleChanged?.Invoke(this, EventArgs.Empty);
    }

    internal void SetPosition(int position)
    {
        if (Position == position)
        {
            return;
        }

        Position = position;
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(null));
    }

    private static string ToSingleLine(string value) =>
        value.Replace("\r\n", " ↵ ").Replace("\r", " ↵ ").Replace("\n", " ↵ ");
}
