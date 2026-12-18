using System.Text.Json.Serialization;
using System.Text.Json;
using CapsWriter.Diagnostics;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;
using Windows.UI.ViewManagement;

namespace CapsWriter_WinUI.Models;

public sealed class ServiceSnapshot
{
    [JsonPropertyName("protocol_version")]
    public int ProtocolVersion { get; init; }

    [JsonPropertyName("service")]
    public ServiceState Service { get; init; } = new();

    [JsonPropertyName("active_model")]
    public ModelState? ActiveModel { get; init; }

    [JsonPropertyName("models")]
    public List<ModelState> Models { get; init; } = [];

    [JsonPropertyName("input_devices")]
    public List<InputDeviceState> InputDevices { get; init; } = [];

    [JsonPropertyName("active_input_device_name")]
    public string ActiveInputDeviceName { get; init; } = string.Empty;

    [JsonPropertyName("daily_input_count")]
    public int DailyInputCount { get; init; }

    [JsonPropertyName("daily_audio_duration_seconds")]
    public double? DailyAudioDurationSeconds { get; init; }

    [JsonPropertyName("daily_submitted_audio_duration_seconds")]
    public double? DailySubmittedAudioDurationSeconds { get; init; }

    [JsonPropertyName("daily_input_density")]
    public double? DailyInputDensity { get; init; }

    [JsonPropertyName("latest_audio_levels")]
    public AudioLevelState LatestAudioLevels { get; init; } = new();

    [JsonPropertyName("latest_request_metrics")]
    public RequestMetricsState LatestRequestMetrics { get; init; } = new();

    [JsonPropertyName("session_constraint")]
    public string SessionConstraint { get; init; } = string.Empty;

    [JsonPropertyName("reflection")]
    public ReflectionState Reflection { get; init; } = new();

    [JsonPropertyName("tsf")]
    public TsfState Tsf { get; init; } = new();
}

public sealed class AudioLevelState
{
    [JsonPropertyName("average_dbfs")]
    public double? AverageDbfs { get; init; }

    [JsonPropertyName("peak_dbfs")]
    public double? PeakDbfs { get; init; }
}

public sealed class RequestMetricsState
{
    [JsonPropertyName("transcription_speed_ratio")]
    public double? TranscriptionSpeedRatio { get; init; }

    [JsonPropertyName("transcription_ttft_ms")]
    public double? TranscriptionTtftMs { get; init; }

    [JsonPropertyName("polish_elapsed_ms")]
    public double? PolishElapsedMs { get; init; }

    [JsonPropertyName("polish_ttft_ms")]
    public double? PolishTtftMs { get; init; }
}

public sealed class ServiceState
{
    [JsonPropertyName("process_id")]
    public int ProcessId { get; init; }

    [JsonPropertyName("recording")]
    public bool Recording { get; init; }

    [JsonPropertyName("transcribing")]
    public bool Transcribing { get; init; }

    [JsonPropertyName("active_task_id")]
    public string? ActiveTaskId { get; init; }
}

public sealed class AudioCueEvent
{
    [JsonPropertyName("volume")]
    public int Volume { get; init; } = 100;

    [JsonPropertyName("cue")]
    public string Cue { get; init; } = string.Empty;

    [JsonPropertyName("feedback_id")]
    public string? FeedbackId { get; init; }

    [JsonPropertyName("emitted_at")]
    public double? EmittedAt { get; init; }
}

public sealed class ModelState
{
    [JsonPropertyName("provider_id")]
    public string ProviderId { get; set; } = string.Empty;

    [JsonPropertyName("model_id")]
    public string ModelId { get; set; } = string.Empty;

    [JsonPropertyName("provider_name")]
    public string ProviderName { get; set; } = string.Empty;

    [JsonPropertyName("model_name")]
    public string ModelName { get; set; } = string.Empty;

    [JsonPropertyName("label")]
    public string Label { get; set; } = string.Empty;

    [JsonPropertyName("input_mode")]
    public string InputMode { get; set; } = string.Empty;

    [JsonPropertyName("input_modes")]
    public List<string> InputModes { get; set; } = [];

    [JsonPropertyName("final_redecode")]
    public bool? FinalRedecode { get; set; }

    [JsonPropertyName("active")]
    public bool Active { get; set; }

    public string Key => $"{ProviderId}/{ModelId}";
}

public sealed class ReflectionState
{
    [JsonPropertyName("enabled")]
    public bool Enabled { get; init; }

    [JsonPropertyName("phase")]
    public string Phase { get; init; } = "starting";

    [JsonPropertyName("active_event_count")]
    public int ActiveEventCount { get; init; }

    [JsonPropertyName("last_started_at")]
    public double? LastStartedAt { get; init; }

    [JsonPropertyName("last_completed_at")]
    public double? LastCompletedAt { get; init; }

    [JsonPropertyName("last_outcome")]
    public string? LastOutcome { get; init; }

    [JsonPropertyName("last_error_type")]
    public string? LastErrorType { get; init; }

    [JsonPropertyName("storage")]
    public ReflectionStorageState? Storage { get; init; }
}

public sealed class ReflectionStorageState
{
    [JsonPropertyName("corrections")]
    public ReflectionCorrectionCounts Corrections { get; init; } = new();

    [JsonPropertyName("rules")]
    public Dictionary<string, int> Rules { get; init; } = [];

    [JsonPropertyName("latest_run")]
    public ReflectionRunState? LatestRun { get; init; }
}

public sealed class ReflectionCorrectionCounts
{
    [JsonPropertyName("total")]
    public int Total { get; init; }

    [JsonPropertyName("pending")]
    public int Pending { get; init; }

    [JsonPropertyName("due")]
    public int Due { get; init; }

    [JsonPropertyName("leased")]
    public int Leased { get; init; }
}

public sealed class ReflectionRunState
{
    [JsonPropertyName("started_at")]
    public double StartedAt { get; init; }

    [JsonPropertyName("completed_at")]
    public double? CompletedAt { get; init; }

    [JsonPropertyName("provider")]
    public string Provider { get; init; } = string.Empty;

    [JsonPropertyName("model")]
    public string Model { get; init; } = string.Empty;

    [JsonPropertyName("event_count")]
    public int EventCount { get; init; }

    [JsonPropertyName("outcome")]
    public string Outcome { get; init; } = string.Empty;

    [JsonPropertyName("error_type")]
    public string? ErrorType { get; init; }
}

public sealed class LearnedRulesResult
{
    [JsonPropertyName("total")]
    public int Total { get; init; }

    [JsonPropertyName("filtered_total")]
    public int FilteredTotal { get; init; }

    [JsonPropertyName("items")]
    public List<LearnedRuleState> Items { get; init; } = [];
}

public sealed class LearnedRuleState
{
    [JsonPropertyName("id")]
    public int Id { get; set; }

    [JsonPropertyName("preferred_value")]
    public string PreferredValue { get; set; } = string.Empty;

    [JsonPropertyName("avoid_values")]
    public List<string> AvoidValues { get; set; } = [];

    [JsonPropertyName("keywords")]
    public List<string> Keywords { get; set; } = [];

    [JsonPropertyName("status")]
    public string Status { get; set; } = string.Empty;

    [JsonPropertyName("user_reviewed")]
    public bool UserReviewed { get; set; }

    [JsonPropertyName("evidence_count")]
    public int EvidenceCount { get; set; }

    [JsonPropertyName("created_at")]
    public double CreatedAt { get; set; }

    [JsonPropertyName("updated_at")]
    public double UpdatedAt { get; set; }

    [JsonPropertyName("last_matched_at")]
    public double? LastMatchedAt { get; set; }

    [JsonPropertyName("match_count")]
    public int MatchCount { get; set; }

    public string StatusToggleLabel => Status switch
    {
        "active" => "已启用，点击停用",
        "disabled" => "已停用，点击启用",
        "pending_conflict" => "待解决冲突，点击处理",
        "superseded" => "已替代，点击启用并处理冲突",
        _ => Status,
    };

    public Visibility ActiveIconVisibility => Status == "active"
        ? Visibility.Visible : Visibility.Collapsed;
    public Visibility InactiveIconVisibility => Status == "active"
        ? Visibility.Collapsed : Visibility.Visible;

    public string ReviewToggleLabel => UserReviewed
        ? "用户已审核，点击标记为未审核"
        : "用户未审核，点击标记为已审核";
    public Visibility ReviewedIconVisibility => UserReviewed ? Visibility.Visible : Visibility.Collapsed;
    public Visibility UnreviewedIconVisibility => UserReviewed ? Visibility.Collapsed : Visibility.Visible;
    public string AvoidSummary => $"避免：{string.Join("、", AvoidValues)}";
    public string KeywordSummary => $"关键词：{string.Join("、", Keywords)}";
    public Visibility AvoidVisibility => AvoidValues.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
    public Visibility KeywordVisibility => Keywords.Count > 0 ? Visibility.Visible : Visibility.Collapsed;
    public string Metadata => $"证据 {EvidenceCount} 条 · 使用 {MatchCount} 次 · 更新 {FormatTimestamp(UpdatedAt)}";

    private static string FormatTimestamp(double timestamp)
    {
        if (timestamp <= 0)
        {
            return "—";
        }
        return DateTimeOffset
            .FromUnixTimeMilliseconds((long)(timestamp * 1000))
            .ToLocalTime()
            .ToString("yyyy-MM-dd HH:mm");
    }
}

public sealed class RuleConflictResult
{
    [JsonPropertyName("items")]
    public List<RuleConflictState> Items { get; init; } = [];
}

public sealed class RuleConflictState
{
    [JsonPropertyName("reasons")]
    public List<string> Reasons { get; init; } = [];

    [JsonPropertyName("new_rule")]
    public LearnedRuleState NewRule { get; init; } = new();

    [JsonPropertyName("old_rules")]
    public List<LearnedRuleState> OldRules { get; init; } = [];
}

public sealed class TsfState
{
    [JsonPropertyName("enabled")]
    public bool Enabled { get; init; }

    [JsonPropertyName("server_running")]
    public bool ServerRunning { get; init; }

    [JsonPropertyName("client_count")]
    public int ClientCount { get; init; }

    [JsonPropertyName("clients")]
    public List<TsfClientState> Clients { get; init; } = [];

    [JsonPropertyName("startup_error")]
    public string? StartupError { get; init; }

    [JsonPropertyName("composition")]
    public TsfCompositionState Composition { get; init; } = new();
}

public sealed class TsfClientState
{
    [JsonPropertyName("process_id")]
    public int ProcessId { get; init; }

    [JsonPropertyName("process_name")]
    public string ProcessName { get; init; } = "unknown";
}

public sealed class TsfCompositionState
{
    [JsonPropertyName("active")]
    public bool Active { get; init; }

    [JsonPropertyName("session_id")]
    public string? SessionId { get; init; }

    [JsonPropertyName("revision")]
    public int Revision { get; init; }

    [JsonPropertyName("captured")]
    public bool Captured { get; init; }

    [JsonPropertyName("style")]
    public string? Style { get; init; }

    [JsonPropertyName("host_process_id")]
    public int HostProcessId { get; init; }

    [JsonPropertyName("host_process_name")]
    public string? HostProcessName { get; init; }

    [JsonPropertyName("processor")]
    public string? Processor { get; init; }

    [JsonPropertyName("defer_final")]
    public bool DeferFinal { get; init; }
}

public sealed class TsfDllInspectionResult
{
    [JsonPropertyName("latest")]
    public TsfDllDeploymentState Latest { get; init; } = new();

    [JsonPropertyName("hosts")]
    public List<TsfLoadedDllState> Hosts { get; init; } = [];

    [JsonPropertyName("warnings")]
    public List<string> Warnings { get; init; } = [];

    [JsonPropertyName("latest_count")]
    public int LatestCount { get; init; }

    [JsonPropertyName("old_count")]
    public int OldCount { get; init; }

    [JsonPropertyName("restartable_old_count")]
    public int RestartableOldCount { get; init; }

    [JsonPropertyName("unknown_count")]
    public int UnknownCount { get; init; }
}

public sealed class TsfDllDeploymentState
{
    [JsonPropertyName("version")]
    public string Version { get; init; } = string.Empty;
}

public sealed class TsfHostRestartResult
{
    [JsonPropertyName("terminated")]
    public List<string> Terminated { get; init; } = [];

    [JsonPropertyName("relaunched")]
    public List<string> Relaunched { get; init; } = [];

    [JsonPropertyName("failed")]
    public List<string> Failed { get; init; } = [];

    [JsonPropertyName("warnings")]
    public List<string> Warnings { get; init; } = [];
}

public sealed class TsfLoadedDllState
{
    [JsonPropertyName("process_name")]
    public string ProcessName { get; set; } = string.Empty;

    [JsonPropertyName("status")]
    public string Status { get; set; } = "unknown";

    public string StatusLabel => Status switch
    {
        "latest" => "最新",
        "old" => "过时",
        _ => "无法验证",
    };
    public int StatusOrder => Status switch
    {
        "old" => 0,
        "unknown" => 1,
        _ => 2,
    };
    public Brush StatusForeground => new SolidColorBrush(Status switch
    {
        "latest" => Windows.UI.Color.FromArgb(255, 16, 124, 16),
        "old" => Windows.UI.Color.FromArgb(255, 196, 43, 28),
        _ => Windows.UI.Color.FromArgb(255, 157, 93, 0),
    });
    public Brush StatusBackground => new SolidColorBrush(Status switch
    {
        "latest" => Windows.UI.Color.FromArgb(28, 16, 124, 16),
        "old" => Windows.UI.Color.FromArgb(28, 196, 43, 28),
        _ => Windows.UI.Color.FromArgb(28, 157, 93, 0),
    });
}

public sealed record RegexReplacementRule(
    [property: JsonPropertyName("pattern")] string Pattern,
    [property: JsonPropertyName("replacement")] string Replacement,
    [property: JsonPropertyName("enabled")] bool Enabled,
    [property: JsonPropertyName("ignore_case")] bool IgnoreCase);

public sealed class RegexReplacementRulesState
{
    [JsonPropertyName("asr")]
    public required List<RegexReplacementRule> Asr { get; init; }

    [JsonPropertyName("polish")]
    public required List<RegexReplacementRule> Polish { get; init; }
}

internal sealed class RegexRulesConflictException(string message) : InvalidOperationException(message);

public sealed class ConfigurationState
{
    [JsonPropertyName("long_pause_ms")]
    public int LongPauseMs { get; init; } = 1000;

    [JsonPropertyName("speech_pad_ms")]
    public int SpeechPadMs { get; init; } = 150;

    [JsonPropertyName("boundary_silence_ms")]
    public int BoundarySilenceMs { get; init; } = 100;

    [JsonPropertyName("auto_speed")]
    public double AutoSpeed { get; init; } = 1.0;

    [JsonPropertyName("trim_long_pauses")]
    public bool TrimLongPauses { get; init; } = true;

    [JsonPropertyName("provider_id")]
    public string? ProviderId { get; init; }

    [JsonPropertyName("provider_name")]
    public string? ProviderName { get; init; }

    [JsonPropertyName("asr_prompt")]
    public string AsrPrompt { get; init; } = string.Empty;

    [JsonPropertyName("llm_prompt")]
    public string LlmPrompt { get; init; } = string.Empty;

    [JsonPropertyName("translation_prompt")]
    public string TranslationPrompt { get; init; } = string.Empty;

    [JsonPropertyName("llm_model")]
    public string LlmModel { get; init; } = string.Empty;

    [JsonPropertyName("translation_model")]
    public string TranslationModel { get; init; } = string.Empty;

    [JsonPropertyName("llm_enabled")]
    public bool LlmEnabled { get; init; }

    [JsonPropertyName("history_context_enabled")]
    public bool HistoryContextEnabled { get; init; }

    [JsonPropertyName("textbox_context_enabled")]
    public bool TextboxContextEnabled { get; init; }

    [JsonPropertyName("active_textbox_state_enabled")]
    public bool ActiveTextboxStateEnabled { get; init; }

    [JsonPropertyName("vscode_workspace_context_enabled")]
    public bool VscodeWorkspaceContextEnabled { get; init; }

    [JsonPropertyName("vision_context_enabled")]
    public bool VisionContextEnabled { get; init; }

    [JsonPropertyName("lexicon_text")]
    public string LexiconText { get; init; } = string.Empty;

    [JsonPropertyName("lexicon_revision")]
    public string? LexiconRevision { get; init; }
}

public sealed class LogEntry
{
    public LogEntry(
        DateTimeOffset timestamp,
        string level,
        string eventName,
        string eventId,
        string text,
        IReadOnlyDictionary<string, JsonElement>? fields = null)
    {
        Timestamp = timestamp;
        Level = NormalizeLevel(level);
        Event = eventName;
        EventId = eventId;
        Text = text;
        Fields = fields ?? new Dictionary<string, JsonElement>();
    }

    public DateTimeOffset Timestamp { get; set; }
    public string Level { get; }
    public string Event { get; }
    public string EventId { get; }
    public string Text { get; set; }
    public IReadOnlyDictionary<string, JsonElement> Fields { get; }
    // The protocol reader constructs LogEntry on a background thread. Do not
    // create a WinUI DependencyObject there; x:Bind evaluates this getter on
    // the UI thread when the item enters the ListView.
    public Brush Foreground => BrushForEvent(Level, Event);
    public string DisplayTime => Timestamp.ToString("HH:mm:ss");

    private static string NormalizeLevel(string? value)
    {
        string level = (value ?? string.Empty).Trim().ToUpperInvariant();
        return level switch
        {
            "TRACE" or "DEBUG" or "INFO" or "WARNING" or "ERROR" or "CRITICAL" => level,
            _ => "DEBUG",
        };
    }

    private static Brush BrushForEvent(string level, string eventName)
    {
        Windows.UI.Color color = eventName switch
        {
            "recording.listening_started" => Windows.UI.Color.FromArgb(255, 16, 124, 16),
            "transcription.abandon_requested" => Windows.UI.Color.FromArgb(255, 196, 43, 28),
            "context.capture_succeeded" or
            "context.capture_empty" or
            "context.capture_failed" or
            "polish.stream_high_confidence_idle" => Windows.UI.Color.FromArgb(255, 136, 136, 136),
            _ => ColorForLevel(level),
        };
        return new SolidColorBrush(color);
    }

    private static Windows.UI.Color ColorForLevel(string level) => level switch
    {
        "TRACE" => Windows.UI.Color.FromArgb(255, 128, 128, 128),
        "DEBUG" => Windows.UI.Color.FromArgb(255, 102, 102, 102),
        "WARNING" => Windows.UI.Color.FromArgb(255, 157, 93, 0),
        "ERROR" => Windows.UI.Color.FromArgb(255, 196, 43, 28),
        "CRITICAL" => Windows.UI.Color.FromArgb(255, 164, 38, 44),
        _ => GetDefaultForegroundColor(),
    };

    private static Windows.UI.Color GetDefaultForegroundColor()
    {
        try
        {
            // Foreground is evaluated by XAML on the UI thread, so the theme
            // query remains thread-affine without creating UI objects in the
            // background protocol reader.
            return new UISettings().GetColorValue(UIColorType.Foreground);
        }
        catch
        {
            return Windows.UI.Color.FromArgb(255, 32, 32, 32);
        }
    }
}

public sealed class LoggingSessionEvent
{
    [JsonPropertyName("protocol_version")]
    public int ProtocolVersion { get; init; }

    [JsonPropertyName("run_id")]
    public string RunId { get; init; } = string.Empty;

    [JsonPropertyName("session_directory")]
    public string SessionDirectory { get; init; } = string.Empty;

    [JsonPropertyName("text_segment")]
    public string TextSegment { get; init; } = string.Empty;

    [JsonPropertyName("jsonl_segment")]
    public string JsonlSegment { get; init; } = string.Empty;
}

public sealed class LoggingHealthEvent
{
    [JsonPropertyName("channel")]
    public string Channel { get; init; } = string.Empty;

    [JsonPropertyName("state")]
    public string State { get; init; } = string.Empty;

    [JsonPropertyName("dropped_count")]
    public long DroppedCount { get; init; }
}

public sealed class ServiceHealthEvent
{
    [JsonPropertyName("task")]
    public string Task { get; init; } = string.Empty;

    [JsonPropertyName("state")]
    public string State { get; init; } = string.Empty;

    [JsonPropertyName("failure_count")]
    public int FailureCount { get; init; }

    [JsonPropertyName("next_delay_seconds")]
    public double? NextDelaySeconds { get; init; }
}

public sealed class TranscriptionFailureEvent
{
    [JsonPropertyName("safe_message")]
    public string SafeMessage { get; init; } = "转录失败";

    [JsonPropertyName("code")]
    public string Code { get; init; } = "internal_error";

    [JsonPropertyName("event_id")]
    public string EventId { get; init; } = string.Empty;
}

public sealed class ContextSettingChangedEvent
{
    [JsonPropertyName("target")]
    public string Target { get; init; } = string.Empty;

    [JsonPropertyName("enabled")]
    public bool Enabled { get; init; }
}

public sealed class StatusOverlayEvent
{
    [JsonIgnore]
    internal long GenerationId { get; set; }

    [JsonPropertyName("action")]
    public string Action { get; init; } = string.Empty;

    [JsonPropertyName("state")]
    public string? State { get; init; }

    [JsonPropertyName("feedback_id")]
    public string? FeedbackId { get; init; }

    [JsonPropertyName("emitted_at")]
    public double? EmittedAt { get; init; }

    [JsonPropertyName("level")]
    public double? Level { get; init; }

    [JsonPropertyName("peak_db")]
    public double? PeakDb { get; init; }
}
