namespace CapsWriter.Diagnostics;

public static class LearnedRuleRefreshPolicy
{
    public static bool CanChangeRules(string? outcome) =>
        string.Equals(outcome, "success", StringComparison.Ordinal)
        || string.Equals(outcome, "partial_failure", StringComparison.Ordinal);

    public static int GetRequestCount(
        int loadedCount,
        int pageSize,
        int maximumCount = 500)
    {
        ArgumentOutOfRangeException.ThrowIfNegative(loadedCount);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(pageSize);
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(maximumCount);

        return Math.Min(
            maximumCount,
            Math.Max(pageSize, loadedCount + pageSize));
    }

    public static int GetRetainedPrefixCount(
        IReadOnlyCollection<int> previouslyLoadedIds,
        IReadOnlyList<int> refreshedIds,
        int pageSize)
    {
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(pageSize);

        int minimumCount = Math.Max(pageSize, previouslyLoadedIds.Count);
        int retainedCount = Math.Min(minimumCount, refreshedIds.Count);
        if (previouslyLoadedIds.Count == 0 || refreshedIds.Count == 0)
        {
            return retainedCount;
        }

        HashSet<int> previousIds = previouslyLoadedIds.ToHashSet();
        for (int index = 0; index < refreshedIds.Count; index++)
        {
            if (previousIds.Contains(refreshedIds[index]))
            {
                retainedCount = Math.Max(retainedCount, index + 1);
            }
        }
        return retainedCount;
    }
}
