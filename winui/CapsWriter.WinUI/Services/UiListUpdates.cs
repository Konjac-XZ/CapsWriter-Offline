namespace CapsWriter_WinUI.Services;

internal static class UiListUpdates
{
    // LogEntry instances are immutable and shared by snapshot and event delivery.
    public static (bool Reset, IReadOnlyList<T> Items) ReadAfter<T>(
        LinkedList<T> history, T? last, Func<T, bool> include) where T : class
    {
        List<T> items = [];
        var cursor = history.Last;
        while (cursor is not null && !ReferenceEquals(cursor.Value, last))
        {
            if (include(cursor.Value)) items.Add(cursor.Value);
            cursor = cursor.Previous;
        }
        items.Reverse();
        return (cursor is null, items);
    }

    // The rules ListView has no selection. Retain its container and scroll state
    // by updating only changed positions, even on a full sort reversal.
    public static void ReplaceChanged<T>(IList<T> rows, IReadOnlyList<T> target, Func<T, T, bool> same)
    {
        while (rows.Count > target.Count) rows.RemoveAt(rows.Count - 1);
        for (int i = 0; i < target.Count; i++)
        {
            if (i == rows.Count) rows.Add(target[i]);
            else if (!same(rows[i], target[i])) rows[i] = target[i];
        }
    }
}
