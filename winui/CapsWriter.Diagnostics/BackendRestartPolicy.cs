namespace CapsWriter.Diagnostics;

public interface IBackendClock
{
    DateTimeOffset UtcNow { get; }
    Task DelayAsync(TimeSpan delay, CancellationToken cancellationToken);
}

public sealed class SystemBackendClock : IBackendClock
{
    public DateTimeOffset UtcNow => DateTimeOffset.UtcNow;

    public Task DelayAsync(TimeSpan delay, CancellationToken cancellationToken) =>
        Task.Delay(delay, cancellationToken);
}

public sealed class BackendRestartPolicy(IBackendClock clock)
{
    private static readonly int[] Delays = [1, 2, 4, 8, 30];
    private readonly IBackendClock _clock = clock;
    private DateTimeOffset? _helloAt;

    public int FailureCount { get; private set; }
    public long CurrentGeneration { get; private set; }

    public static TimeSpan DelayForFailure(int failureCount) => TimeSpan.FromSeconds(
        Delays[Math.Clamp(failureCount - 1, 0, Delays.Length - 1)]);

    public void Started(long generation)
    {
        if (generation <= CurrentGeneration)
        {
            throw new ArgumentOutOfRangeException(nameof(generation));
        }
        CurrentGeneration = generation;
        _helloAt = null;
    }

    public bool IsCurrent(long generation) => generation == CurrentGeneration;

    public void Hello(long generation)
    {
        if (IsCurrent(generation))
        {
            _helloAt = _clock.UtcNow;
        }
    }

    public TimeSpan Failed(long generation)
    {
        if (!IsCurrent(generation))
        {
            return TimeSpan.Zero;
        }
        if (_helloAt is DateTimeOffset helloAt
            && _clock.UtcNow - helloAt >= TimeSpan.FromMinutes(10))
        {
            FailureCount = 0;
        }
        _helloAt = null;
        FailureCount++;
        return DelayForFailure(FailureCount);
    }

    public void ManualRestart()
    {
        FailureCount = 0;
        _helloAt = null;
    }
}
