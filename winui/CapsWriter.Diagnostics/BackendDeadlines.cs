namespace CapsWriter.Diagnostics;

public static class BackendDeadlines
{
    public static TimeSpan Handshake => TimeSpan.FromSeconds(45);
    public static TimeSpan Write => TimeSpan.FromSeconds(5);
    public static TimeSpan Termination => TimeSpan.FromSeconds(5);

    public static TimeSpan Reply(string command) => command switch
    {
        "inspect_tsf_dll_versions" or "restart_outdated_tsf_hosts" or "reload_providers"
            or "start_personalization_learning" or "retry_latest" => TimeSpan.FromMinutes(2),
        _ => TimeSpan.FromSeconds(15),
    };

    // A late reply is discarded by the request registry. Never replay mutations here.
    public static async Task<T> AwaitReplyAsync<T>(
        Task<T> reply, string command, CancellationToken token, TimeSpan? timeout = null)
    {
        try
        {
            return await reply.WaitAsync(timeout ?? Reply(command), token).ConfigureAwait(false);
        }
        catch (TimeoutException exception) when (!reply.IsFaulted)
        {
            throw new TimeoutException($"Python 后端未及时确认 {command}，请刷新状态后再操作", exception);
        }
    }
}
