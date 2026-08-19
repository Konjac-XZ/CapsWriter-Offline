using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class LearnedPreferenceRefreshPolicyTests
{
    [Theory]
    [InlineData("success")]
    [InlineData("partial_failure")]
    public void CanChangePreferences_AcceptsOutcomesWithAppliedEvents(string outcome)
    {
        Assert.True(LearnedPreferenceRefreshPolicy.CanChangePreferences(outcome));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("failure")]
    [InlineData("cancelled")]
    public void CanChangePreferences_RejectsOutcomesWithoutAppliedEvents(string? outcome)
    {
        Assert.False(LearnedPreferenceRefreshPolicy.CanChangePreferences(outcome));
    }

    [Fact]
    public void GetRequestCount_AddsLookaheadWithoutExceedingLimit()
    {
        Assert.Equal(20, LearnedPreferenceRefreshPolicy.GetRequestCount(0, 20));
        Assert.Equal(40, LearnedPreferenceRefreshPolicy.GetRequestCount(20, 20));
        Assert.Equal(500, LearnedPreferenceRefreshPolicy.GetRequestCount(490, 20));
    }

    [Fact]
    public void GetRetainedPrefixCount_KeepsDisplacedBoundaryItem()
    {
        int[] previouslyLoaded = [.. Enumerable.Range(1, 20)];
        int[] refreshed = [100, .. Enumerable.Range(1, 39)];

        int retained = LearnedPreferenceRefreshPolicy.GetRetainedPrefixCount(
            previouslyLoaded,
            refreshed,
            minimumCount: previouslyLoaded.Length);

        Assert.Equal(21, retained);
        Assert.Contains(20, refreshed.Take(retained));
    }

    [Fact]
    public void GetRetainedPrefixCount_DoesNotGrowAnUnchangedPrefix()
    {
        int[] previouslyLoaded = [.. Enumerable.Range(1, 20)];
        int[] refreshed = [.. Enumerable.Range(1, 40)];

        int retained = LearnedPreferenceRefreshPolicy.GetRetainedPrefixCount(
            previouslyLoaded,
            refreshed,
            minimumCount: previouslyLoaded.Length);

        Assert.Equal(20, retained);
    }
}
