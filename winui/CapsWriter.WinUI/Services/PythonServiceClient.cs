using System.Collections.Concurrent;
using System.ComponentModel;
using System.Diagnostics;
using System.Text.Json;
using System.Text.RegularExpressions;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Models;
using Windows.Storage;

namespace CapsWriter_WinUI.Services;

public sealed partial class PythonServiceClient : IAsyncDisposable
{
    private const string EventMarker = "CW_GUI:";
    private const string CommandMarker = "CW_COMMAND:";
    private const int MaxBufferedLogs = 500;
    private const string LegacyLogLevelSettingKey = "PythonLogLevel";
    private const string GuiLogLevelSettingKey = "PythonGuiLogLevel";
    private const string FileLogLevelSettingKey = "PythonFileLogLevel";
    private static readonly HashSet<string> SupportedLogLevels =
        new(StringComparer.Ordinal) { "TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL" };
    private readonly ConcurrentDictionary<string, TaskCompletionSource<JsonElement>> _pending = new();
    private readonly ConcurrentQueue<LogEntry> _logs = new();
    private readonly SemaphoreSlim _writeLock = new(1, 1);
    private readonly SemaphoreSlim _ownerLock = new(1, 1);
    private readonly CancellationTokenSource _shutdown = new();
    private volatile Generation? _generation;
    private Task? _pendingRestart;
    private long _nextGenerationId;
    private int _restartFailureCount;
    private volatile bool _manualStop;
    private volatile bool _disposed;
    private string _connectionState = "尚未启动";
    private string _preferredGuiLogLevel = LoadPreferredLogLevel(GuiLogLevelSettingKey);
    private string _preferredFileLogLevel = LoadPreferredLogLevel(FileLogLevelSettingKey);

    public PythonServiceClient()
    {
        try
        {
            WinUiDiagnostics.Configure().HealthChanged += Diagnostics_HealthChanged;
        }
        catch (Exception exception)
        {
            Debug.WriteLine($"Unable to subscribe to WinUI logging health: {exception}");
        }
    }

    public event EventHandler<LogEntry>? LogReceived;
    public event EventHandler<ServiceSnapshot>? SnapshotReceived;
    public event EventHandler<StatusOverlayEvent>? StatusOverlayReceived;
    internal event EventHandler<long>? BackendStopped;
    public event EventHandler<AudioCueEvent>? AudioCueReceived;
    public event EventHandler<int>? DailyInputCountChanged;
    public event EventHandler<ContextSettingChangedEvent>? ContextSettingChanged;
    public event EventHandler<string>? ConnectionStateChanged;
    public event EventHandler<LoggingHealthEvent>? LoggingHealthChanged;
    public event EventHandler<ServiceHealthEvent>? ServiceHealthChanged;
    public event EventHandler<TranscriptionFailureEvent>? TranscriptionFailed;

    public ServiceSnapshot? LastSnapshot => _generation?.Snapshot;
    internal IReadOnlyList<InputDeviceState> CurrentInputDevices => _generation?.InputDevices ?? [];
    public string ConnectionState => Volatile.Read(ref _connectionState);
    public bool IsRunning => _generation is { StopStarted: 0, Process.HasExited: false };
    public bool TranslationShortcutEnabled => _generation?.TranslationShortcutEnabled == true;
    public string PreferredGuiLogLevel => _preferredGuiLogLevel;
    public string PreferredFileLogLevel => _preferredFileLogLevel;
    public string PreferredLogLevel => _preferredFileLogLevel;
    public LoggingSessionEvent? CurrentCoreLoggingSession { get; private set; }
    public string? CurrentCoreSessionDirectory => CurrentCoreLoggingSession?.SessionDirectory;

    internal void SampleFeedbackMemory(string feedbackId, string stage)
    {
        if (_generation?.CoreProcess is Process core)
        {
            FeedbackTiming.SampleProcessMemory(feedbackId, stage, core);
        }
    }

    public IReadOnlyList<LogEntry> RecentLogs =>
        _logs.Where(entry => IsGuiLogEnabled(entry.Level)).ToArray();

    public void ClearLogs() => _logs.Clear();

    internal bool IsCurrentOverlayEvent(StatusOverlayEvent entry) =>
        _generation is { StopStarted: 0 } current && current.Id == entry.GenerationId;

    public bool IsGuiLogEnabled(string level) => GuiLogFilter.IsEnabled(level, _preferredGuiLogLevel);

    private void Diagnostics_HealthChanged(object? sender, LoggingSinkHealth health)
    {
        string level = string.Equals(health.State, "healthy", StringComparison.Ordinal)
            ? "DEBUG"
            : "WARNING";
        AddLog(
            level,
            string.Equals(health.State, "healthy", StringComparison.Ordinal)
                ? "logging.sink_recovered"
                : "logging.sink_degraded",
            Guid.NewGuid().ToString(),
            $"WinUI 日志通道 {health.Channel} 状态：{health.State}（丢弃 {health.DroppedCount}）");
    }

    public void ReportLocalLog(
        string text,
        string level,
        string eventName)
    {
        DiagnosticLevel diagnosticLevel = level.ToUpperInvariant() switch
        {
            "TRACE" => DiagnosticLevel.Trace,
            "DEBUG" => DiagnosticLevel.Debug,
            "INFO" => DiagnosticLevel.Info,
            "WARNING" => DiagnosticLevel.Warning,
            "ERROR" => DiagnosticLevel.Error,
            "CRITICAL" => DiagnosticLevel.Critical,
            _ => DiagnosticLevel.Debug,
        };
        DiagnosticRecord record = WinUiDiagnostics.Log(
            diagnosticLevel,
            eventName,
            text,
            logger: typeof(PythonServiceClient).FullName ?? nameof(PythonServiceClient));
        AddLog(level, eventName, record.EventId, text);
    }

    public string ReportLocalException(
        string eventName,
        string safeMessage,
        Exception exception,
        IReadOnlyDictionary<string, object?>? fields = null,
        string level = "ERROR") =>
        LogException(eventName, safeMessage, exception, fields, level);

    public async Task StartAsync(CancellationToken cancellationToken = default)
    {
        ObjectDisposedException.ThrowIf(_disposed, this);
        _manualStop = false;
        await StartGenerationAsync(cancellationToken);
    }

    private async Task StartGenerationAsync(CancellationToken cancellationToken)
    {
        await _ownerLock.WaitAsync(cancellationToken);
        try
        {
            if (_generation is not null || _disposed || _manualStop)
            {
                return;
            }

            string? root = RepositoryLocator.FindRoot();
            if (root is null)
            {
                HandleStartupFailure("找不到 CapsWriter Python 后端", null);
                return;
            }

            string python = Path.Combine(root, ".venv", "Scripts", "python.exe");
            if (!File.Exists(python))
            {
                HandleStartupFailure("找不到 .venv\\Scripts\\python.exe", null);
                return;
            }

            ProcessStartInfo startInfo = new()
            {
                FileName = python,
                WorkingDirectory = root,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardInputEncoding = new System.Text.UTF8Encoding(
                    encoderShouldEmitUTF8Identifier: false),
                StandardOutputEncoding = System.Text.Encoding.UTF8,
                StandardErrorEncoding = System.Text.Encoding.UTF8,
            };
            startInfo.ArgumentList.Add(Path.Combine(root, "core_client.py"));
            startInfo.Environment["CAPSWRITER_GUI_PROTOCOL"] = "2";
            startInfo.Environment["CAPSWRITER_ROOT"] = root;
            startInfo.Environment["CAPSWRITER_GUI_LOG_LEVEL"] = _preferredGuiLogLevel;
            startInfo.Environment["CAPSWRITER_FILE_LOG_LEVEL"] = _preferredFileLogLevel;
            startInfo.Environment["CAPSWRITER_NATIVE_HOTKEY"] = "f15,f16";
            // Reader-side UTF-8 decoding does not change Python's writer-side
            // locale. On zh-CN Windows a redirected Python stdout otherwise
            // remains GBK and can fail before a protocol frame reaches us.
            startInfo.Environment["PYTHONUTF8"] = "1";
            startInfo.Environment["PYTHONIOENCODING"] = "utf-8";

            Process process = new() { StartInfo = startInfo, EnableRaisingEvents = true };
            try
            {
                if (!process.Start())
                {
                    process.Dispose();
                    HandleStartupFailure("Python 后端启动失败", null);
                    return;
                }
            }
            catch (Exception exception)
            {
                process.Dispose();
                HandleStartupFailure("Python 后端启动失败", exception);
                return;
            }

            CancellationTokenSource lifetime = CancellationTokenSource.CreateLinkedTokenSource(_shutdown.Token);
            Generation generation = new(Interlocked.Increment(ref _nextGenerationId), process, lifetime);
            _generation = generation;
            CurrentCoreLoggingSession = null;
            SetConnectionState("正在连接 Python 后端…");
            StreamReader output = process.StandardOutput;
            StreamReader error = process.StandardError;
            generation.StandardOutputTask = Task.Run(
                () => ReadOutputAsync(generation, output, generation.Token));
            generation.StandardErrorTask = Task.Run(
                () => ReadErrorAsync(generation, error, generation.Token));
            generation.ExitTask = ObserveExitAsync(generation, generation.Token);
            generation.OwnerTask = ObserveGenerationAsync(generation);
            WinUiDiagnostics.Log(
                DiagnosticLevel.Debug,
                "backend.generation_started",
                "Python backend generation started",
                new Dictionary<string, object?>
                {
                    ["generation_id"] = generation.Id,
                    ["process_id"] = process.Id,
                });
        }
        finally
        {
            _ownerLock.Release();
        }
    }

    public Task<JsonElement> RequestSnapshotAsync(CancellationToken cancellationToken = default) =>
        SendCommandAsync("get_snapshot", null, cancellationToken);

    public async Task ToggleRecordingAsync(
        string shortcut,
        string? feedbackId = null,
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "toggle_recording", new { shortcut, feedback_id = feedbackId }, cancellationToken, feedbackId);
        if (!result.GetProperty("accepted").GetBoolean())
        {
            throw new InvalidOperationException($"后端未启用录音热键 {shortcut}");
        }
    }

    public async Task<string> GetLogLevelAsync(CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync("get_log_level", null, cancellationToken);
        return ReadLogLevel(result);
    }

    public async Task<(string GuiLevel, string FileLevel)> GetLogLevelsAsync(
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync("get_log_levels", null, cancellationToken);
        string guiLevel = ReadNamedLogLevel(result, "gui_level");
        string fileLevel = ReadNamedLogLevel(result, "file_level");
        _preferredGuiLogLevel = guiLevel;
        _preferredFileLogLevel = fileLevel;
        return (guiLevel, fileLevel);
    }

    public async Task<string> SetGuiLogLevelAsync(
        string level,
        CancellationToken cancellationToken = default)
    {
        string confirmed = await SetOutputLogLevelAsync(
            "set_gui_log_level",
            level,
            cancellationToken);
        _preferredGuiLogLevel = confirmed;
        SavePreferredLogLevel(GuiLogLevelSettingKey, confirmed);
        return confirmed;
    }

    public async Task<string> SetFileLogLevelAsync(
        string level,
        CancellationToken cancellationToken = default)
    {
        string confirmed = await SetOutputLogLevelAsync(
            "set_file_log_level",
            level,
            cancellationToken);
        _preferredFileLogLevel = confirmed;
        SavePreferredLogLevel(FileLogLevelSettingKey, confirmed);
        return confirmed;
    }

    private async Task<string> SetOutputLogLevelAsync(
        string command,
        string level,
        CancellationToken cancellationToken)
    {
        string requested = NormalizeLogLevel(level);
        JsonElement result = await SendCommandAsync(
            command,
            new { level = requested },
            cancellationToken);
        return ReadLogLevel(result);
    }

    public async Task<string> SetLogLevelAsync(
        string level,
        CancellationToken cancellationToken = default)
    {
        string requested = NormalizeLogLevel(level);
        JsonElement result = await SendCommandAsync(
            "set_log_level",
            new { level = requested },
            cancellationToken);
        string confirmed = ReadLogLevel(result);
        _preferredGuiLogLevel = confirmed;
        _preferredFileLogLevel = confirmed;
        SavePreferredLogLevel(GuiLogLevelSettingKey, confirmed);
        SavePreferredLogLevel(FileLogLevelSettingKey, confirmed);
        return confirmed;
    }

    public Task<JsonElement> SetSessionConstraintAsync(string text, CancellationToken cancellationToken = default) =>
        SendCommandAsync("set_session_constraint", new { text }, cancellationToken);

    public Task<JsonElement> SetActiveModelAsync(ModelState model, CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "set_active_model",
            new { provider_id = model.ProviderId, model_id = model.ModelId },
            cancellationToken);

    public Task<JsonElement> SetInputDeviceAsync(string deviceId, CancellationToken cancellationToken = default) =>
        SendCommandAsync("set_input_device", new { device_id = deviceId }, cancellationToken);

    public async Task<ConfigurationState> SetRecordingPostprocessingAsync(
        bool trim, int longPauseMs, int speechPadMs, int boundarySilenceMs, double autoSpeed,
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync("set_recording_postprocessing", new
        {
            trim_long_pauses = trim,
            long_pause_ms = longPauseMs,
            speech_pad_ms = speechPadMs,
            boundary_silence_ms = boundarySilenceMs,
            auto_speed = autoSpeed,
        }, cancellationToken);
        ConfigurationState confirmed = result.Deserialize<ConfigurationState>()
            ?? throw new InvalidDataException("录音后处理设置确认失败");
        if (confirmed.TrimLongPauses != trim || confirmed.LongPauseMs != longPauseMs
            || confirmed.SpeechPadMs != speechPadMs || confirmed.BoundarySilenceMs != boundarySilenceMs
            || Math.Abs(confirmed.AutoSpeed - autoSpeed) > 0.00001)
            throw new InvalidDataException("录音后处理设置确认失败");
        return confirmed;
    }

    public async Task<bool> SetTrimLongPausesAsync(bool enabled, CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync("set_trim_long_pauses", new { enabled }, cancellationToken);
        if (!result.TryGetProperty("enabled", out JsonElement confirmed)
            || confirmed.ValueKind is not (JsonValueKind.True or JsonValueKind.False)
            || confirmed.GetBoolean() != enabled)
        {
            throw new InvalidDataException("缩短长停顿设置确认失败");
        }
        return confirmed.GetBoolean();
    }

    public async Task<ConfigurationState> GetConfigurationAsync(
        CancellationToken cancellationToken = default,
        string? diagnosticRequestId = null)
    {
        JsonElement result = await SendCommandAsync("get_configuration", null, cancellationToken, diagnosticRequestId);
        return result.Deserialize<ConfigurationState>()
            ?? throw new InvalidDataException("Python 后端返回了无效配置");
    }

    public async Task<IReadOnlyList<string>> GetPolishHistoryAsync(
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync("get_polish_history", null, cancellationToken);
        if (!result.TryGetProperty("items", out JsonElement items)
            || items.ValueKind != JsonValueKind.Array)
        {
            throw new InvalidDataException("Python 后端返回了无效的最近上屏内容");
        }
        return items.EnumerateArray()
            .Where(item => item.ValueKind == JsonValueKind.String)
            .Select(item => item.GetString() ?? string.Empty)
            .ToArray();
    }

    public async Task<RegexReplacementRulesState> GetRegexRulesAsync(CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync("get_regex_rules", null, cancellationToken);
        return result.Deserialize<RegexReplacementRulesState>()
            ?? throw new InvalidDataException("Python 后端返回了无效的正则替换规则");
    }

    public async Task SetRegexRulesAsync(
        string stage,
        IReadOnlyList<RegexReplacementRule> rules,
        IReadOnlyList<RegexReplacementRule> expectedRules,
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "set_regex_rules", new { stage, rules, expected_rules = expectedRules }, cancellationToken);
        var confirmed = result.Deserialize<RegexReplacementRulesState>()
            ?? throw new InvalidDataException("Python 后端返回了无效的正则替换规则");
        var savedRules = stage == "asr" ? confirmed.Asr : confirmed.Polish;
        if (!savedRules.SequenceEqual(rules))
        {
            throw new InvalidDataException("正则替换规则保存确认失败");
        }
    }

    public async Task<LearnedRulesResult> GetLearnedRulesAsync(
        int limit,
        int offset,
        string status,
        string review,
        string sort,
        string query,
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "get_learned_rules",
            new { limit, offset, status, review, sort, query },
            cancellationToken);
        return result.Deserialize<LearnedRulesResult>()
            ?? throw new InvalidDataException("Python 后端返回了无效规则列表");
    }

    public Task<JsonElement> CreateLearnedRuleAsync(
        LearnedRuleState rule,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "create_learned_rule",
            new
            {
                preferred_value = rule.PreferredValue,
                avoid_values = rule.AvoidValues,
                keywords = rule.Keywords,
                status = rule.Status,
            },
            cancellationToken);

    public Task<JsonElement> UpdateLearnedRuleAsync(
        LearnedRuleState rule,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "update_learned_rule",
            new
            {
                rule_id = rule.Id,
                preferred_value = rule.PreferredValue,
                avoid_values = rule.AvoidValues,
                keywords = rule.Keywords,
                status = rule.Status,
            },
            cancellationToken);

    public Task<JsonElement> DeleteLearnedRuleAsync(
        int ruleId,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "delete_learned_rule",
            new { rule_id = ruleId },
            cancellationToken);

    public Task<JsonElement> SetLearnedRuleReviewedAsync(
        int ruleId,
        bool reviewed,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "set_learned_rule_reviewed",
            new { rule_id = ruleId, reviewed },
            cancellationToken);

    public Task<JsonElement> SetLearnedRuleEnabledAsync(
        int ruleId,
        bool enabled,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "set_learned_rule_enabled",
            new { rule_id = ruleId, enabled },
            cancellationToken);

    public Task<JsonElement> ClearPersonalizationAsync(
        CancellationToken cancellationToken = default) =>
        SendCommandAsync("clear_personalization", null, cancellationToken);

    public async Task<RuleConflictResult> GetRuleConflictsAsync(
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "get_rule_conflicts", null, cancellationToken);
        return result.Deserialize<RuleConflictResult>()
            ?? throw new InvalidDataException("Python 后端返回了无效规则冲突列表");
    }

    public Task<JsonElement> ResolveRuleConflictAsync(
        int ruleId,
        string action,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "resolve_rule_conflict", new { rule_id = ruleId, action }, cancellationToken);

    public Task<JsonElement> SaveRuleConflictEditsAsync(
        int ruleId,
        LearnedRuleState newRule,
        IReadOnlyList<LearnedRuleState> oldRules,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "save_rule_conflict_edits",
            new
            {
                rule_id = ruleId,
                new_rule = ConflictEditPayload(newRule),
                old_rules = oldRules.Select(ConflictEditPayload).ToArray(),
            },
            cancellationToken);

    private static object ConflictEditPayload(LearnedRuleState rule) => new
    {
        id = rule.Id,
        updated_at = rule.UpdatedAt,
        preferred_value = rule.PreferredValue,
        avoid_values = rule.AvoidValues,
        keywords = rule.Keywords,
    };

    public Task<JsonElement> StartPersonalizationLearningAsync(
        CancellationToken cancellationToken = default) =>
        SendCommandAsync("start_personalization_learning", null, cancellationToken);

    public Task<JsonElement> DiscardPendingCorrectionsAsync(
        CancellationToken cancellationToken = default) =>
        SendCommandAsync("discard_pending_corrections", null, cancellationToken);

    public async Task<TsfDllInspectionResult> InspectTsfDllVersionsAsync(
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "inspect_tsf_dll_versions",
            new { exclude_pid = Environment.ProcessId },
            cancellationToken);
        return result.Deserialize<TsfDllInspectionResult>()
            ?? throw new InvalidDataException("Python 后端返回了无效 TSF DLL 检查结果");
    }

    public async Task<TsfHostRestartResult> RestartOutdatedTsfHostsAsync(
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "restart_outdated_tsf_hosts",
            new { exclude_pid = Environment.ProcessId },
            cancellationToken);
        return result.Deserialize<TsfHostRestartResult>()
            ?? throw new InvalidDataException("Python 后端返回了无效 TSF 宿主重启结果");
    }

    public Task<JsonElement> SetAsrPromptAsync(
        string providerId,
        string text,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync("set_asr_prompt", new { provider_id = providerId, text }, cancellationToken);

    public Task<JsonElement> SetLlmPromptAsync(string text, CancellationToken cancellationToken = default) =>
        SendCommandAsync("set_llm_prompt", new { text }, cancellationToken);

    public Task<JsonElement> SetTranslationPromptAsync(string text, CancellationToken cancellationToken = default) =>
        SendCommandAsync("set_translation_prompt", new { text }, cancellationToken);

    public async Task<string> SetLlmModelAsync(
        string model,
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "set_llm_model",
            new { model },
            cancellationToken);
        if (!result.TryGetProperty("model", out JsonElement confirmed)
            || confirmed.ValueKind != JsonValueKind.String
            || string.IsNullOrWhiteSpace(confirmed.GetString()))
        {
            throw new InvalidDataException("Python 后端返回了无效的润色模型");
        }
        return confirmed.GetString()!;
    }

    public Task<JsonElement> SetContextSettingAsync(
        string name,
        bool enabled,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync("set_context_setting", new { name, enabled }, cancellationToken);

    public Task<JsonElement> SetLexiconAsync(
        string text, string expectedRevision, CancellationToken cancellationToken = default) =>
        SendCommandAsync("set_lexicon", new { text, expected_revision = expectedRevision }, cancellationToken);

    public Task<JsonElement> SetModelModeAsync(
        ModelState model,
        string mode,
        CancellationToken cancellationToken = default) =>
        SendCommandAsync(
            "set_model_mode",
            new { provider_id = model.ProviderId, model_id = model.ModelId, mode },
            cancellationToken);

    public Task<JsonElement> RetryLatestAsync(CancellationToken cancellationToken = default) =>
        SendCommandAsync("retry_latest", null, cancellationToken);

    public async Task<string?> GetLatestAudioPathAsync(CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync("get_latest_audio", null, cancellationToken);
        return result.TryGetProperty("path", out JsonElement path) && path.ValueKind == JsonValueKind.String
            ? path.GetString()
            : null;
    }

    public Task<JsonElement> AbandonCurrentAsync(CancellationToken cancellationToken = default) =>
        SendCommandAsync("abandon_current", null, cancellationToken);

    public async Task<string?> GetLastRequestResultAsync(
        CancellationToken cancellationToken = default)
    {
        JsonElement result = await SendCommandAsync(
            "get_last_request_result",
            null,
            cancellationToken);
        return result.TryGetProperty("text", out JsonElement text)
            && text.ValueKind == JsonValueKind.String
                ? text.GetString()
                : null;
    }

    public Task<JsonElement> ClearHistoryAsync(CancellationToken cancellationToken = default) =>
        SendCommandAsync("clear_history", null, cancellationToken);

    public Task<JsonElement> ReloadProvidersAsync(CancellationToken cancellationToken = default) =>
        SendCommandAsync("reload_providers", null, cancellationToken);

    public async Task RestartAsync(CancellationToken cancellationToken = default)
    {
        if (_manualStop || _disposed) return;
        _manualStop = true;
        try
        {
            _restartFailureCount = 0;
            Task stopping = StopCurrentGenerationAsync(graceful: true, cancellationToken);
            SetConnectionState("正在重启 Python 后端…");
            await stopping;
        }
        finally
        {
            _manualStop = false;
        }
        await StartGenerationAsync(cancellationToken);
    }

    private async Task<JsonElement> SendCommandAsync(
        string command,
        object? arguments,
        CancellationToken cancellationToken,
        string? diagnosticRequestId = null)
    {
        string? feedbackId = command == "toggle_recording" ? diagnosticRequestId : null;
        FeedbackTiming.Log(feedbackId, "command.started");
        Generation? generation = _generation;
        if (generation is null || generation.StopStarted != 0 || generation.Process.HasExited)
        {
            throw new InvalidOperationException("Python 后端尚未运行");
        }
        if (feedbackId is not null && generation.CoreProcess is Process core)
        {
            FeedbackTiming.SampleProcessMemory(feedbackId, "memory.command_started", core);
        }

        string requestId = diagnosticRequestId ?? Guid.NewGuid().ToString("N");
        bool traceTiming = command is "get_configuration" or "get_polish_history";
        Stopwatch timing = Stopwatch.StartNew();
        void LogTiming(string stage)
        {
            Dictionary<string, object?> fields = new()
            {
                ["request_id"] = requestId,
                ["command"] = command,
                ["elapsed_ms"] = timing.Elapsed.TotalMilliseconds,
                ["observed_at_utc"] = DateTimeOffset.UtcNow,
                ["generation_id"] = generation.Id,
                ["pending_count"] = _pending.Count,
            };
            _ = Task.Run(() => WinUiDiagnostics.Log(
                command == "get_configuration" ? DiagnosticLevel.Debug : DiagnosticLevel.Trace,
                $"backend.command_{stage}", "GUI command timing", fields));
        }
        TaskCompletionSource<JsonElement> completion = new(TaskCreationOptions.RunContinuationsAsynchronously);
        if (!_pending.TryAdd(requestId, completion))
        {
            throw new InvalidOperationException("无法登记 GUI 请求");
        }

        using CancellationTokenRegistration registration = cancellationToken.Register(() =>
        {
            if (_pending.TryRemove(requestId, out TaskCompletionSource<JsonElement>? pending))
            {
                pending.TrySetCanceled(cancellationToken);
            }
        });

        Dictionary<string, object?> payload = new()
        {
            ["protocol_version"] = 2,
            ["request_id"] = requestId,
            ["command"] = command,
        };
        if (arguments is not null)
        {
            foreach (System.Reflection.PropertyInfo property in arguments.GetType().GetProperties())
            {
                payload[property.Name] = property.GetValue(arguments);
            }
        }

        string line = CommandMarker + JsonSerializer.Serialize(payload);
        if (traceTiming) LogTiming("started");
        try
        {
            using CancellationTokenSource writeLifetime = CancellationTokenSource.CreateLinkedTokenSource(
                cancellationToken, generation.Token);
            await WriteCommandLineAsync(generation, line, writeLifetime.Token, stage =>
            {
                FeedbackTiming.Log(feedbackId, $"command.{stage}");
                if (traceTiming && (stage is "write_lock_acquired" or "flushed"))
                {
                    LogTiming(stage == "flushed" ? "sent" : stage);
                }
            }).ConfigureAwait(false);
        }
        catch
        {
            _pending.TryRemove(requestId, out _);
            FeedbackTiming.Log(feedbackId, "command.write_failed");
            if (traceTiming) LogTiming("send_failed");
            throw;
        }
        try
        {
            // A manual restart can kill a blocked backend before it acknowledges
            // already flushed commands. Its replacement cannot complete them.
            JsonElement result = await completion.Task.WaitAsync(generation.Token).ConfigureAwait(false);
            FeedbackTiming.Log(feedbackId, "command.acknowledged");
            if (traceTiming) LogTiming("completed");
            return result;
        }
        catch
        {
            _pending.TryRemove(requestId, out _);
            if (traceTiming) LogTiming("failed");
            throw;
        }
    }

    private async Task WriteCommandLineAsync(
        Generation generation,
        string line,
        CancellationToken cancellationToken,
        Action<string>? recordStage = null,
        bool shuttingDown = false)
    {
        await _writeLock.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            if (!IsCurrent(generation) || (!shuttingDown && Volatile.Read(ref generation.StopStarted) != 0))
            {
                throw new IOException("Python backend generation is stopping");
            }
            recordStage?.Invoke("write_lock_acquired");
            // A completed lock wait or stream write can run inline. Keep the
            // entire write/flush pair off the dispatcher even in that case.
            await Task.Run(async () =>
            {
                recordStage?.Invoke("writer_entered");
                StreamWriter input = generation.Process.StandardInput;
                await input.WriteLineAsync(line.AsMemory(), cancellationToken).ConfigureAwait(false);
                recordStage?.Invoke("line_written");
                await input.FlushAsync(cancellationToken).ConfigureAwait(false);
                recordStage?.Invoke("flushed");
            }, cancellationToken).ConfigureAwait(false);
        }
        finally
        {
            _writeLock.Release();
        }
    }

    private async Task ReadOutputAsync(
        Generation generation,
        StreamReader reader,
        CancellationToken cancellationToken)
    {
        try
        {
            while (!cancellationToken.IsCancellationRequested)
            {
                string? line = await reader.ReadLineAsync(cancellationToken).ConfigureAwait(false);
                if (line is null)
                {
                    return;
                }
                if (!IsCurrent(generation) || generation.StopStarted != 0)
                {
                    // Drain the pipe during graceful shutdown without delivering stale frames.
                    continue;
                }
                RouteOutputLine(generation, line);
            }
        }
        catch (OperationCanceledException)
        {
        }
        catch (Exception exception)
        {
            LogException(
                "backend.stdout_reader_failed",
                "读取 Python 输出失败",
                exception,
                new Dictionary<string, object?> { ["generation_id"] = generation.Id });
            throw;
        }
    }

    private async Task ReadErrorAsync(
        Generation generation,
        StreamReader reader,
        CancellationToken cancellationToken)
    {
        try
        {
            while (!cancellationToken.IsCancellationRequested)
            {
                string? line = await reader.ReadLineAsync(cancellationToken).ConfigureAwait(false);
                if (line is null)
                {
                    return;
                }
                if (!IsCurrent(generation))
                {
                    return;
                }
                AddLog(
                    "ERROR",
                    "backend.raw_stderr",
                    Guid.NewGuid().ToString(),
                    AnsiEscape().Replace(line, string.Empty),
                    new Dictionary<string, JsonElement>
                    {
                        ["source"] = JsonSerializer.SerializeToElement("raw_stream"),
                    });
            }
        }
        catch (OperationCanceledException)
        {
        }
    }

    private void RouteOutputLine(Generation generation, string line)
    {
        if (!line.StartsWith(EventMarker, StringComparison.Ordinal))
        {
            AddLog(
                "WARNING",
                "backend.raw_stdout",
                Guid.NewGuid().ToString(),
                AnsiEscape().Replace(line, string.Empty),
                new Dictionary<string, JsonElement>
                {
                    ["source"] = JsonSerializer.SerializeToElement("raw_stream"),
                });
            return;
        }

        try
        {
            using JsonDocument document = JsonDocument.Parse(line[EventMarker.Length..]);
            JsonElement root = document.RootElement;
            string eventName = root.TryGetProperty("type", out JsonElement eventElement)
                ? eventElement.GetString() ?? string.Empty
                : string.Empty;
            switch (eventName)
            {
                case "protocol_hello":
                    int protocolVersion = root.TryGetProperty("protocol_version", out JsonElement versionElement)
                        && versionElement.TryGetInt32(out int parsedVersion)
                            ? parsedVersion
                            : 0;
                    if (protocolVersion != 2)
                    {
                        throw new InvalidDataException(
                            $"不支持的 Python 后端协议版本 {protocolVersion}；需要版本 2");
                    }
                    generation.TranslationShortcutEnabled =
                        root.TryGetProperty("translation_shortcut_enabled", out JsonElement translationEnabled)
                        && translationEnabled.ValueKind == JsonValueKind.True;
                    CaptureCoreProcess(generation, root);
                    if (generation.CoreProcess is Process core)
                    {
                        WinUiDiagnostics.Log(DiagnosticLevel.Debug, "backend.core_process_identified",
                            "Resolved the Python core PID", new Dictionary<string, object?>
                            {
                                ["generation_id"] = generation.Id,
                                ["core_process_id"] = core.Id,
                                ["launched_process_id"] = generation.Process.Id,
                            });
                    }
                    Volatile.Write(ref generation.HelloUtcTicks, DateTimeOffset.UtcNow.UtcTicks);
                    SetConnectionState("已连接");
                    AddLog(
                        "DEBUG",
                        "backend.protocol_connected",
                        Guid.NewGuid().ToString(),
                        "Python 后端协议 v2 已连接");
                    break;
                case "log_event":
                    RouteLogEvent(root);
                    break;
                case "logging_session":
                    LoggingSessionEvent? loggingSession = root.Deserialize<LoggingSessionEvent>();
                    if (loggingSession is not null && ValidateCoreLoggingSession(loggingSession))
                    {
                        CurrentCoreLoggingSession = loggingSession;
                    }
                    else
                    {
                        AddLog(
                            "ERROR",
                            "protocol.logging_session_invalid",
                            Guid.NewGuid().ToString(),
                            "Python 后端报告了无效日志 session");
                    }
                    break;
                case "logging_health":
                    LoggingHealthEvent? loggingHealth = root.Deserialize<LoggingHealthEvent>();
                    if (loggingHealth is not null)
                    {
                        LoggingHealthChanged?.Invoke(this, loggingHealth);
                    }
                    break;
                case "service_health":
                    ServiceHealthEvent? serviceHealth = root.Deserialize<ServiceHealthEvent>();
                    if (serviceHealth is not null)
                    {
                        ServiceHealthChanged?.Invoke(this, serviceHealth);
                    }
                    break;
                case "transcription_failure":
                    TranscriptionFailureEvent? failureEvent = root.Deserialize<TranscriptionFailureEvent>();
                    if (failureEvent is not null)
                    {
                        TranscriptionFailed?.Invoke(this, failureEvent);
                        AddLog(
                            "ERROR",
                            "transcription.request_failed",
                            failureEvent.EventId,
                            $"{failureEvent.SafeMessage}（事件 {failureEvent.EventId}）");
                    }
                    break;
                case "service_snapshot":
                    if (root.TryGetProperty("snapshot", out JsonElement snapshotElement))
                    {
                        ServiceSnapshot? snapshot = snapshotElement.Deserialize<ServiceSnapshot>();
                        if (snapshot is not null)
                        {
                            generation.LastSnapshotError = null;
                            generation.InputDevices = snapshot.InputDevices;
                            generation.Snapshot = snapshot;
                            SnapshotReceived?.Invoke(this, snapshot);
                            SetConnectionState("运行中");
                        }
                    }
                    break;
                case "service_snapshot_error":
                    string summary = GuiProtocolV2.SnapshotError(root);
                    if (generation.LastSnapshotError != summary)
                    {
                        generation.LastSnapshotError = summary;
                        ReportLocalLog(summary, "WARNING", "backend.snapshot_failed");
                    }
                    break;
                case "command_result":
                    CompleteCommand(root);
                    break;
                case "status_overlay":
                    StatusOverlayEvent? overlayEvent = root.Deserialize<StatusOverlayEvent>();
                    if (overlayEvent is not null)
                    {
                        overlayEvent.GenerationId = generation.Id;
                        if (overlayEvent.FeedbackId is not null)
                        {
                            FeedbackTiming.LogReceived(
                                overlayEvent.FeedbackId,
                                overlayEvent.State == "listening" ? "overlay.capture_ready_received" : "overlay.received",
                                overlayEvent.EmittedAt);
                        }
                        StatusOverlayReceived?.Invoke(this, overlayEvent);
                    }
                    break;
                case "audio_cue":
                    AudioCueEvent? audioCueEvent = root.Deserialize<AudioCueEvent>();
                    if (audioCueEvent is not null)
                    {
                        FeedbackTiming.LogReceived(
                            audioCueEvent.FeedbackId, "audio.received", audioCueEvent.EmittedAt);
                        AudioCueReceived?.Invoke(this, audioCueEvent);
                    }
                    break;
                case "daily_input_count":
                    if (root.TryGetProperty("count", out JsonElement countElement)
                        && countElement.TryGetInt32(out int count))
                    {
                        DailyInputCountChanged?.Invoke(this, Math.Max(0, count));
                    }
                    break;
                case "context_toggle":
                    ContextSettingChangedEvent? contextEvent = root.Deserialize<ContextSettingChangedEvent>();
                    if (contextEvent is not null)
                    {
                        ContextSettingChanged?.Invoke(this, contextEvent);
                    }
                    break;
                default:
                    throw new InvalidDataException(
                        string.IsNullOrWhiteSpace(eventName)
                            ? "Python 后端协议 frame 缺少 type"
                            : $"Python 后端发送了未知 frame type：{eventName}");
            }
        }
        catch (Exception exception) when (exception is JsonException or InvalidDataException)
        {
            LogException(
                "protocol.event_invalid",
                "Python 后端协议事件无效",
                exception,
                new Dictionary<string, object?> { ["generation_id"] = generation.Id });
            if (exception is InvalidDataException)
            {
                _ = GenerationFailedAsync(generation, "protocol rejected", exception);
            }
        }
    }

    private static void CaptureCoreProcess(Generation generation, JsonElement hello)
    {
        if (generation.CoreProcess is not null
            || !hello.TryGetProperty("process_id", out JsonElement processId)
            || processId.ValueKind != JsonValueKind.Number
            || !processId.TryGetInt32(out int pid)
            || pid <= 0)
        {
            return;
        }

        Process? core = null;
        try
        {
            // A venv launcher can spawn the actual Python process as a child.
            if (pid == generation.Process.Id)
            {
                generation.CoreProcess = generation.Process;
                return;
            }
            core = Process.GetProcessById(pid);
            _ = core.SafeHandle;
            generation.CoreProcess = core;
        }
        catch (Exception exception) when (exception is ArgumentException or InvalidOperationException or Win32Exception)
        {
            core?.Dispose();
            Debug.WriteLine($"Unable to resolve Python core PID {pid}: {exception.Message}");
        }
    }

    private void RouteLogEvent(JsonElement root)
    {
        ParsedGuiLogEvent parsed = GuiProtocolV2.ParseLogEvent(root);
        AddLog(
            parsed.Level,
            parsed.Event,
            parsed.EventId,
            parsed.Message,
            parsed.Fields,
            parsed.Timestamp);
    }

    private void CompleteCommand(JsonElement root)
    {
        if (!root.TryGetProperty("request_id", out JsonElement requestElement))
        {
            return;
        }
        string? requestId = requestElement.GetString();
        if (root.TryGetProperty("command", out JsonElement commandElement)
            && commandElement.GetString() is "get_configuration" or "get_polish_history")
        {
            WinUiDiagnostics.Log(
                commandElement.GetString() == "get_configuration" ? DiagnosticLevel.Debug : DiagnosticLevel.Trace,
                "backend.command_result_received",
                "GUI command result received",
                fields: new Dictionary<string, object?>
                {
                    ["request_id"] = requestId,
                    ["command"] = commandElement.GetString(),
                    ["pending_count"] = _pending.Count,
                });
        }
        if (requestId is null || !_pending.TryRemove(requestId, out TaskCompletionSource<JsonElement>? completion))
        {
            return;
        }

        bool ok = root.TryGetProperty("ok", out JsonElement okElement) && okElement.GetBoolean();
        if (ok)
        {
            JsonElement result = root.TryGetProperty("result", out JsonElement resultElement)
                ? resultElement.Clone()
                : default;
            completion.TrySetResult(result);
            return;
        }

        string message = "Python 后端拒绝了请求";
        if (root.TryGetProperty("error", out JsonElement errorElement))
        {
            if (errorElement.TryGetProperty("message", out JsonElement messageElement))
            {
                message = messageElement.GetString() ?? message;
            }
            if (errorElement.TryGetProperty("type", out JsonElement typeElement)
                && typeElement.GetString() == "RegexRulesConflictError")
            {
                completion.TrySetException(new RegexRulesConflictException(message));
                return;
            }
        }
        completion.TrySetException(new InvalidOperationException(message));
    }

    private void AddLog(
        string level,
        string eventName,
        string eventId,
        string text,
        IReadOnlyDictionary<string, JsonElement>? fields = null,
        DateTimeOffset? timestamp = null)
    {
        // This is the only GUI log ingress. Apply the local threshold even for
        // backend frames: local diagnostics and in-flight frames cannot rely
        // on the Python stdout filter. File diagnostics are written separately.
        if (string.IsNullOrWhiteSpace(text) || !IsGuiLogEnabled(level))
        {
            return;
        }
        LogEntry entry = new(
            timestamp ?? DateTimeOffset.Now,
            level,
            eventName,
            eventId,
            text.TrimEnd(),
            fields);
        _logs.Enqueue(entry);
        while (_logs.Count > MaxBufferedLogs)
        {
            _logs.TryDequeue(out _);
        }
        LogReceived?.Invoke(this, entry);
    }

    private string LogException(
        string eventName,
        string safeMessage,
        Exception exception,
        IReadOnlyDictionary<string, object?>? fields = null,
        string level = "ERROR")
    {
        DiagnosticLevel diagnosticLevel = level.ToUpperInvariant() switch
        {
            "TRACE" => DiagnosticLevel.Trace,
            "DEBUG" => DiagnosticLevel.Debug,
            "INFO" => DiagnosticLevel.Info,
            "WARNING" => DiagnosticLevel.Warning,
            "CRITICAL" => DiagnosticLevel.Critical,
            _ => DiagnosticLevel.Error,
        };
        DiagnosticRecord record;
        try
        {
            record = WinUiDiagnostics.Log(
                diagnosticLevel,
                eventName,
                safeMessage,
                fields,
                exception,
                typeof(PythonServiceClient).FullName ?? nameof(PythonServiceClient));
        }
        catch
        {
            string fallbackEventId = Guid.NewGuid().ToString();
            AddLog(level, eventName, fallbackEventId, safeMessage);
            return fallbackEventId;
        }
        AddLog(level, eventName, record.EventId, $"{safeMessage}（事件 {record.EventId}）");
        return record.EventId;
    }

    private bool ValidateCoreLoggingSession(LoggingSessionEvent loggingSession)
    {
        if (loggingSession.ProtocolVersion != 2
            || string.IsNullOrWhiteSpace(loggingSession.RunId)
            || string.IsNullOrWhiteSpace(loggingSession.SessionDirectory)
            || !Path.IsPathFullyQualified(loggingSession.SessionDirectory))
        {
            return false;
        }
        string? root = RepositoryLocator.FindRoot();
        _ = root;
        string expectedRoot = Environment.GetEnvironmentVariable("CAPSWRITER_LOG_DIR") is string configured
            && Path.IsPathFullyQualified(configured)
                ? Path.GetFullPath(configured)
                : Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    "CapsWriter-Offline",
                    "Logs");
        string sessionDirectory = Path.GetFullPath(loggingSession.SessionDirectory);
        string prefix = Path.GetFullPath(expectedRoot) + Path.DirectorySeparatorChar;
        return sessionDirectory.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)
            && Directory.Exists(sessionDirectory)
            && Path.GetFileName(sessionDirectory).Contains($"_r{loggingSession.RunId}", StringComparison.OrdinalIgnoreCase);
    }

    private void SetConnectionState(string state)
    {
        if (string.Equals(Interlocked.Exchange(ref _connectionState, state), state, StringComparison.Ordinal))
        {
            return;
        }

        ConnectionStateChanged?.Invoke(this, state);
    }

    private void FailPending(Exception exception)
    {
        foreach ((string requestId, TaskCompletionSource<JsonElement> completion) in _pending)
        {
            if (_pending.TryRemove(requestId, out _))
            {
                completion.TrySetException(exception);
            }
        }
    }

    private static string ReadLogLevel(JsonElement result)
    {
        if (!result.TryGetProperty("level", out JsonElement levelElement)
            || levelElement.ValueKind != JsonValueKind.String)
        {
            throw new InvalidDataException("Python 后端返回了无效日志等级");
        }
        return NormalizeLogLevel(levelElement.GetString());
    }

    private static string ReadNamedLogLevel(JsonElement result, string propertyName)
    {
        if (!result.TryGetProperty(propertyName, out JsonElement levelElement)
            || levelElement.ValueKind != JsonValueKind.String)
        {
            throw new InvalidDataException($"Python 后端返回了无效日志等级字段：{propertyName}");
        }
        return NormalizeLogLevel(levelElement.GetString());
    }

    private static string NormalizeLogLevel(string? level)
    {
        string normalized = (level ?? string.Empty).Trim().ToUpperInvariant();
        if (!SupportedLogLevels.Contains(normalized))
        {
            throw new ArgumentOutOfRangeException(nameof(level), level, "不支持的日志等级");
        }
        return normalized;
    }

    private static string LoadPreferredLogLevel(string settingKey)
    {
        try
        {
            object? value = ApplicationData.Current.LocalSettings.Values[settingKey]
                ?? ApplicationData.Current.LocalSettings.Values[LegacyLogLevelSettingKey];
            return value is string level && SupportedLogLevels.Contains(level)
                ? level
                : "INFO";
        }
        catch
        {
            return "INFO";
        }
    }

    private static void SavePreferredLogLevel(string settingKey, string level)
    {
        try
        {
            ApplicationData.Current.LocalSettings.Values[settingKey] = level;
        }
        catch
        {
            // The runtime level already changed; persistence is best effort.
        }
    }

    private async Task ObserveExitAsync(Generation generation, CancellationToken cancellationToken)
    {
        await generation.Process.WaitForExitAsync(cancellationToken);
    }

    private async Task ObserveGenerationAsync(Generation generation)
    {
        try
        {
            Task completed = await Task.WhenAny(
                generation.StandardOutputTask!,
                generation.StandardErrorTask!,
                generation.ExitTask!);
            await completed;
            if (!generation.Lifetime.IsCancellationRequested && IsCurrent(generation))
            {
                int? exitCode = generation.Process.HasExited ? generation.Process.ExitCode : null;
                await GenerationFailedAsync(
                    generation,
                    exitCode is null ? "owner channel ended" : $"process exited ({exitCode})",
                    null);
            }
        }
        catch (OperationCanceledException) when (generation.Lifetime.IsCancellationRequested)
        {
        }
        catch (Exception exception)
        {
            await GenerationFailedAsync(generation, "generation owner failed", exception);
        }
    }

    private async Task GenerationFailedAsync(Generation generation, string reason, Exception? exception)
    {
        if (Interlocked.Exchange(ref generation.FailureHandled, 1) != 0
            || !IsCurrent(generation)
            || _manualStop
            || _disposed)
        {
            return;
        }
        long helloUtcTicks = Volatile.Read(ref generation.HelloUtcTicks);
        if (helloUtcTicks != 0
            && DateTimeOffset.UtcNow.UtcTicks - helloUtcTicks >= TimeSpan.FromMinutes(10).Ticks)
        {
            _restartFailureCount = 0;
        }
        _restartFailureCount++;
        SetConnectionState($"Python 后端连接中断：{reason}");
        IOException failure = new($"Python backend generation {generation.Id} failed: {reason}", exception);
        FailPending(failure);
        if (exception is not null)
        {
            LogException(
                "backend.generation_failed",
                "Python 后端连接中断",
                exception,
                new Dictionary<string, object?>
                {
                    ["generation_id"] = generation.Id,
                    ["reason"] = reason,
                });
        }
        else
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Error,
                "backend.generation_failed",
                "Python backend generation ended unexpectedly",
                new Dictionary<string, object?>
                {
                    ["generation_id"] = generation.Id,
                    ["reason"] = reason,
                });
        }
        await StopGenerationAsync(generation, graceful: false, CancellationToken.None);
        ScheduleRestart(generation.Id);
    }

    private void HandleStartupFailure(string message, Exception? exception)
    {
        SetConnectionState(message);
        _restartFailureCount++;
        if (exception is not null)
        {
            LogException("backend.start_failed", message, exception);
        }
        else
        {
            WinUiDiagnostics.Log(DiagnosticLevel.Error, "backend.start_failed", message);
        }
        ScheduleRestart(_nextGenerationId);
    }

    private void ScheduleRestart(long failedGenerationId)
    {
        if (_disposed || _manualStop || _shutdown.IsCancellationRequested)
        {
            return;
        }
        TimeSpan delay = RestartDelay(_restartFailureCount);
        if (_pendingRestart is { IsCompleted: false })
        {
            return;
        }
        _pendingRestart = RestartAfterDelayAsync(failedGenerationId, delay);
    }

    private async Task RestartAfterDelayAsync(long failedGenerationId, TimeSpan delay)
    {
        try
        {
            TimeSpan nextDelay = delay;
            while (!_disposed && !_manualStop && !_shutdown.IsCancellationRequested)
            {
                SetConnectionState($"将在 {nextDelay.TotalSeconds:0} 秒后重启 Python 后端…");
                await Task.Delay(nextDelay, _shutdown.Token);
                if (_disposed || _manualStop || (_generation?.Id ?? failedGenerationId) > failedGenerationId)
                {
                    return;
                }
                await StartGenerationAsync(_shutdown.Token);
                if (IsRunning)
                {
                    return;
                }
                nextDelay = RestartDelay(_restartFailureCount);
            }
        }
        catch (OperationCanceledException) when (_shutdown.IsCancellationRequested)
        {
        }
        catch (Exception exception)
        {
            LogException("backend.restart_failed", "重启 Python 后端失败", exception);
        }
    }

    internal static TimeSpan RestartDelay(int failureCount) =>
        BackendRestartPolicy.DelayForFailure(failureCount);

    private bool IsCurrent(Generation generation) => ReferenceEquals(_generation, generation);

    private async Task StopCurrentGenerationAsync(bool graceful, CancellationToken cancellationToken)
    {
        Generation? generation = _generation;
        if (generation is null)
        {
            return;
        }
        await StopGenerationAsync(generation, graceful, cancellationToken);
    }

    private async Task StopGenerationAsync(
        Generation generation,
        bool graceful,
        CancellationToken cancellationToken)
    {
        if (Interlocked.Exchange(ref generation.StopStarted, 1) != 0)
        {
            await generation.Stopped.Task;
            return;
        }
        try
        {
            if (IsCurrent(generation))
            {
                generation.Snapshot = null;
                generation.InputDevices = null;
                BackendStopped?.Invoke(this, generation.Id);
            }
            await FinishStopAsync(generation, graceful, cancellationToken);
        }
        finally
        {
            generation.Stopped.TrySetResult();
        }
    }

    private async Task FinishStopAsync(
        Generation generation, bool graceful, CancellationToken cancellationToken)
    {
        if (graceful && !generation.Process.HasExited)
        {
            try
            {
                string shutdown = CommandMarker + JsonSerializer.Serialize(new
                {
                    protocol_version = 2,
                    request_id = Guid.NewGuid().ToString("N"),
                    command = "shutdown",
                });
                using CancellationTokenSource deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                deadline.CancelAfter(TimeSpan.FromSeconds(3));
                await WriteCommandLineAsync(generation, shutdown, deadline.Token, shuttingDown: true);
                await generation.Process.WaitForExitAsync(deadline.Token);
            }
            catch (Exception exception) when (exception is IOException or InvalidOperationException or OperationCanceledException)
            {
                WinUiDiagnostics.Log(
                    DiagnosticLevel.Warning,
                    "backend.graceful_shutdown_failed",
                    "Python backend did not stop gracefully",
                    new Dictionary<string, object?> { ["generation_id"] = generation.Id },
                    exception);
            }
        }
        generation.Lifetime.Cancel();
        if (!generation.Process.HasExited)
        {
            try
            {
                generation.Process.Kill(entireProcessTree: true);
                await generation.Process.WaitForExitAsync(CancellationToken.None);
            }
            catch (InvalidOperationException)
            {
            }
        }
        try
        {
            // Complete both reader loops before disposing their streams or
            // letting stale frames update the next generation's UI state.
            await Task.WhenAll(
                generation.StandardOutputTask ?? Task.CompletedTask,
                generation.StandardErrorTask ?? Task.CompletedTask)
                .WaitAsync(TimeSpan.FromSeconds(1));
        }
        catch (TimeoutException)
        {
            // An orphaned descendant can keep a redirected pipe open.
        }
        catch (Exception)
        {
            // Reader failures are already reported by their respective loops.
        }
        if (IsCurrent(generation))
        {
            _generation = null;
            CurrentCoreLoggingSession = null;
        }
        if (generation.CoreProcess is Process core && !ReferenceEquals(core, generation.Process))
        {
            core.Dispose();
        }
        generation.Process.Dispose();
        generation.Lifetime.Dispose();
    }

    public async ValueTask DisposeAsync()
    {
        if (_disposed)
        {
            return;
        }
        _disposed = true;
        _manualStop = true;
        if (WinUiDiagnostics.Session is { } diagnosticsSession)
        {
            diagnosticsSession.HealthChanged -= Diagnostics_HealthChanged;
        }
        _shutdown.Cancel();
        await StopCurrentGenerationAsync(graceful: true, CancellationToken.None);
        if (_pendingRestart is not null)
        {
            try
            {
                await _pendingRestart;
            }
            catch (OperationCanceledException)
            {
            }
        }
        FailPending(new ObjectDisposedException(nameof(PythonServiceClient)));
        _writeLock.Dispose();
        _ownerLock.Dispose();
        _shutdown.Dispose();
    }

    private sealed class Generation(
        long id,
        Process process,
        CancellationTokenSource lifetime)
    {
        public long Id { get; } = id;
        public Process Process { get; } = process;
        public volatile Process? CoreProcess;
        public CancellationTokenSource Lifetime { get; } = lifetime;
        public CancellationToken Token { get; } = lifetime.Token;
        public Task? StandardOutputTask { get; set; }
        public Task? StandardErrorTask { get; set; }
        public Task? ExitTask { get; set; }
        public Task? OwnerTask { get; set; }
        public TaskCompletionSource Stopped { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public long HelloUtcTicks;
        public volatile IReadOnlyList<InputDeviceState>? InputDevices;
        public volatile ServiceSnapshot? Snapshot;
        public string? LastSnapshotError;
        public volatile bool TranslationShortcutEnabled;
        public int FailureHandled;
        public int StopStarted;
    }

    [GeneratedRegex("\\u001B\\[[0-?]*[ -/]*[@-~]")]
    private static partial Regex AnsiEscape();
}
