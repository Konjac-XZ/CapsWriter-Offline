namespace CapsWriter.Diagnostics;

// Concurrent callers share the same stop attempt. A fault must never count as
// success: the owning client retains its process handle until a retry succeeds.
public sealed class BackendStop
{
    private readonly object _gate = new();
    private Task? _attempt;

    public Task RunAsync(Func<Task> stop)
    {
        lock (_gate)
        {
            if (_attempt is { IsFaulted: false, IsCanceled: false }) return _attempt;
            TaskCompletionSource completion = new(TaskCreationOptions.RunContinuationsAsynchronously);
            _attempt = completion.Task;
            _ = CompleteAsync(stop, completion);
            return completion.Task;
        }
    }

    private static async Task CompleteAsync(Func<Task> stop, TaskCompletionSource completion)
    {
        try
        {
            await stop().ConfigureAwait(false);
            completion.TrySetResult();
        }
        catch (Exception exception)
        {
            completion.TrySetException(exception);
        }
    }
}
