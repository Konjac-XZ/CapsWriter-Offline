namespace CapsWriter_WinUI.Services;

internal static class GuiLogFilter
{
    public static bool IsEnabled(string? level, string minimumLevel) =>
        (Rank(level) ?? 1) >= (Rank(minimumLevel)
            ?? throw new ArgumentOutOfRangeException(nameof(minimumLevel), minimumLevel, "不支持的日志等级"));

    private static int? Rank(string? level) => level?.Trim().ToUpperInvariant() switch
    {
        "TRACE" => 0,
        "DEBUG" => 1,
        "INFO" => 2,
        "WARNING" => 3,
        "ERROR" => 4,
        "CRITICAL" => 5,
        _ => null,
    };
}
