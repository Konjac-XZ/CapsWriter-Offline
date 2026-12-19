using System.Collections.ObjectModel;
using System.Diagnostics;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Windows.ApplicationModel.DataTransfer;
using Windows.Foundation;

namespace CapsWriter_WinUI.Pages;

public sealed partial class ConfigurationPage : Page
{
    private static readonly TimeSpan AutoSaveDelay = TimeSpan.FromMilliseconds(500);
    private readonly PythonServiceClient _client;
    private readonly DispatcherQueueTimer _asrPromptSaveTimer;
    private readonly DispatcherQueueTimer _llmPromptSaveTimer;
    private readonly DispatcherQueueTimer _translationPromptSaveTimer;
    private readonly DispatcherQueueTimer _lexiconSaveTimer;
    private readonly DispatcherQueueTimer _historyRefreshTimer;
    private readonly SemaphoreSlim _configurationSaveLock = new(1, 1);
    private readonly HashSet<TextBox> _unconfirmed = [];
    private string? _providerId;
    private string _savedAsrPrompt = string.Empty;
    private string _savedLlmPrompt = string.Empty;
    private string _savedTranslationPrompt = string.Empty;
    private string _savedLexicon = string.Empty;
    private string? _lexiconRevision;
    private string? _pendingAsrDefault;
    private long _loadedGeneration;
    private bool _ready;
    private bool ConfigurationReady => _ready && _loadedGeneration == _client.ReadyGenerationId;
    private bool _applyingToggle;
    private bool _loading;
    private bool _loadingHistory;
    private CancellationTokenSource? _pageLifetime;

    public ObservableCollection<string> PolishHistoryItems { get; } = [];

    public ConfigurationPage()
    {
        InitializeComponent();
        SetConfigurationReady(false);
        _client = ((App)Application.Current).ServiceClient;
        _asrPromptSaveTimer = CreateAutoSaveTimer(AsrPromptSaveTimer_Tick);
        _llmPromptSaveTimer = CreateAutoSaveTimer(LlmPromptSaveTimer_Tick);
        _translationPromptSaveTimer = CreateAutoSaveTimer(TranslationPromptSaveTimer_Tick);
        _lexiconSaveTimer = CreateAutoSaveTimer(LexiconSaveTimer_Tick);
        _historyRefreshTimer = DispatcherQueue.CreateTimer();
        _historyRefreshTimer.Interval = TimeSpan.FromSeconds(2);
        _historyRefreshTimer.IsRepeating = true;
        _historyRefreshTimer.Tick += HistoryRefreshTimer_Tick;
        PolishHistoryList.ItemsSource = PolishHistoryItems;
    }

    private DispatcherQueueTimer CreateAutoSaveTimer(
        TypedEventHandler<DispatcherQueueTimer, object> tickHandler)
    {
        DispatcherQueueTimer timer = DispatcherQueue.CreateTimer();
        timer.Interval = AutoSaveDelay;
        timer.IsRepeating = false;
        timer.Tick += tickHandler;
        return timer;
    }

    private async void Page_Loaded(object sender, RoutedEventArgs e)
    {
        if (_pageLifetime is not null)
        {
            return;
        }
        _pageLifetime = new();
        _client.ContextSettingChanged += Client_ContextSettingChanged;
        _client.ConnectionStateChanged += Client_ConnectionStateChanged;
        _client.BackendStopped += Client_BackendStopped;
        _historyRefreshTimer.Start();
        await LoadConfigurationAsync();
        await RefreshPolishHistoryAsync();
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e)
    {
        _historyRefreshTimer.Stop();
        _client.ContextSettingChanged -= Client_ContextSettingChanged;
        _client.ConnectionStateChanged -= Client_ConnectionStateChanged;
        _client.BackendStopped -= Client_BackendStopped;
        _pageLifetime?.Cancel();
        _pageLifetime?.Dispose();
        _pageLifetime = null;
    }

    private void SetConfigurationReady(bool ready)
    {
        _ready = ready;
        AsrPromptBox.IsEnabled = ready && !string.IsNullOrWhiteSpace(_providerId);
        LlmPromptBox.IsEnabled = TranslationPromptBox.IsEnabled = ready;
        LexiconBox.IsEnabled = ready && !string.IsNullOrEmpty(_lexiconRevision);
        HistoryToggle.IsEnabled = TextboxToggle.IsEnabled = TextboxStateToggle.IsEnabled =
            VscodeWorkspaceToggle.IsEnabled = VisionToggle.IsEnabled = ready;
    }

    private void Client_BackendStopped(object? sender, long generation) =>
        DispatcherQueue.TryEnqueue(() =>
        {
            if (_pageLifetime is null || generation != _loadedGeneration) return;
            StopEditorSaveTimers();
            SetConfigurationReady(false);
        });

    private void Client_ConnectionStateChanged(object? sender, string state) =>
        DispatcherQueue.TryEnqueue(async () =>
        {
            if (!ConfigurationReady && _client.ReadyGenerationId != 0)
            {
                await LoadConfigurationAsync();
            }
        });

    private void Client_ContextSettingChanged(object? sender, ContextSettingChangedEvent change)
    {
        if (change.Target != "textbox_context")
        {
            return;
        }
        DispatcherQueue.TryEnqueue(() =>
        {
            if (!ConfigurationReady || _pageLifetime is null) return;
            _applyingToggle = true;
            TextboxToggle.IsOn = change.Enabled;
            _applyingToggle = false;
            ShowStatus(
                change.Enabled ? "热键已启用当前文本框上下文" : "热键已关闭当前文本框上下文",
                InfoBarSeverity.Informational);
        });
    }

    private async Task LoadConfigurationAsync()
    {
        if (_loading || _pageLifetime is null) return;
        long generation = _client.ReadyGenerationId;
        if (generation == 0)
        {
            SetConfigurationReady(false);
            return;
        }
        CancellationToken token = _pageLifetime.Token;
        string requestId = Guid.NewGuid().ToString("N");
        Stopwatch timing = Stopwatch.StartNew();
        double previousMs = 0;
        void LogStage(string stage)
        {
            double elapsedMs = timing.Elapsed.TotalMilliseconds;
            WinUiDiagnostics.Log(
                DiagnosticLevel.Debug,
                "configuration.load_stage",
                "Configuration page load timing",
                fields: new Dictionary<string, object?>
                {
                    ["request_id"] = requestId,
                    ["stage"] = stage,
                    ["elapsed_ms"] = elapsedMs,
                    ["stage_ms"] = elapsedMs - previousMs,
                });
            previousMs = elapsedMs;
        }
        try
        {
            LogStage("started");
            _loading = true;
            SetConfigurationReady(false);
            StopEditorSaveTimers();
            ShowStatus("正在读取配置…", InfoBarSeverity.Informational, true);
            LogStage("requesting");
            // Finish queued saves before reading the baseline for the next edit.
            await _configurationSaveLock.WaitAsync(token);
            ConfigurationState state;
            try
            {
                state = await _client.GetConfigurationAsync(token, requestId);
            }
            finally
            {
                _configurationSaveLock.Release();
            }
            token.ThrowIfCancellationRequested();
            if (generation != _client.ReadyGenerationId) return;
            LogStage("response_deserialized");
            // A reload can overtake an autosave queued behind another field.
            // Read the drafts after in-flight writes have updated their baselines,
            // before assigning any incoming text, even on the same generation.
            bool hasBaseline = _loadedGeneration != 0;
            string? previousProvider = _providerId;
            string? previousRevision = _lexiconRevision;
            ConfigurationDraft Capture(string baseline, TextBox editor) =>
                new(baseline, editor.Text, _unconfirmed.Contains(editor));
            ConfigurationDraft asr = Capture(_savedAsrPrompt, AsrPromptBox);
            ConfigurationDraft llm = Capture(_savedLlmPrompt, LlmPromptBox);
            ConfigurationDraft translation = Capture(_savedTranslationPrompt, TranslationPromptBox);
            ConfigurationDraft lexicon = Capture(_savedLexicon, LexiconBox);
            _providerId = state.ProviderId;
            _pendingAsrDefault = null;
            AsrPromptTitle.Text = "ASR Prompt";
            AsrPromptBox.Text = state.AsrPrompt;
            LogStage("asr_prompt_applied");
            LlmPromptBox.Text = state.LlmPrompt;
            LogStage("llm_prompt_applied");
            TranslationPromptBox.Text = state.TranslationPrompt;
            LogStage("translation_prompt_applied");
            HistoryToggle.IsOn = state.HistoryContextEnabled;
            TextboxToggle.IsOn = state.TextboxContextEnabled;
            TextboxStateToggle.IsOn = state.ActiveTextboxStateEnabled;
            VscodeWorkspaceToggle.IsOn = state.VscodeWorkspaceContextEnabled;
            VisionToggle.IsOn = state.VisionContextEnabled;
            _lexiconRevision = state.LexiconRevision;
            LexiconBox.Text = state.LexiconText;
            LogStage("toggles_and_lexicon_applied");
            // TextBox can normalize multiline text (notably line endings). Use the
            // value read back from the control as the clean baseline so merely
            // loading the page cannot look like a user edit.
            _savedAsrPrompt = AsrPromptBox.Text;
            _savedLlmPrompt = LlmPromptBox.Text;
            _savedTranslationPrompt = TranslationPromptBox.Text;
            _savedLexicon = LexiconBox.Text;
            _loadedGeneration = generation;
            _unconfirmed.Clear();
            SetConfigurationReady(true);
            if (hasBaseline)
            {
                RestoreDraft(asr, AsrPromptBox, _asrPromptSaveTimer, $"ASR Prompt ({previousProvider})",
                    previousProvider == _providerId);
                RestoreDraft(llm, LlmPromptBox, _llmPromptSaveTimer, "LLM Prompt");
                RestoreDraft(translation, TranslationPromptBox, _translationPromptSaveTimer, "Translation Prompt");
                RestoreDraft(lexicon, LexiconBox, _lexiconSaveTimer, "用户词库",
                    previousRevision == _lexiconRevision);
            }
            if (LexiconBox.IsEnabled)
            {
                StatusBar.IsOpen = false;
            }
            else
            {
                ShowStatus("读取用户词库失败，请检查文件后重新加载", InfoBarSeverity.Error);
            }
            LogStage("completed");
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested)
        {
        }
        catch (Exception exception)
        {
            LogStage("failed");
            string eventId = _client.ReportLocalException(
                "configuration.read_failed",
                "读取配置失败",
                exception);
            ShowStatus($"读取配置失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            _loading = false;
            // A new hello may have arrived while the old read was being cancelled.
            long current = _client.ReadyGenerationId;
            if (_pageLifetime is not null && current != 0 && (generation != current || token.IsCancellationRequested))
            {
                DispatcherQueue.TryEnqueue(async () => await LoadConfigurationAsync());
            }
        }
    }

    private void RestoreDraft(ConfigurationDraft draft, TextBox editor, DispatcherQueueTimer timer,
        string label, bool sameTarget = true)
    {
        if (!draft.NeedsRecovery(editor.Text)) return;
        if (draft.CanResume(editor.Text, sameTarget && editor.IsEnabled))
        {
            editor.Text = draft.Text;
            RestartAutoSaveTimer(timer);
            return;
        }
        // Keep conflicting drafts available for manual copying without submitting
        // them against a different provider, revision, or newer server value.
        RecoveredDrafts.Children.Add(new TextBox
        {
            Header = label, Text = draft.Text, IsReadOnly = true, AcceptsReturn = true,
            TextWrapping = TextWrapping.Wrap, MaxHeight = 160,
        });
        DraftRecovery.Visibility = Visibility.Visible;
    }

    private async void Reload_Click(object sender, RoutedEventArgs e) => await LoadConfigurationAsync();

    private void AsrPromptBox_TextChanged(object sender, TextChangedEventArgs e)
    {
        UpdateAutoSaveTimer(AsrPromptBox, _savedAsrPrompt, _asrPromptSaveTimer);
    }

    private void LlmPromptBox_TextChanged(object sender, TextChangedEventArgs e)
    {
        UpdateAutoSaveTimer(LlmPromptBox, _savedLlmPrompt, _llmPromptSaveTimer);
    }

    private void TranslationPromptBox_TextChanged(object sender, TextChangedEventArgs e)
    {
        UpdateAutoSaveTimer(
            TranslationPromptBox, _savedTranslationPrompt, _translationPromptSaveTimer);
    }

    private void LexiconBox_TextChanged(object sender, TextChangedEventArgs e)
    {
        UpdateAutoSaveTimer(LexiconBox, _savedLexicon, _lexiconSaveTimer);
    }

    private void UpdateAutoSaveTimer(
        TextBox textBox,
        string savedText,
        DispatcherQueueTimer timer)
    {
        timer.Stop();
        if (!ConfigurationReady || textBox.Text == savedText)
        {
            return;
        }
        timer.Start();
    }

    private void RestartAutoSaveTimer(DispatcherQueueTimer timer)
    {
        if (!ConfigurationReady)
        {
            return;
        }
        timer.Stop();
        timer.Start();
    }

    private void StopEditorSaveTimers()
    {
        _asrPromptSaveTimer.Stop();
        _llmPromptSaveTimer.Stop();
        _translationPromptSaveTimer.Stop();
        _lexiconSaveTimer.Stop();
    }

    private void EditableTextBox_CopyingToClipboard(
        TextBox sender,
        TextControlCopyingToClipboardEventArgs args)
    {
        args.Handled = true;
        CopySelectionToClipboard(sender, cut: false);
    }

    private void EditableTextBox_CuttingToClipboard(
        TextBox sender,
        TextControlCuttingToClipboardEventArgs args)
    {
        args.Handled = true;
        CopySelectionToClipboard(sender, cut: true);
    }

    private void CopySelectionToClipboard(TextBox textBox, bool cut)
    {
        string operation = cut ? "cut" : "copy";
        string editor = GetEditorLogName(textBox);
        int selectionLength = textBox.SelectionLength;
        _client.ReportLocalLog(
            $"剪贴板命令触发：operation={operation} editor={editor} selection_length={selectionLength}",
            "DEBUG",
            "clipboard.command_triggered");
        if (selectionLength <= 0)
        {
            return;
        }

        string selectedText = textBox.SelectedText;
        try
        {
            DataPackage dataPackage = new();
            dataPackage.SetText(selectedText);
            Clipboard.SetContent(dataPackage);
            try
            {
                Clipboard.Flush();
            }
            catch (Exception exception)
            {
                // SetContent already completed. Flush only detaches the data from
                // this process so it survives application shutdown; a Flush
                // failure must not turn a usable copy into a failed cut.
                _client.ReportLocalException(
                    "clipboard.flush_failed",
                    "剪贴板持久化失败，但本次复制内容仍可使用",
                    exception,
                    level: "WARNING");
            }
            if (cut)
            {
                textBox.SelectedText = string.Empty;
            }
            _client.ReportLocalLog(
                $"剪贴板写入成功：operation={operation} editor={editor} text_length={selectedText.Length}",
                "DEBUG",
                "clipboard.write_completed");
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "clipboard.write_failed",
                $"剪贴板写入失败：operation={operation} editor={editor}",
                exception);
            ShowStatus(
                $"{(cut ? "剪切" : "复制")}失败（事件 {eventId}）",
                InfoBarSeverity.Error);
        }
    }

    private string GetEditorLogName(TextBox textBox) =>
        ReferenceEquals(textBox, AsrPromptBox)
            ? "asr_prompt"
            : ReferenceEquals(textBox, LlmPromptBox)
                ? "llm_prompt"
                : ReferenceEquals(textBox, TranslationPromptBox)
                    ? "translation_prompt"
                : ReferenceEquals(textBox, LexiconBox)
                    ? "lexicon"
                    : "unknown";

    private async void EditableTextBox_LostFocus(object sender, RoutedEventArgs e)
    {
        if (!ConfigurationReady || sender is not TextBox textBox)
        {
            return;
        }
        if (ReferenceEquals(textBox, AsrPromptBox))
        {
            _asrPromptSaveTimer.Stop();
            await SaveAsrPromptAsync();
        }
        else if (ReferenceEquals(textBox, LlmPromptBox))
        {
            _llmPromptSaveTimer.Stop();
            await SaveLlmPromptAsync();
        }
        else if (ReferenceEquals(textBox, TranslationPromptBox))
        {
            _translationPromptSaveTimer.Stop();
            await SaveTranslationPromptAsync();
        }
        else if (ReferenceEquals(textBox, LexiconBox))
        {
            _lexiconSaveTimer.Stop();
            await SaveLexiconAsync();
        }
    }

    private async void AsrPromptSaveTimer_Tick(DispatcherQueueTimer sender, object args) =>
        await SaveAsrPromptAsync();

    private async void LlmPromptSaveTimer_Tick(DispatcherQueueTimer sender, object args) =>
        await SaveLlmPromptAsync();

    private async void TranslationPromptSaveTimer_Tick(
        DispatcherQueueTimer sender, object args) =>
        await SaveTranslationPromptAsync();

    private async void LexiconSaveTimer_Tick(DispatcherQueueTimer sender, object args) =>
        await SaveLexiconAsync();

    private async void HistoryRefreshTimer_Tick(DispatcherQueueTimer sender, object args) =>
        await RefreshPolishHistoryAsync();

    private async Task RefreshPolishHistoryAsync()
    {
        if (_loadingHistory || _pageLifetime is null || !_client.IsRunning)
        {
            return;
        }
        _loadingHistory = true;
        CancellationToken token = _pageLifetime.Token;
        try
        {
            IReadOnlyList<string> items = (await _client.GetPolishHistoryAsync(token))
                .Reverse()
                .ToArray();
            if (token.IsCancellationRequested) return;
            if (!PolishHistoryItems.SequenceEqual(items))
            {
                PolishHistoryItems.Clear();
                foreach (string item in items)
                {
                    PolishHistoryItems.Add(item);
                }
            }
            bool hasItems = PolishHistoryItems.Count > 0;
            PolishHistoryList.Visibility = hasItems
                ? Visibility.Visible
                : Visibility.Collapsed;
            EmptyPolishHistoryText.Text = HistoryToggle.IsOn ? "暂无内容" : "已关闭";
            EmptyPolishHistoryText.Visibility = hasItems
                ? Visibility.Collapsed
                : Visibility.Visible;
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested)
        {
        }
        catch
        {
            if (PolishHistoryItems.Count == 0)
            {
                PolishHistoryList.Visibility = Visibility.Collapsed;
                EmptyPolishHistoryText.Text = "读取失败";
                EmptyPolishHistoryText.Visibility = Visibility.Visible;
            }
        }
        finally
        {
            _loadingHistory = false;
        }
    }

    private void RestoreAsrDefaultIfUnfocused()
    {
        if (_pendingAsrDefault is not { } effective
            || AsrPromptBox.FocusState != FocusState.Unfocused
            || AsrPromptBox.Text != _savedAsrPrompt)
        {
            return;
        }
        // A pause between deleting the old prompt and typing its replacement
        // must not insert the default text under the caret.
        _pendingAsrDefault = null;
        AsrPromptBox.Text = effective;
        _savedAsrPrompt = AsrPromptBox.Text;
        _asrPromptSaveTimer.Stop();
    }

    private async Task SaveAsrPromptAsync()
    {
        if (!ConfigurationReady) return;
        string text = AsrPromptBox.Text;
        if (text == _savedAsrPrompt)
        {
            RestoreAsrDefaultIfUnfocused();
            return;
        }
        if (string.IsNullOrWhiteSpace(_providerId))
        {
            ShowStatus("当前没有可保存 Prompt 的转录服务商", InfoBarSeverity.Warning);
            return;
        }
        long generation = _loadedGeneration;
        await _configurationSaveLock.WaitAsync();
        try
        {
            if (!ConfigurationReady || generation != _loadedGeneration) return;
            if (text == _savedAsrPrompt || text != AsrPromptBox.Text)
            {
                return;
            }
            var result = await _client.SetAsrPromptAsync(_providerId, text);
            _savedAsrPrompt = text;
            _unconfirmed.Remove(AsrPromptBox);
            _pendingAsrDefault = string.IsNullOrWhiteSpace(text)
                ? result.GetProperty("asr_prompt").GetString()
                : null;
            ShowStatus(_pendingAsrDefault is null ? "ASR Prompt 已自动保存" : "ASR Prompt 已恢复默认值",
                InfoBarSeverity.Success);
            RestoreAsrDefaultIfUnfocused();
        }
        catch (Exception exception)
        {
            _unconfirmed.Add(AsrPromptBox);
            string eventId = _client.ReportLocalException(
                "configuration.asr_prompt_save_failed",
                "保存 ASR Prompt 失败",
                exception);
            ShowStatus($"保存 ASR Prompt 失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            _configurationSaveLock.Release();
            if (text != AsrPromptBox.Text && AsrPromptBox.Text != _savedAsrPrompt)
            {
                RestartAutoSaveTimer(_asrPromptSaveTimer);
            }
        }
    }

    private async Task SaveLlmPromptAsync()
    {
        string text = LlmPromptBox.Text;
        if (!ConfigurationReady || text == _savedLlmPrompt)
        {
            return;
        }
        long generation = _loadedGeneration;
        await _configurationSaveLock.WaitAsync();
        try
        {
            if (!ConfigurationReady || generation != _loadedGeneration) return;
            if (text == _savedLlmPrompt || text != LlmPromptBox.Text)
            {
                return;
            }
            await _client.SetLlmPromptAsync(text);
            _savedLlmPrompt = text;
            _unconfirmed.Remove(LlmPromptBox);
            ShowStatus("LLM Prompt 已自动保存", InfoBarSeverity.Success);
        }
        catch (Exception exception)
        {
            _unconfirmed.Add(LlmPromptBox);
            string eventId = _client.ReportLocalException(
                "configuration.llm_prompt_save_failed",
                "保存 LLM Prompt 失败",
                exception);
            ShowStatus($"保存 LLM Prompt 失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            _configurationSaveLock.Release();
            if (text != LlmPromptBox.Text)
            {
                RestartAutoSaveTimer(_llmPromptSaveTimer);
            }
        }
    }

    private async Task SaveTranslationPromptAsync()
    {
        string text = TranslationPromptBox.Text;
        if (!ConfigurationReady || text == _savedTranslationPrompt)
        {
            return;
        }
        long generation = _loadedGeneration;
        await _configurationSaveLock.WaitAsync();
        try
        {
            if (!ConfigurationReady || generation != _loadedGeneration) return;
            if (text == _savedTranslationPrompt || text != TranslationPromptBox.Text)
            {
                return;
            }
            await _client.SetTranslationPromptAsync(text);
            _savedTranslationPrompt = text;
            _unconfirmed.Remove(TranslationPromptBox);
            ShowStatus("LLM Translation Prompt 已自动保存", InfoBarSeverity.Success);
        }
        catch (Exception exception)
        {
            _unconfirmed.Add(TranslationPromptBox);
            string eventId = _client.ReportLocalException(
                "configuration.translation_prompt_save_failed",
                "保存 LLM Translation Prompt 失败",
                exception);
            ShowStatus($"保存 LLM Translation Prompt 失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            _configurationSaveLock.Release();
            if (text != TranslationPromptBox.Text)
            {
                RestartAutoSaveTimer(_translationPromptSaveTimer);
            }
        }
    }

    private async void ContextToggle_Toggled(object sender, RoutedEventArgs e)
    {
        if (!ConfigurationReady || _applyingToggle || sender is not ToggleSwitch toggle)
        {
            return;
        }
        string name = ReferenceEquals(toggle, HistoryToggle)
            ? "history"
            : ReferenceEquals(toggle, TextboxToggle)
                ? "textbox"
                : ReferenceEquals(toggle, TextboxStateToggle)
                    ? "textbox_state"
                    : ReferenceEquals(toggle, VscodeWorkspaceToggle)
                        ? "vscode_workspace"
                        : "vision";
        long generation = _loadedGeneration;
        bool requested = toggle.IsOn;
        _client.ReportLocalLog(
            $"上下文设置请求：{name}={requested}",
            "DEBUG",
            "configuration.context_requested");
        try
        {
            System.Text.Json.JsonElement result = await _client.SetContextSettingAsync(
                name,
                requested);
            if (!ConfigurationReady || generation != _loadedGeneration) return;
            if (!result.TryGetProperty("enabled", out System.Text.Json.JsonElement value)
                || value.ValueKind is not System.Text.Json.JsonValueKind.True
                    and not System.Text.Json.JsonValueKind.False)
            {
                throw new InvalidDataException("Python 后端未返回有效的配置读回值");
            }
            bool persisted = value.GetBoolean();
            if (persisted != requested)
            {
                throw new InvalidDataException(
                    $"配置读回不一致：请求 {requested}，实际 {persisted}");
            }
            _client.ReportLocalLog(
                $"已{(persisted ? "启用" : "关闭")} {ContextSettingDisplayName(name)}",
                "INFO",
                "configuration.context_applied");
            ShowStatus("上下文设置已保存并立即生效", InfoBarSeverity.Success);
            if (ReferenceEquals(toggle, HistoryToggle))
            {
                await RefreshPolishHistoryAsync();
            }
        }
        catch (Exception exception)
        {
            if (!ConfigurationReady || generation != _loadedGeneration) return;
            string eventId = _client.ReportLocalException(
                "configuration.context_apply_failed",
                $"上下文设置失败：{name}={requested}",
                exception);
            if (exception is TimeoutException)
            {
                // A timed-out write may still be applied. The ordered read is
                // authoritative and reload preserves any concurrent text edits.
                await LoadConfigurationAsync();
                return;
            }
            ShowStatus($"保存上下文设置失败（事件 {eventId}）", InfoBarSeverity.Error);
            if (ConfigurationReady && toggle.IsOn == requested)
            {
                _applyingToggle = true;
                toggle.IsOn = !requested;
                _applyingToggle = false;
            }
        }
    }

    private static string ContextSettingDisplayName(string name) => name switch
    {
        "history" => "最近上屏内容上下文",
        "textbox" => "文本框上下文",
        "textbox_state" => "活动文本框状态",
        "vscode_workspace" => "VS Code 工程上下文",
        "vision" => "视觉上下文",
        _ => "上下文设置",
    };

    private async Task SaveLexiconAsync()
    {
        string text = LexiconBox.Text;
        if (!ConfigurationReady || text == _savedLexicon)
        {
            return;
        }
        long generation = _loadedGeneration;
        await _configurationSaveLock.WaitAsync();
        try
        {
            if (!ConfigurationReady || generation != _loadedGeneration) return;
            if (text == _savedLexicon || text != LexiconBox.Text || string.IsNullOrEmpty(_lexiconRevision))
            {
                return;
            }
            var result = await _client.SetLexiconAsync(text, _lexiconRevision);
            _lexiconRevision = result.GetProperty("lexicon_revision").GetString()
                ?? throw new InvalidDataException("用户词库版本缺失");
            int count = result.TryGetProperty("entry_count", out System.Text.Json.JsonElement value)
                ? value.GetInt32()
                : 0;
            _savedLexicon = text;
            _unconfirmed.Remove(LexiconBox);
            ShowStatus($"用户词库已自动保存，共 {count} 条", InfoBarSeverity.Success);
        }
        catch (Exception exception)
        {
            _unconfirmed.Add(LexiconBox);
            string eventId = _client.ReportLocalException(
                "configuration.lexicon_save_failed",
                "保存用户词库失败",
                exception);
            ShowStatus($"保存用户词库失败：{exception.Message}（事件 {eventId}）", InfoBarSeverity.Error);
        }
        finally
        {
            _configurationSaveLock.Release();
            if (text != LexiconBox.Text)
            {
                RestartAutoSaveTimer(_lexiconSaveTimer);
            }
        }
    }

    private async void ClearHistory_Click(object sender, RoutedEventArgs e)
    {
        try
        {
            System.Text.Json.JsonElement result = await _client.ClearHistoryAsync();
            int cleared = result.TryGetProperty("cleared", out System.Text.Json.JsonElement count)
                ? count.GetInt32()
                : 0;
            ShowStatus($"已清空 {cleared} 条最近上屏历史", InfoBarSeverity.Success);
            await RefreshPolishHistoryAsync();
        }
        catch (Exception exception)
        {
            string eventId = _client.ReportLocalException(
                "history.clear_failed",
                "清空最近上屏历史失败",
                exception);
            ShowStatus($"清空最近上屏历史失败（事件 {eventId}）", InfoBarSeverity.Error);
        }
    }

    private void ShowStatus(string message, InfoBarSeverity severity, bool progress = false)
    {
        StatusBar.Message = message;
        StatusBar.Severity = severity;
        StatusBar.IsOpen = true;
        StatusBar.IsIconVisible = !progress;
    }
}
