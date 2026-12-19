using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class BackendLifetimeTests
{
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
