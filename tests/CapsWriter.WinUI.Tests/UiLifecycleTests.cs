using CapsWriter_WinUI.Services;
using Xunit;

namespace CapsWriter.WinUI.Tests;

public class UiLifecycleTests
{
    [Fact]
    public async Task SaturatedMixerReservesCallbacksAndSkipsObsoletePlays()
    {
        FeedbackQueue queue = new();
        int played = 0;
        int released = 0;
        for (int n = 0; n < 16; ++n) Assert.True(queue.TryPlay(() => played++));
        Assert.False(queue.TryPlay(() => played++));
        queue.Notify(() => { released++; queue.Close(); });
        await queue.RunAsync(() => Assert.Fail("normal callback must fit")).WaitAsync(TimeSpan.FromSeconds(2));
        Assert.Equal(1, released);
        Assert.Equal(0, played);
        Assert.False(queue.TryPlay(() => played++));
    }

    [Fact]
    public async Task LostMixerCallbacksTriggerOneReset()
    {
        FeedbackQueue queue = new();
        int resets = 0;
        for (int n = 0; n < 128; ++n) queue.Notify(() => { });
        Assert.True(queue.TryPlay(queue.Close));
        await queue.RunAsync(() => resets++).WaitAsync(TimeSpan.FromSeconds(2));
        Assert.Equal(1, resets);
    }

    [Fact]
    public void OnlyUnregisteredHotkeysPollAndGapsRequireARelease()
    {
        Assert.Null(FunctionKeyFallback.Create(true, 0, false));
        var key = FunctionKeyFallback.Create(false, 0, true)!;
        Assert.False(key.Observe(20, true));
        Assert.False(key.Observe(40, false));
        Assert.True(key.Observe(60, true));
        Assert.False(key.Observe(80, true));
        Assert.False(key.Observe(100, false));
        Assert.False(key.Observe(1600, true));
        Assert.False(key.Observe(1620, true));
        Assert.False(key.Observe(1640, false));
        Assert.True(key.Observe(1660, true));
        Assert.False(key.Observe(1680, false));
        Assert.False(key.Observe(1700, true, suppressed: true));
        Assert.False(key.Observe(1720, true));
        Assert.Equal(20u, FunctionKeyFallback.MessageAge((1L << 32) + 10, uint.MaxValue - 9));
        Assert.Equal(1600u, FunctionKeyFallback.MessageAge((1L << 32) + 10, uint.MaxValue - 1589));
    }

    [Fact]
    public async Task PlaybackSnapshotsDeleteOnlyTheirOwnCopyWhenTheHandleCloses()
    {
        string input = Path.GetTempFileName();
        try
        {
            await File.WriteAllTextAsync(input, "first");
            using var first = await PlaybackSnapshot.CopyAsync(input, CancellationToken.None);
            await File.WriteAllTextAsync(input, "second");
            using var second = await PlaybackSnapshot.CopyAsync(input, CancellationToken.None);
            Assert.NotEqual(first.Name, second.Name);
            Assert.True(File.Exists(first.Name));
            using var reader = new StreamReader(first, leaveOpen: true);
            Assert.Equal("first", await reader.ReadToEndAsync());
            first.Dispose();
            Assert.False(File.Exists(first.Name));
            Assert.True(File.Exists(second.Name));
            using var other = new StreamReader(second, leaveOpen: true);
            Assert.Equal("second", await other.ReadToEndAsync());
            Assert.Equal("second", await File.ReadAllTextAsync(input));
            Assert.Equal("audio/mpeg", PlaybackSnapshot.ContentType("sample.MP3"));
            Assert.Equal("audio/wav", PlaybackSnapshot.ContentType("sample.wav"));
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
                PlaybackSnapshot.CopyAsync(input, new CancellationToken(true)));
        }
        finally
        {
            File.Delete(input);
        }
    }

    [Fact]
    public void NavigationRetainsDisconnectedEditorsAndConflictingDrafts()
    {
        string page = Path.Combine(RepositoryLocator.FindRoot()!, "winui", "CapsWriter.WinUI",
            "Pages", "ConfigurationPage.xaml");
        var root = System.Xml.Linq.XDocument.Load(page).Root!;
        Assert.Equal("Required", root.Attribute("NavigationCacheMode")?.Value);
        Assert.Equal("Page_Loaded", root.Attribute("Loaded")?.Value);
        Assert.Equal("Page_Unloaded", root.Attribute("Unloaded")?.Value);
    }

    [Fact]
    public void DraftRequiresUnchangedTargetAndBaselineBeforeAutosave()
    {
        ConfigurationDraft draft = new("before", "edited");
        Assert.True(draft.CanResume("before", true));
        Assert.False(draft.CanResume("before", false));
        Assert.False(draft.CanResume("new server value", true));
        Assert.False(draft.NeedsRecovery("edited"));
        Assert.False(new ConfigurationDraft("before", "before").NeedsRecovery("new"));
        // Reverting B to A while B is saving must survive a late success or
        // lost acknowledgement. In either case the latest editor text wins.
        Assert.True(new ConfigurationDraft("B", "A").CanResume("B", true));
        var uncertain = new ConfigurationDraft("A", "A", Unconfirmed: true);
        Assert.True(uncertain.NeedsRecovery("B"));
        Assert.False(uncertain.CanResume("B", true));
        Assert.False(uncertain.NeedsRecovery("A"));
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
