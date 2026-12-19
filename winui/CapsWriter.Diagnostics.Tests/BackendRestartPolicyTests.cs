using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class BackendRestartPolicyTests
{
    [Fact]
    public void BackoffIsBoundedAndManualRestartResetsIt()
    {
        FakeClock clock = new();
        BackendRestartPolicy policy = new(clock);
        policy.Started(1);

        double[] delays = Enumerable.Range(0, 7)
            .Select(_ => policy.Failed(1).TotalSeconds)
            .ToArray();

        Assert.Equal([1, 2, 4, 8, 30, 30, 30], delays);
        policy.ManualRestart();
        Assert.Equal(0, policy.FailureCount);
    }

    [Fact]
    public void StableHelloResetsBackoffAndOldGenerationIsIgnored()
    {
        FakeClock clock = new();
        BackendRestartPolicy policy = new(clock);
        policy.Started(1);
        Assert.Equal(TimeSpan.FromSeconds(1), policy.Failed(1));
        policy.Started(2);
        policy.Hello(2);
        clock.Advance(TimeSpan.FromMinutes(10));

        Assert.Equal(TimeSpan.Zero, policy.Failed(1));
        Assert.Equal(TimeSpan.FromSeconds(1), policy.Failed(2));
        Assert.Equal(1, policy.FailureCount);
        Assert.Equal(TimeSpan.FromSeconds(2), policy.Failed(2));
    }

    private sealed class FakeClock : IBackendClock
    {
        public DateTimeOffset UtcNow { get; private set; } = DateTimeOffset.UnixEpoch;

        public Task DelayAsync(TimeSpan delay, CancellationToken cancellationToken)
        {
            cancellationToken.ThrowIfCancellationRequested();
            Advance(delay);
            return Task.CompletedTask;
        }

        public void Advance(TimeSpan duration) => UtcNow += duration;
    }
}
