using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class BackendLifetimeTests
{
    [Fact]
    public async Task CancelledQueuedCommandNeverWritesOrRestarts()
    {
        using SemaphoreSlim gate = new(0, 1);
        using CancellationTokenSource caller = new();
        Task request = BackendDeadlines.WriteLineAsync(gate,
            _ => throw new InvalidOperationException(), caller.Token, CancellationToken.None,
            _ => Assert.Fail("No write started"));
        caller.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => request);
        Assert.Equal(0, gate.CurrentCount);
    }

    [Fact]
    public async Task CancelledCallerDoesNotInterruptLineOrRestartHealthyWriter()
    {
        using SemaphoreSlim gate = new(1, 1);
        using CancellationTokenSource caller = new();
        bool flushed = false;
        Task request = BackendDeadlines.WriteLineAsync(gate, async io =>
        {
            caller.Cancel();
            await Task.Yield();
            io.ThrowIfCancellationRequested();
            flushed = true;
        }, caller.Token, CancellationToken.None, _ => Assert.Fail("Healthy writer"));
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => request);
        Assert.True(flushed);
        Assert.Equal(1, gate.CurrentCount);
    }

    [Fact]
    public async Task CancelledCallerCannotDisarmBlockedWriterWatchdog()
    {
        using SemaphoreSlim gate = new(1, 1);
        using CancellationTokenSource caller = new();
        TaskCompletionSource blocked = new(TaskCreationOptions.RunContinuationsAsynchronously);
        int failures = 0;
        Task request = BackendDeadlines.WriteLineAsync(gate, _ =>
        {
            caller.Cancel();
            return blocked.Task;
        }, caller.Token, CancellationToken.None, _ => failures++, TimeSpan.FromSeconds(1));
        try
        {
            await Assert.ThrowsAsync<TimeoutException>(() => request.WaitAsync(TimeSpan.FromSeconds(4)));
            Assert.Equal(1, failures);
            Assert.Equal(0, gate.CurrentCount);
        }
        finally
        {
            blocked.SetResult();
            Assert.True(await gate.WaitAsync(TimeSpan.FromSeconds(2)));
        }
    }

    [Fact]
    public async Task MissingReplyTimesOutAndLateReplyCannotChangeResult()
    {
        TaskCompletionSource<int> source = new(TaskCreationOptions.RunContinuationsAsynchronously);
        Task<int> request = BackendDeadlines.AwaitReplyAsync(
            source.Task, "set_llm_prompt", CancellationToken.None, TimeSpan.Zero);
        TimeoutException error = await Assert.ThrowsAsync<TimeoutException>(() => request);
        Assert.Contains("set_llm_prompt", error.Message);
        source.SetResult(42);
        Assert.True(request.IsFaulted);
        Assert.True(BackendDeadlines.Reply("restart_outdated_tsf_hosts") > BackendDeadlines.Reply("get_configuration"));
    }

    [Fact]
    public async Task GenerationCancellationBeatsReplyDeadline()
    {
        using CancellationTokenSource lifetime = new();
        TaskCompletionSource<int> source = new();
        Task<int> request = BackendDeadlines.AwaitReplyAsync(source.Task, "get_configuration", lifetime.Token);
        lifetime.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => request);
    }

    [Fact]
    public async Task FailedStopCanRetryAndConcurrentWaitersSeeTheSameFailure()
    {
        BackendStop stop = new();
        TaskCompletionSource attempt = new(TaskCreationOptions.RunContinuationsAsynchronously);
        Task first = stop.RunAsync(() => attempt.Task);
        Assert.Same(first, stop.RunAsync(() => throw new InvalidOperationException()));
        attempt.SetException(new System.ComponentModel.Win32Exception());
        await Assert.ThrowsAsync<System.ComponentModel.Win32Exception>(() => first);
        Task retry = stop.RunAsync(() => Task.CompletedTask);
        await retry;
        Assert.Same(retry, stop.RunAsync(() => throw new InvalidOperationException()));
    }
}
