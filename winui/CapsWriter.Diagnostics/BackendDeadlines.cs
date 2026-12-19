namespace CapsWriter.Diagnostics;

public static class BackendDeadlines
{
    // Windows Stopwatch and Python perf_counter share the machine's QPC.
    public const int HotkeyMilliseconds = 1500;
    public static TimeSpan Handshake => TimeSpan.FromSeconds(45);
    public static TimeSpan Write => TimeSpan.FromSeconds(5);
    public static TimeSpan Termination => TimeSpan.FromSeconds(5);

    public static TimeSpan Reply(string command) => command switch
    {
        "inspect_tsf_dll_versions" or "restart_outdated_tsf_hosts" or "reload_providers"
            or "start_personalization_learning" or "retry_latest" => TimeSpan.FromMinutes(2),
        _ => TimeSpan.FromSeconds(15),
    };

    // Cancellation may withdraw a queued command. Once a line starts, finish
    // the frame under the generation's deadline even if its caller has left.
    public static async Task WriteLineAsync(
        SemaphoreSlim gate, Func<CancellationToken, Task> write,
        CancellationToken caller, CancellationToken lifetime, Action<Exception>? stalled,
        TimeSpan? timeout = null)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(lifetime);
        deadline.CancelAfter(timeout ?? Write);
        CancellationToken io = deadline.Token;
        using var queued = CancellationTokenSource.CreateLinkedTokenSource(caller, io);
        int writing = 0;
        try
        {
            await gate.WaitAsync(queued.Token).ConfigureAwait(false);
            // Redirected stdin may block synchronously. Only the worker may
            // release the gate, even when its watchdog has already fired.
            await Task.Run(async () =>
            {
                try
                {
                    caller.ThrowIfCancellationRequested();
                    Volatile.Write(ref writing, 1);
                    io.ThrowIfCancellationRequested();
                    await write(io).ConfigureAwait(false);
                    Volatile.Write(ref writing, 0);
                }
                finally
                {
                    gate.Release();
                }
            }).WaitAsync(io).ConfigureAwait(false);
        }
        catch (OperationCanceledException exception) when (io.IsCancellationRequested && !lifetime.IsCancellationRequested)
        {
            if (Volatile.Read(ref writing) != 0) stalled?.Invoke(exception);
            throw new TimeoutException("写入 Python 后端命令超时", exception);
        }
        caller.ThrowIfCancellationRequested();
    }

    // A late reply is discarded by the request registry. Never replay mutations here.
    public static async Task<T> AwaitReplyAsync<T>(
        Task<T> reply, string command, CancellationToken token, TimeSpan? timeout = null)
    {
        try
        {
            return await reply.WaitAsync(timeout ?? Reply(command), token).ConfigureAwait(false);
        }
        catch (TimeoutException exception) when (!reply.IsFaulted)
        {
            throw new TimeoutException($"Python 后端未及时确认 {command}，请刷新状态后再操作", exception);
        }
    }
}
