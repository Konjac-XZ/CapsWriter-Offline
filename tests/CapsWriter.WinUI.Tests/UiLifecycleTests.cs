using CapsWriter_WinUI.Services;
using Xunit;

namespace CapsWriter.WinUI.Tests;

public class UiLifecycleTests
{
    [Fact]
    public void DraftRequiresUnchangedTargetAndBaselineBeforeAutosave()
    {
        ConfigurationDraft draft = new("before", "edited");
        Assert.True(draft.CanResume("before", true));
        Assert.False(draft.CanResume("before", false));
        Assert.False(draft.CanResume("new server value", true));
        Assert.False(draft.NeedsRecovery("edited"));
        Assert.False(new ConfigurationDraft("before", "before").NeedsRecovery("new"));
    }

    [Fact]
    public void LogWakeupsDoNotDuplicateHistoryAndHandleEviction()
    {
        object first = new(), second = new(), third = new();
        LinkedList<object> history = new(new[] { first, second });
        Assert.Empty(UiListUpdates.ReadAfter(history, second, _ => true).Items);
        history.RemoveFirst();
        history.AddLast(third);
        var update = UiListUpdates.ReadAfter(history, second, _ => true);
        Assert.False(update.Reset);
        Assert.Same(third, Assert.Single(update.Items));
        var evicted = UiListUpdates.ReadAfter(history, first, _ => true);
        Assert.True(evicted.Reset);
        Assert.Equal(new[] { second, third }, evicted.Items);
    }

    [Fact]
    public void ReverseSortComparesEachRowOnce()
    {
        var rows = Enumerable.Range(0, 500).ToList();
        var target = rows.AsEnumerable().Reverse().ToArray();
        int comparisons = 0;
        UiListUpdates.ReplaceChanged(rows, target, (a, b) => { comparisons++; return a == b; });
        Assert.Equal(500, comparisons);
        Assert.Equal(target, rows);
        UiListUpdates.ReplaceChanged(rows, new[] { 9, 8 }, (a, b) => a == b);
        Assert.Equal(new[] { 9, 8 }, rows);
    }

    [Fact]
    public async Task StalledAudioWorkerDoesNotBlockCaller()
    {
        using ManualResetEventSlim release = new(false);
        await using WasapiKeepAlive worker = new(() => release.Wait(TimeSpan.FromSeconds(5)));
        worker.Start();
        Task stopped = worker.StopAsync();
        try
        {
            Assert.False(stopped.IsCompleted);
        }
        finally
        {
            release.Set();
        }
        await stopped.WaitAsync(TimeSpan.FromSeconds(3));
    }
}
