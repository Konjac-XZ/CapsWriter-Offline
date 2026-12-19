namespace CapsWriter_WinUI.Services;

internal static class PlaybackSnapshot
{
    // Opening a large or remote file can itself block, even with async stream I/O.
    public static Task<FileStream> CopyAsync(string path, CancellationToken token) =>
        Task.Run(async () =>
        {
            string snapshot = Path.Combine(Path.GetTempPath(),
                $"capswriter-playback-{Guid.NewGuid():N}{Path.GetExtension(path)}");
            // The handle owns this one file, including partial copies and
            // unexpected process termination. Never sweep a shared temp folder.
            var target = new FileStream(snapshot, FileMode.CreateNew, FileAccess.ReadWrite,
                FileShare.None, 65536, FileOptions.Asynchronous | FileOptions.DeleteOnClose);
            try
            {
                await using var source = new FileStream(path, FileMode.Open, FileAccess.Read,
                    FileShare.Read | FileShare.Delete, 65536, FileOptions.Asynchronous | FileOptions.SequentialScan);
                await source.CopyToAsync(target, token);
                await target.FlushAsync(token);
                target.Position = 0;
                return target;
            }
            catch
            {
                await target.DisposeAsync();
                throw;
            }
        }, token);

    public static string ContentType(string path) =>
        Path.GetExtension(path).Equals(".mp3", StringComparison.OrdinalIgnoreCase) ? "audio/mpeg" : "audio/wav";
}
