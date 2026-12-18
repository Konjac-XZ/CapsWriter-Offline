using System.Text.Json;

namespace CapsWriter.Diagnostics;

public sealed record ParsedGuiLogEvent(
    DateTimeOffset Timestamp,
    string Level,
    string Event,
    string EventId,
    string Message,
    IReadOnlyDictionary<string, JsonElement> Fields);

public static class GuiProtocolV2
{
    public static string SnapshotError(JsonElement root)
    {
        string? Read(string key) =>
            root.TryGetProperty(key, out JsonElement field) && field.ValueKind == JsonValueKind.String
                ? field.GetString() : null;
        return $"读取后端状态失败（{Read("error_type") ?? "未知错误"}）{Read("message")}";
    }

    public static ParsedGuiLogEvent ParseLogEvent(JsonElement root)
    {
        string type = RequiredString(root, "type");
        if (!string.Equals(type, "log_event", StringComparison.Ordinal))
        {
            throw new InvalidDataException($"Expected log_event frame, received {type}.");
        }
        int version = root.TryGetProperty("protocol_version", out JsonElement versionElement)
            && versionElement.TryGetInt32(out int parsedVersion)
                ? parsedVersion
                : 0;
        if (version != 2)
        {
            throw new InvalidDataException($"Unsupported GUI protocol version {version}.");
        }
        string message = RequiredString(root, "message");
        if (string.IsNullOrWhiteSpace(message))
        {
            throw new InvalidDataException("log_event message cannot be empty.");
        }
        string level = RequiredString(root, "level").ToUpperInvariant();
        if (level is not ("TRACE" or "DEBUG" or "INFO" or "WARNING" or "ERROR" or "CRITICAL"))
        {
            throw new InvalidDataException($"Unsupported log level {level}.");
        }
        string eventName = RequiredString(root, "event");
        string eventId = RequiredString(root, "event_id");
        DateTimeOffset timestamp = root.TryGetProperty("timestamp_utc", out JsonElement timestampElement)
            && timestampElement.ValueKind == JsonValueKind.String
            && DateTimeOffset.TryParse(timestampElement.GetString(), out DateTimeOffset parsedTimestamp)
                ? parsedTimestamp
                : DateTimeOffset.Now;
        Dictionary<string, JsonElement> fields = root.TryGetProperty("fields", out JsonElement fieldsElement)
            && fieldsElement.ValueKind == JsonValueKind.Object
                ? fieldsElement.EnumerateObject().ToDictionary(
                    property => property.Name,
                    property => property.Value.Clone(),
                    StringComparer.Ordinal)
                : new Dictionary<string, JsonElement>(StringComparer.Ordinal);
        return new ParsedGuiLogEvent(
            timestamp,
            level,
            eventName,
            eventId,
            message,
            fields);
    }

    private static string RequiredString(JsonElement root, string propertyName)
    {
        if (!root.TryGetProperty(propertyName, out JsonElement element)
            || element.ValueKind != JsonValueKind.String
            || string.IsNullOrWhiteSpace(element.GetString()))
        {
            throw new InvalidDataException($"GUI frame is missing non-empty {propertyName}.");
        }
        return element.GetString()!;
    }
}
