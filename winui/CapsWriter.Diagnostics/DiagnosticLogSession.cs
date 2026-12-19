using System.Diagnostics;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Threading.Channels;

namespace CapsWriter.Diagnostics;

public sealed record LoggingSinkHealth(
    string Channel,
    string State,
    long DroppedCount,
    DateTimeOffset TimestampUtc);

public sealed class DiagnosticLogSession : IDisposable
{
    private static readonly bool JsonlLoggingEnabled = false;
    private static readonly string ProcessName = GetProcessName();

    private static string GetProcessName()
    {
        using Process process = Process.GetCurrentProcess();
        return process.ProcessName;
    }
    private const long SegmentLimitBytes = 4L * 1024 * 1024;
    private const int RecordLimitBytes = 256 * 1024;
    private const long HighWaterBytes = 64L * 1024 * 1024;
    private const long LowWaterBytes = 56L * 1024 * 1024;
    private static readonly UTF8Encoding Utf8NoBom = new(false);
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
        PropertyNamingPolicy = null,
        WriteIndented = false,
    };

    private readonly object _gate = new();
    private readonly object _sinkGate = new();
    private const int QueueCapacity = 512;
    private readonly record struct Pending(DiagnosticRecord? Record, DiagnosticLevel Level,
        TaskCompletionSource? Barrier = null);
    private readonly Channel<Pending> _queue = Channel.CreateBounded<Pending>(
        new BoundedChannelOptions(QueueCapacity) { SingleReader = true });
    private readonly Task _writer;
    private long _queueDrops;
    public long DroppedRecords => Interlocked.Read(ref _queueDrops);
    private long _severeDrops;
    public long DroppedErrors => Interlocked.Read(ref _severeDrops);
    private readonly string _component;
    private readonly FileStream _sessionLock;
    private readonly Timer _retentionTimer;
    private readonly Timer _flushTimer;
    private bool _flushPending;
    private FileStream? _jsonStream;
    private FileStream? _textStream;
    private int _segment;
    private long _sequence;
    private bool _accepting = true;
    private bool _fallbackReported;
    private DateTimeOffset _jsonRecoveryAt;
    private DateTimeOffset _textRecoveryAt;
    private DateTimeOffset _lastDropSummaryAt;
    private long _jsonDropped;
    private long _textDropped;
    private string _jsonHealth = "disabled";
    private string _textHealth = "healthy";
    private string _retentionHealth = "healthy";

    private DiagnosticLogSession(string component, string rootDirectory)
    {
        _component = component;
        RootDirectory = rootDirectory;
        RunId = Guid.NewGuid().ToString("N");
        Directory.CreateDirectory(RootDirectory);
        string stamp = DateTimeOffset.UtcNow.ToString("yyyyMMdd'T'HHmmss.fff'Z'");
        SessionDirectory = Path.Combine(
            RootDirectory,
            $"{component}_{stamp}_p{Environment.ProcessId}_r{RunId}");
        Directory.CreateDirectory(SessionDirectory);
        _sessionLock = new FileStream(
            Path.Combine(SessionDirectory, "session.lock"),
            FileMode.CreateNew,
            FileAccess.ReadWrite,
            FileShare.ReadWrite);
        OpenSegment();
        TryEnforceRetention();
        _flushTimer = new Timer(FlushBufferedRecords);
        _writer = Task.Run(DrainAsync);
        _retentionTimer = new Timer(
            _ => TryEnforceRetention(),
            null,
            TimeSpan.FromMinutes(15),
            TimeSpan.FromMinutes(15));
    }

    public string RunId { get; }
    public string RootDirectory { get; }
    public string SessionDirectory { get; }
    public int CurrentSegment => Volatile.Read(ref _segment);
    public string CurrentTextPath => SegmentPath(_segment, "log");
    public string CurrentJsonPath => SegmentPath(_segment, "jsonl");
    public event EventHandler<LoggingSinkHealth>? HealthChanged;

    public static DiagnosticLogSession Create(string component, string? overrideDirectory = null)
    {
        string? configured = overrideDirectory ?? Environment.GetEnvironmentVariable("CAPSWRITER_LOG_DIR");
        string root = !string.IsNullOrWhiteSpace(configured) && Path.IsPathFullyQualified(configured)
            ? Path.GetFullPath(configured)
            : Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "CapsWriter-Offline",
                "Logs");
        return new DiagnosticLogSession(component, root);
    }

    public DiagnosticRecord Write(
        DiagnosticLevel level,
        string logger,
        string eventName,
        string message,
        IReadOnlyDictionary<string, object?>? fields = null,
        Exception? exception = null)
    {
        // Snapshot mutable fields on the producer; all formatting, rollover and
        // file I/O happen on the consumer. Never wait for storage on the UI.
        var snapshot = SanitizeFields(fields);
        var error = exception is null ? null : DiagnosticException.Capture(exception);
        lock (_gate)
        {
            if (!_accepting)
            {
                throw new ObjectDisposedException(nameof(DiagnosticLogSession));
            }
            Thread thread = Thread.CurrentThread;
            DiagnosticRecord record = new()
            {
                TimestampUtc = DateTimeOffset.UtcNow,
                RunId = RunId,
                Sequence = ++_sequence,
                EventId = Guid.NewGuid().ToString(),
                Level = level.WireName(),
                Component = _component,
                ProcessId = Environment.ProcessId,
                ProcessName = ProcessName,
                ThreadId = Environment.CurrentManagedThreadId,
                ThreadName = thread.Name,
                Logger = logger,
                Event = eventName,
                Message = string.IsNullOrWhiteSpace(message) ? "<no message>" : message,
                Fields = snapshot,
                Exception = error,
            };
            int reserve = level switch
            {
                DiagnosticLevel.Critical => 0,
                DiagnosticLevel.Error => 2,
                DiagnosticLevel.Warning => 8,
                _ => 32,
            };
            if (_queue.Reader.Count >= QueueCapacity - reserve || !_queue.Writer.TryWrite(new(record, level)))
            {
                Interlocked.Increment(ref _queueDrops);
                if (level >= DiagnosticLevel.Error && Interlocked.Increment(ref _severeDrops) == 1)
                {
                    // Signal the first severe loss even while the file writer
                    // is stuck. At most one fallback task per session.
                    _ = Task.Run(() => Fallback("queue.error",
                        new IOException($"Diagnostic queue full: {record.Level} {record.Event} {record.EventId}")));
                }
            }
            return record;
        }
    }

    public async Task FlushAsync(CancellationToken cancellationToken = default)
    {
        TaskCompletionSource barrier = new(TaskCreationOptions.RunContinuationsAsynchronously);
        await _queue.Writer.WriteAsync(new(null, default, barrier), cancellationToken).ConfigureAwait(false);
        await barrier.Task.WaitAsync(cancellationToken).ConfigureAwait(false);
    }

    private async Task DrainAsync()
    {
        long reported = 0;
        long severeReported = 0;
        await foreach (var pending in _queue.Reader.ReadAllAsync().ConfigureAwait(false))
        {
            try
            {
                lock (_sinkGate)
                {
                    if (pending.Barrier is { } barrier)
                    {
                        _textStream?.Flush();
                        _jsonStream?.Flush();
                        _flushPending = false;
                        barrier.TrySetResult();
                        continue;
                    }
                    if (NeedsRollover())
                    {
                        CloseSegment();
                        _segment++;
                        OpenSegment();
                    }
                    BoundRecord(pending.Record!, out string text, out byte[]? json);
                    WriteRecord(text, json, pending.Level >= DiagnosticLevel.Info);
                }
                long dropped = DroppedRecords;
                long severe = DroppedErrors;
                if (severe != severeReported)
                {
                    severeReported = severe;
                    TransitionHealth("queue.error", ref _severeHealth, "degraded", severe);
                }
                else if (_queue.Reader.Count < QueueCapacity / 2)
                {
                    TransitionHealth("queue.error", ref _severeHealth, "healthy", severe);
                }
                if (dropped != reported)
                {
                    reported = dropped;
                    TransitionHealth("queue", ref _queueHealth, "degraded", dropped);
                }
                else if (_queue.Reader.Count < QueueCapacity / 2)
                {
                    TransitionHealth("queue", ref _queueHealth, "healthy", dropped);
                }
            }
            catch (Exception error)
            {
                if (pending.Barrier is { } barrier) barrier.TrySetException(error);
                else Interlocked.Increment(ref _queueDrops);
                Fallback("writer", error);
            }
        }
    }

    private string _queueHealth = "healthy";
    private string _severeHealth = "healthy";

    private static IReadOnlyDictionary<string, object?> SanitizeFields(
        IReadOnlyDictionary<string, object?>? fields)
    {
        if (fields is null || fields.Count == 0)
        {
            return new Dictionary<string, object?>();
        }
        Dictionary<string, object?> safe = new(StringComparer.Ordinal);
        foreach ((string key, object? value) in fields)
        {
            try
            {
                safe[key] = JsonSerializer.SerializeToElement(value, JsonOptions);
            }
            catch (Exception exception) when (exception is NotSupportedException or JsonException)
            {
                safe[key] = $"<unserializable:{value?.GetType().FullName ?? "null"}>";
            }
        }
        return safe;
    }

    private static DiagnosticRecord BoundRecord(DiagnosticRecord record, out string text, out byte[]? json)
    {
        text = FormatText(record);
        json = JsonlLoggingEnabled ? JsonSerializer.SerializeToUtf8Bytes(record, JsonOptions) : null;
        int original = Utf8NoBom.GetByteCount(text);
        if (original <= RecordLimitBytes && json is not { Length: > RecordLimitBytes })
        {
            return record;
        }
        original = json?.Length ?? original;
        string message = record.Message;
        while (message.Length > 256)
        {
            message = message[..(message.Length / 2)];
            DiagnosticRecord candidate = record with
            {
                Message = message + "…<truncated>",
                Fields = new Dictionary<string, object?>(),
                Exception = record.Exception is null
                    ? null
                    : record.Exception with
                    {
                        Message = record.Exception.Message.Length > 1024
                            ? record.Exception.Message[..1024] + "…<truncated>"
                            : record.Exception.Message,
                        Stack = "<truncated>",
                        Inner = null,
                    },
                Truncated = true,
                OriginalUtf8Bytes = original,
            };
            text = FormatText(candidate);
            json = JsonlLoggingEnabled ? JsonSerializer.SerializeToUtf8Bytes(candidate, JsonOptions) : null;
            if (Utf8NoBom.GetByteCount(text) <= RecordLimitBytes && json is not { Length: > RecordLimitBytes })
            {
                return candidate;
            }
        }
        DiagnosticRecord fallback = record with
        {
            Message = "<record truncated>",
            Fields = new Dictionary<string, object?>(),
            Exception = record.Exception is null
                ? null
                : record.Exception with
                {
                    Message = "<truncated>",
                    Stack = "<truncated>",
                    Inner = null,
                },
            Truncated = true,
            OriginalUtf8Bytes = original,
        };
        text = FormatText(fallback);
        json = JsonlLoggingEnabled ? JsonSerializer.SerializeToUtf8Bytes(fallback, JsonOptions) : null;
        return fallback;
    }

    private void FlushBufferedRecords(object? state)
    {
        lock (_sinkGate)
        {
            if (!_flushPending) return;
            _flushPending = false;
            try
            {
                _textStream?.Flush();
            }
            catch (Exception exception)
            {
                HandleTextFailure(exception);
            }
        }
    }

    private void HandleTextFailure(Exception exception)
    {
        Fallback("text", exception);
        SafeClose(_textStream, "text-close");
        _textStream = null;
        _textDropped++;
        _textRecoveryAt = DateTimeOffset.UtcNow.AddSeconds(30);
        TransitionHealth("text", ref _textHealth, "degraded", _textDropped);
    }

    private void WriteRecord(string text, byte[]? json, bool flush)
    {
        TryRecoverSinks();
        bool wrote = false;
        if (json is not null && _jsonStream is not null)
        {
            try
            {
                _jsonStream.Write(json);
                _jsonStream.WriteByte((byte)'\n');
                _jsonStream.Flush();
                wrote = true;
            }
            catch (Exception exception)
            {
                Fallback("jsonl", exception);
                _jsonStream.Dispose();
                _jsonStream = null;
                _jsonDropped++;
                _jsonRecoveryAt = DateTimeOffset.UtcNow.AddSeconds(30);
                TransitionHealth("jsonl", ref _jsonHealth, "degraded", _jsonDropped);
            }
        }
        else if (JsonlLoggingEnabled)
        {
            _jsonDropped++;
        }
        if (_textStream is not null)
        {
            try
            {
                byte[] encoded = Utf8NoBom.GetBytes(text + "\n");
                _textStream.Write(encoded);
                if (flush)
                {
                    _textStream.Flush();
                }
                else if (!_flushPending)
                {
                    _flushPending = true;
                    _flushTimer.Change(250, Timeout.Infinite);
                }
                wrote = true;
            }
            catch (Exception exception)
            {
                HandleTextFailure(exception);
            }
        }
        else
        {
            _textDropped++;
        }
        if (!wrote)
        {
            Fallback("both", new IOException("Both diagnostic sinks are unavailable."));
        }
        MaybeReportDroppedSummary();
    }

    private void TryRecoverSinks()
    {
        DateTimeOffset now = DateTimeOffset.UtcNow;
        if (JsonlLoggingEnabled && _jsonStream is null && now >= _jsonRecoveryAt)
        {
            try
            {
                _jsonStream = OpenAppend(SegmentPath(_segment, "jsonl"));
                TransitionHealth("jsonl", ref _jsonHealth, "healthy", _jsonDropped);
                _jsonDropped = 0;
            }
            catch (Exception exception)
            {
                _jsonRecoveryAt = now.AddSeconds(30);
                Fallback("jsonl-recovery", exception);
            }
        }
        if (_textStream is null && now >= _textRecoveryAt)
        {
            try
            {
                _textStream = OpenAppend(SegmentPath(_segment, "log"));
                TransitionHealth("text", ref _textHealth, "healthy", _textDropped);
                _textDropped = 0;
            }
            catch (Exception exception)
            {
                _textRecoveryAt = now.AddSeconds(30);
                Fallback("text-recovery", exception);
            }
        }
    }

    private void MaybeReportDroppedSummary()
    {
        DateTimeOffset now = DateTimeOffset.UtcNow;
        if (((!JsonlLoggingEnabled || _jsonDropped == 0) && _textDropped == 0)
            || now - _lastDropSummaryAt < TimeSpan.FromMinutes(5))
        {
            return;
        }
        _lastDropSummaryAt = now;
        Fallback(
            "dropped-summary",
            new IOException($"Dropped diagnostic records: jsonl={_jsonDropped}, text={_textDropped}"));
    }

    private void TransitionHealth(
        string channel,
        ref string current,
        string next,
        long droppedCount)
    {
        if (string.Equals(current, next, StringComparison.Ordinal))
        {
            return;
        }
        current = next;
        try
        {
            HealthChanged?.Invoke(
                this,
                new LoggingSinkHealth(channel, next, droppedCount, DateTimeOffset.UtcNow));
        }
        catch (Exception exception)
        {
            Fallback("health-callback", exception);
        }
    }

    private static string FormatText(DiagnosticRecord record)
    {
        static string Escape(string value)
        {
            StringBuilder builder = new(value.Length);
            foreach (char character in value)
            {
                switch (character)
                {
                    case '\\':
                        builder.Append("\\\\");
                        break;
                    case '\r':
                        builder.Append("\\r");
                        break;
                    case '\n':
                        builder.Append("\\n");
                        break;
                    case '\t':
                        builder.Append("\\t");
                        break;
                    default:
                        if (char.IsControl(character))
                        {
                            builder.Append($"\\u{(int)character:x4}");
                        }
                        else
                        {
                            builder.Append(character);
                        }
                        break;
                }
            }
            return builder.ToString();
        }
        string exception = record.Exception is null
            ? string.Empty
            : $" exception={Escape(record.Exception.Type)}:{Escape(record.Exception.Message)} stack={Escape(record.Exception.Stack ?? string.Empty)}";
        string fields = JsonSerializer.Serialize(record.Fields, JsonOptions);
        return $"{record.TimestampUtc:O} {record.Level,-8} seq={record.Sequence} event_id={record.EventId} event={record.Event} logger={record.Logger} message={Escape(record.Message)} fields={Escape(fields)}{exception}";
    }

    private bool NeedsRollover() =>
        (JsonlLoggingEnabled && (_jsonStream?.Length ?? 0) >= SegmentLimitBytes)
        || (_textStream?.Length ?? 0) >= SegmentLimitBytes;

    private void OpenSegment()
    {
        if (JsonlLoggingEnabled)
        {
            try
            {
                _jsonStream = OpenWritable(SegmentPath(_segment, "jsonl"));
                TransitionHealth("jsonl", ref _jsonHealth, "healthy", _jsonDropped);
            }
            catch (Exception exception)
            {
                _jsonStream = null;
                _jsonRecoveryAt = DateTimeOffset.UtcNow.AddSeconds(30);
                TransitionHealth("jsonl", ref _jsonHealth, "disabled", _jsonDropped);
                Fallback("jsonl-open", exception);
            }
        }
        try
        {
            _textStream = OpenWritable(SegmentPath(_segment, "log"));
            TransitionHealth("text", ref _textHealth, "healthy", _textDropped);
        }
        catch (Exception exception)
        {
            _textStream = null;
            _textRecoveryAt = DateTimeOffset.UtcNow.AddSeconds(30);
            TransitionHealth("text", ref _textHealth, "disabled", _textDropped);
            Fallback("text-open", exception);
        }
    }

    private static FileStream OpenWritable(string path) => new(
        path,
        FileMode.CreateNew,
        FileAccess.Write,
        FileShare.ReadWrite,
        4096,
        FileOptions.SequentialScan);

    private static FileStream OpenAppend(string path) => new(
        path,
        FileMode.Append,
        FileAccess.Write,
        FileShare.ReadWrite,
        4096,
        FileOptions.SequentialScan);

    private string SegmentPath(int segment, string extension) =>
        Path.Combine(SessionDirectory, $"events.s{segment:D4}.{extension}");

    private void CloseSegment()
    {
        SafeClose(_jsonStream, "jsonl-close");
        SafeClose(_textStream, "text-close");
        _jsonStream = null;
        _textStream = null;
    }

    private void SafeClose(FileStream? stream, string channel)
    {
        if (stream is null)
        {
            return;
        }
        try
        {
            stream.Flush();
        }
        catch (Exception exception)
        {
            Fallback(channel, exception);
        }
        finally
        {
            stream.Dispose();
        }
    }

    private void Fallback(string channel, Exception exception)
    {
        string line = $"CapsWriter logging fallback channel={channel} type={exception.GetType().FullName} message={(string.IsNullOrWhiteSpace(exception.Message) ? "<no message>" : exception.Message)}";
        if (line.Length > 8192)
        {
            line = line[..8192];
        }
        Debug.WriteLine(line);
        if (!_fallbackReported)
        {
            _fallbackReported = true;
            try { Console.Error.WriteLine(line.Replace('\r', ' ').Replace('\n', ' ')); }
            catch (IOException) { /* stderr may already be closed at shutdown */ }
            catch (ObjectDisposedException) { }
        }
    }

    private void TryEnforceRetention()
    {
        try
        {
            using Mutex mutex = new(false, "Local\\CapsWriterOffline.LogRetention.v1");
            if (!mutex.WaitOne(0))
            {
                return;
            }
            try
            {
                EnforceRetention();
                TransitionHealth("retention", ref _retentionHealth, "healthy", 0);
            }
            finally
            {
                mutex.ReleaseMutex();
            }
        }
        catch (Exception exception)
        {
            TransitionHealth("retention", ref _retentionHealth, "degraded", 0);
            Fallback("retention", exception);
        }
    }

    private void EnforceRetention()
    {
        DirectoryInfo root = new(RootDirectory);
        DirectoryInfo[] sessions = root.EnumerateDirectories()
            .Where(directory => !directory.Attributes.HasFlag(FileAttributes.ReparsePoint))
            .OrderBy(directory => directory.LastWriteTimeUtc)
            .ToArray();
        DateTime cutoff = DateTime.UtcNow.AddDays(-7);
        foreach (DirectoryInfo directory in sessions)
        {
            if (string.Equals(directory.FullName, SessionDirectory, StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }
            if (directory.LastWriteTimeUtc < cutoff && File.Exists(Path.Combine(directory.FullName, "session.closed.json")))
            {
                TryDeleteClosedSession(directory);
            }
        }
        sessions = root.EnumerateDirectories()
            .Where(directory => !directory.Attributes.HasFlag(FileAttributes.ReparsePoint))
            .OrderBy(directory => directory.LastWriteTimeUtc)
            .ToArray();
        long total = sessions.SelectMany(directory => directory.EnumerateFiles())
            .Sum(file => file.Length);
        if (total <= HighWaterBytes)
        {
            return;
        }
        foreach (DirectoryInfo directory in sessions)
        {
            if (total <= LowWaterBytes)
            {
                break;
            }
            if (string.Equals(directory.FullName, SessionDirectory, StringComparison.OrdinalIgnoreCase)
                || !File.Exists(Path.Combine(directory.FullName, "session.closed.json")))
            {
                continue;
            }
            long length = directory.EnumerateFiles().Sum(file => file.Length);
            if (TryDeleteClosedSession(directory))
            {
                total -= length;
            }
        }
        if (total <= LowWaterBytes)
        {
            return;
        }
        foreach (DirectoryInfo directory in sessions)
        {
            if (total <= LowWaterBytes)
            {
                break;
            }
            if (File.Exists(Path.Combine(directory.FullName, "session.closed.json")))
            {
                continue;
            }
            total -= TryDeleteClosedSegmentPairs(directory, total - LowWaterBytes);
        }
    }

    private static long TryDeleteClosedSegmentPairs(DirectoryInfo directory, long bytesNeeded)
    {
        try
        {
            Dictionary<string, List<FileInfo>> segments = directory.EnumerateFiles("events.s*.*")
                .Where(file => !file.Attributes.HasFlag(FileAttributes.ReparsePoint))
                .Where(file => file.Extension is ".log" or ".jsonl")
                .GroupBy(file => Path.GetFileNameWithoutExtension(file.Name), StringComparer.Ordinal)
                .ToDictionary(group => group.Key, group => group.ToList(), StringComparer.Ordinal);
            string? currentSegment = segments.Keys.OrderByDescending(name => name, StringComparer.Ordinal).FirstOrDefault();
            long deleted = 0;
            foreach ((string segment, List<FileInfo> files) in segments.OrderBy(pair => pair.Key, StringComparer.Ordinal))
            {
                if (deleted >= bytesNeeded || string.Equals(segment, currentSegment, StringComparison.Ordinal))
                {
                    break;
                }
                if (files.Count != 2
                    || !files.Any(file => file.Extension == ".log")
                    || !files.Any(file => file.Extension == ".jsonl"))
                {
                    continue;
                }
                long pairLength = files.Sum(file => file.Length);
                try
                {
                    foreach (FileInfo file in files)
                    {
                        file.Delete();
                    }
                    deleted += pairLength;
                }
                catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
                {
                    // An open pair does not allow delete sharing; leave it untouched.
                }
            }
            return deleted;
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException)
        {
            return 0;
        }
    }

    private bool TryDeleteClosedSession(DirectoryInfo directory)
    {
        try
        {
            string resolved = Path.GetFullPath(directory.FullName);
            string root = Path.GetFullPath(RootDirectory) + Path.DirectorySeparatorChar;
            if (!resolved.StartsWith(root, StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
            foreach (FileInfo file in directory.EnumerateFiles())
            {
                if (file.Attributes.HasFlag(FileAttributes.ReparsePoint))
                {
                    return false;
                }
                bool known = string.Equals(file.Name, "session.lock", StringComparison.Ordinal)
                    || string.Equals(file.Name, "session.closed.json", StringComparison.Ordinal)
                    || (file.Name.StartsWith("events.s", StringComparison.Ordinal)
                        && (file.Name.EndsWith(".jsonl", StringComparison.Ordinal)
                            || file.Name.EndsWith(".log", StringComparison.Ordinal)));
                if (!known)
                {
                    return false;
                }
                file.Delete();
            }
            directory.Delete();
            return true;
        }
        catch (IOException)
        {
            return false;
        }
        catch (UnauthorizedAccessException)
        {
            return false;
        }
    }

    public void Dispose()
    {
        lock (_gate)
        {
            if (!_accepting)
            {
                return;
            }
            _accepting = false;
            _queue.Writer.TryComplete();
        }
        _writer.GetAwaiter().GetResult();
        lock (_sinkGate)
        {
            _retentionTimer.Dispose();
            _flushTimer.Dispose();
            _flushPending = false;
            CloseSegment();
            try
            {
                File.WriteAllText(
                    Path.Combine(SessionDirectory, "session.closed.json"),
                    JsonSerializer.Serialize(new
                    {
                        schema_version = 1,
                        run_id = RunId,
                        closed_at_utc = DateTimeOffset.UtcNow,
                        final_sequence = _sequence,
                        queue_dropped = DroppedRecords,
                        queue_errors_dropped = DroppedErrors,
                    }, JsonOptions),
                    Utf8NoBom);
            }
            catch (Exception exception)
            {
                Fallback("closed-marker", exception);
            }
            finally
            {
                _sessionLock.Dispose();
            }
        }
    }
}
