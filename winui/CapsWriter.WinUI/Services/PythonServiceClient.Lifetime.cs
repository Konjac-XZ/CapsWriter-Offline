using System.Diagnostics;
using System.Text.Json;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Models;

namespace CapsWriter_WinUI.Services;

public sealed partial class PythonServiceClient
{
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
            lock (_restart) _restart.Started(generation.Id);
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

    public async Task RestartAsync(CancellationToken cancellationToken = default)
    {
        if (_manualStop || _disposed) return;
        _manualStop = true;
        try
        {
            lock (_restart) _restart.ManualRestart();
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

    private async Task ObserveExitAsync(Generation generation, CancellationToken cancellationToken)
    {
        await generation.Process.WaitForExitAsync(cancellationToken);
    }

    private async Task ObserveGenerationAsync(Generation generation)
    {
        try
        {
            Task<Task> ended = Task.WhenAny(generation.StandardOutputTask!,
                generation.StandardErrorTask!, generation.ExitTask!);
            Task hello = generation.Hello.Task.WaitAsync(BackendDeadlines.Handshake, generation.Token);
            if (await Task.WhenAny(ended, hello) == hello)
            {
                await hello;
            }
            Task completed = await ended;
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
        lock (_restart) _restart.Failed(generation.Id);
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
        await TryStopFailedGenerationAsync(generation);
        ScheduleRestart(generation.Id);
    }

    private async Task<bool> TryStopFailedGenerationAsync(Generation generation)
    {
        try
        {
            await StopGenerationAsync(generation, graceful: false, CancellationToken.None);
            return true;
        }
        catch (Exception exception)
        {
            LogException("backend.stop_failed", "无法确认旧后端已退出，稍后重试", exception);
            return false;
        }
    }

    private void HandleStartupFailure(string message, Exception? exception)
    {
        SetConnectionState(message);
        lock (_restart) _restart.Failed(_nextGenerationId);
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
        TimeSpan delay = CurrentRestartDelay();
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
                if (_generation is { StopStarted: 1 } stopping && !await TryStopFailedGenerationAsync(stopping))
                {
                    lock (_restart) nextDelay = _restart.Failed(stopping.Id);
                    continue;
                }
                await StartGenerationAsync(_shutdown.Token);
                if (IsRunning)
                {
                    return;
                }
                nextDelay = CurrentRestartDelay();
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

    private TimeSpan CurrentRestartDelay()
    {
        lock (_restart) return BackendRestartPolicy.DelayForFailure(_restart.FailureCount);
    }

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

    private Task StopGenerationAsync(
        Generation generation,
        bool graceful,
        CancellationToken cancellationToken) =>
        generation.Stop.RunAsync(async () =>
    {
        bool firstAttempt = Interlocked.Exchange(ref generation.StopStarted, 1) == 0;
        if (firstAttempt && IsCurrent(generation))
        {
            generation.Snapshot = null;
            generation.InputDevices = null;
            try
            {
                BackendStopped?.Invoke(this, generation.Id);
            }
            catch (Exception exception)
            {
                LogException("backend.stop_notification_failed", "后端停止通知失败", exception);
            }
        }
        await FinishStopAsync(generation, firstAttempt && graceful, cancellationToken);
    });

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
                await WriteCommandLineAsync(generation, shutdown, deadline.Token, shuttingDown: true)
                    .WaitAsync(deadline.Token);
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
                await Task.Run(() => generation.Process.Kill(entireProcessTree: true))
                    .WaitAsync(BackendDeadlines.Termination);
                await generation.Process.WaitForExitAsync().WaitAsync(BackendDeadlines.Termination);
            }
            catch (Exception exception) when (generation.Process.HasExited)
            {
                LogException("backend.kill_raced_exit", "结束进程树时后端已退出", exception);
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
        ReleaseGeneration(generation);
    }

    private void ReleaseGeneration(Generation generation)
    {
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
        try
        {
            await StopCurrentGenerationAsync(graceful: true, CancellationToken.None);
        }
        catch (Exception exception)
        {
            LogException("backend.shutdown_failed", "退出时无法确认后端已停止", exception);
            if (_generation is { } remaining) ReleaseGeneration(remaining);
        }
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
        public TaskCompletionSource Hello { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        public BackendStop Stop { get; } = new();
        // Never share a blocked writer with its replacement. SemaphoreSlim
        // has no wait handle here and may outlive a cancelled WaitAsync.
        public SemaphoreSlim WriteLock { get; } = new(1, 1);
        public volatile IReadOnlyList<InputDeviceState>? InputDevices;
        public volatile ServiceSnapshot? Snapshot;
        public string? LastSnapshotError;
        public volatile bool TranslationShortcutEnabled;
        public int FailureHandled;
        public int StopStarted;
    }
}
