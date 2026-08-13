using System.Diagnostics;
using System.Runtime.ExceptionServices;
using System.Text.Json.Serialization;

namespace CapsWriter.Diagnostics;

public enum DiagnosticLevel
{
    Trace,
    Debug,
    Info,
    Warning,
    Error,
    Critical,
}

public sealed record DiagnosticException(
    [property: JsonPropertyName("type")] string Type,
    [property: JsonPropertyName("message")] string Message,
    [property: JsonPropertyName("stack")] string? Stack,
    [property: JsonPropertyName("hresult")] int HResult,
    [property: JsonPropertyName("win32_code")] int? Win32Code,
    [property: JsonPropertyName("inner")] DiagnosticException? Inner)
{
    public static DiagnosticException Capture(Exception exception, int depth = 0)
    {
        string message = string.IsNullOrWhiteSpace(exception.Message)
            ? "<no message>"
            : exception.Message;
        string? stack = exception.StackTrace;
        if (string.IsNullOrWhiteSpace(stack))
        {
            stack = ExceptionDispatchInfo.Capture(exception).SourceException.StackTrace;
        }
        int? win32Code = exception is System.ComponentModel.Win32Exception win32
            ? win32.NativeErrorCode
            : null;
        return new DiagnosticException(
            exception.GetType().FullName ?? exception.GetType().Name,
            message,
            string.IsNullOrWhiteSpace(stack) ? "<stack unavailable>" : stack,
            exception.HResult,
            win32Code,
            depth < 8 && exception.InnerException is not null
                ? Capture(exception.InnerException, depth + 1)
                : null);
    }
}

public sealed record DiagnosticRecord
{
    [JsonPropertyName("schema_version")]
    public int SchemaVersion { get; init; } = 1;

    [JsonPropertyName("timestamp_utc")]
    public required DateTimeOffset TimestampUtc { get; init; }

    [JsonPropertyName("run_id")]
    public required string RunId { get; init; }

    [JsonPropertyName("sequence")]
    public required long Sequence { get; init; }

    [JsonPropertyName("event_id")]
    public required string EventId { get; init; }

    [JsonPropertyName("level")]
    public required string Level { get; init; }

    [JsonPropertyName("component")]
    public required string Component { get; init; }

    [JsonPropertyName("process_id")]
    public required int ProcessId { get; init; }

    [JsonPropertyName("process_name")]
    public required string ProcessName { get; init; }

    [JsonPropertyName("thread_id")]
    public required int ThreadId { get; init; }

    [JsonPropertyName("thread_name")]
    public string? ThreadName { get; init; }

    [JsonPropertyName("logger")]
    public required string Logger { get; init; }

    [JsonPropertyName("event")]
    public required string Event { get; init; }

    [JsonPropertyName("message")]
    public required string Message { get; init; }

    [JsonPropertyName("fields")]
    public required IReadOnlyDictionary<string, object?> Fields { get; init; }

    [JsonPropertyName("exception")]
    public DiagnosticException? Exception { get; init; }

    [JsonPropertyName("truncated")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingDefault)]
    public bool Truncated { get; init; }

    [JsonPropertyName("original_utf8_bytes")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public int? OriginalUtf8Bytes { get; init; }
}

internal static class DiagnosticLevelExtensions
{
    public static string WireName(this DiagnosticLevel level) => level switch
    {
        DiagnosticLevel.Trace => "TRACE",
        DiagnosticLevel.Debug => "DEBUG",
        DiagnosticLevel.Info => "INFO",
        DiagnosticLevel.Warning => "WARNING",
        DiagnosticLevel.Error => "ERROR",
        DiagnosticLevel.Critical => "CRITICAL",
        _ => "INFO",
    };
}
