namespace CapsWriter.Diagnostics;

public static class WinUiDiagnostics
{
    private static readonly object Gate = new();
    private static DiagnosticLogSession? _session;

    public static DiagnosticLogSession? Session => Volatile.Read(ref _session);

    public static DiagnosticLogSession Configure()
    {
        lock (Gate)
        {
            return _session ??= DiagnosticLogSession.Create("winui");
        }
    }

    public static DiagnosticRecord Log(
        DiagnosticLevel level,
        string eventName,
        string message,
        IReadOnlyDictionary<string, object?>? fields = null,
        Exception? exception = null,
        string logger = "CapsWriter.WinUI")
    {
        try
        {
            return Configure().Write(level, logger, eventName, message, fields, exception);
        }
        catch (Exception sinkException)
        {
            System.Diagnostics.Debug.WriteLine(
                $"CapsWriter diagnostic sink failure: {sinkException.GetType().FullName}: {sinkException.Message}");
            return new DiagnosticRecord
            {
                TimestampUtc = DateTimeOffset.UtcNow,
                RunId = "unavailable",
                Sequence = 0,
                EventId = Guid.NewGuid().ToString(),
                Level = level.WireName(),
                Component = "winui",
                ProcessId = Environment.ProcessId,
                ProcessName = Environment.ProcessPath is string processPath
                    ? Path.GetFileNameWithoutExtension(processPath)
                    : "unknown",
                ThreadId = Environment.CurrentManagedThreadId,
                ThreadName = Thread.CurrentThread.Name,
                Logger = logger,
                Event = eventName,
                Message = string.IsNullOrWhiteSpace(message) ? "<no message>" : message,
                Fields = fields ?? new Dictionary<string, object?>(),
                Exception = exception is null ? null : DiagnosticException.Capture(exception),
            };
        }
    }

    public static void Shutdown()
    {
        lock (Gate)
        {
            _session?.Dispose();
            _session = null;
        }
    }
}
