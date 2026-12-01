using CapsWriter.Diagnostics;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class LearnedRuleRefreshPolicyTests
{
    [Theory]
    [InlineData("success")]
    [InlineData("partial_failure")]
    public void CanChangeRules_AcceptsOutcomesWithAppliedEvents(string outcome)
    {
        Assert.True(LearnedRuleRefreshPolicy.CanChangeRules(outcome));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("failure")]
    [InlineData("cancelled")]
    public void CanChangeRules_RejectsOutcomesWithoutAppliedEvents(string? outcome)
    {
        Assert.False(LearnedRuleRefreshPolicy.CanChangeRules(outcome));
    }

    [Fact]
    public void GetRequestCount_AddsLookaheadWithoutExceedingLimit()
    {
        Assert.Equal(20, LearnedRuleRefreshPolicy.GetRequestCount(0, 20));
        Assert.Equal(40, LearnedRuleRefreshPolicy.GetRequestCount(20, 20));
        Assert.Equal(500, LearnedRuleRefreshPolicy.GetRequestCount(490, 20));
    }

    [Theory]
    [InlineData(0, 1, 1)]
    [InlineData(1, 2, 2)]
    [InlineData(1, 0, 0)]
    [InlineData(0, 25, 20)]
    public void GetRetainedPrefixCount_FillsFirstPageAfterRefresh(
        int previouslyLoadedCount,
        int refreshedCount,
        int expectedCount)
    {
        int[] previouslyLoaded = [.. Enumerable.Range(1, previouslyLoadedCount)];
        int[] refreshed = [.. Enumerable.Range(1, refreshedCount)];

        int retained = LearnedRuleRefreshPolicy.GetRetainedPrefixCount(
            previouslyLoaded,
            refreshed,
            pageSize: 20);

        Assert.Equal(expectedCount, retained);
    }

    [Fact]
    public void GetRetainedPrefixCount_KeepsDisplacedBoundaryItem()
    {
        int[] previouslyLoaded = [.. Enumerable.Range(1, 20)];
        int[] refreshed = [100, .. Enumerable.Range(1, 39)];

        int retained = LearnedRuleRefreshPolicy.GetRetainedPrefixCount(
            previouslyLoaded,
            refreshed,
            pageSize: 20);

        Assert.Equal(21, retained);
        Assert.Contains(20, refreshed.Take(retained));
    }

    [Fact]
    public void GetRetainedPrefixCount_DoesNotGrowAnUnchangedPrefix()
    {
        int[] previouslyLoaded = [.. Enumerable.Range(1, 30)];
        int[] refreshed = [.. Enumerable.Range(1, 40)];

        int retained = LearnedRuleRefreshPolicy.GetRetainedPrefixCount(
            previouslyLoaded,
            refreshed,
            pageSize: 20);

        Assert.Equal(30, retained);
    }
}
