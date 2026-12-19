namespace CapsWriter.Diagnostics;

public static class WinUiDiagnostics
{
    private static readonly object Gate = new();
    private static DiagnosticLogSession? _session;
    private static bool _closed;

    public static DiagnosticLogSession? Session => Volatile.Read(ref _session);

    public static DiagnosticLogSession Configure()
    {
        lock (Gate)
        {
            ObjectDisposedException.ThrowIf(_closed, typeof(WinUiDiagnostics));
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
        DiagnosticLogSession? session;
        lock (Gate)
        {
            _closed = true;
            session = _session;
            _session = null;
        }
        // Normally this drains the queue and closes the session. A permanently
        // stalled disk must not keep the desktop process alive indefinitely.
        if (session is not null && !Task.Run(session.Dispose).Wait(TimeSpan.FromSeconds(3)))
            System.Diagnostics.Debug.WriteLine("Diagnostic writer did not drain before process exit.");
    }
}
