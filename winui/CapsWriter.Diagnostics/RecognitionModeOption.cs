namespace CapsWriter.Diagnostics;

public sealed record RecognitionModeOption(string Label, string Mode, bool? FinalRedecode = null)
{
    private static readonly RecognitionModeOption File = new("文件上传", "file_upload");
    private static readonly RecognitionModeOption Live = new("实时", "live_audio");
    private static readonly RecognitionModeOption[] FileOnly = [File];
    private static readonly RecognitionModeOption[] LiveOnly = [Live];
    private static readonly RecognitionModeOption[] Basic = [File, Live];
    private static readonly RecognitionModeOption[] WithRedecode =
        [File, Live with { FinalRedecode = false }, new("实时 + 松键重识别", "live_audio", true)];

    // Reuse each list so periodic snapshots do not reset an open dropdown.
    public static IReadOnlyList<RecognitionModeOption> ForModel(
        IReadOnlyList<string>? inputModes, bool? finalRedecode) =>
        (inputModes?.Contains("file_upload"), inputModes?.Contains("live_audio")) switch
        {
            (true, true) => finalRedecode.HasValue ? WithRedecode : Basic,
            (true, _) => FileOnly,
            (_, true) => LiveOnly,
            _ => Array.Empty<RecognitionModeOption>(),
        };

    public bool Matches(string? mode, bool? finalRedecode) =>
        Mode == mode && (!FinalRedecode.HasValue || FinalRedecode == finalRedecode);

    public object CommandArguments(string providerId, string modelId) =>
        FinalRedecode is bool enabled
            ? new { provider_id = providerId, model_id = modelId, mode = Mode, final_redecode = enabled }
            : new { provider_id = providerId, model_id = modelId, mode = Mode };
}
