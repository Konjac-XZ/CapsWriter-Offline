using System.Text.Json;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class RecognitionModeOptionTests
{
    private static readonly string[] Dual = ["file_upload", "live_audio"];

    [Theory]
    [InlineData("file_upload", true, "文件上传")]
    [InlineData("file_upload", false, "文件上传")]
    [InlineData("live_audio", false, "实时")]
    [InlineData("live_audio", true, "实时 + 松键重识别")]
    public void SelectionRoundTripsInOneCommand(string mode, bool redecode, string label)
    {
        var options = RecognitionModeOption.ForModel(Dual, redecode);
        Assert.Equal(3, options.Count);
        var selection = Assert.Single(options, option => option.Matches(mode, redecode));
        Assert.Equal(label, selection.Label);
        var args = JsonSerializer.SerializeToElement(selection.CommandArguments("provider", "model"));
        Assert.Equal("provider", args.GetProperty("provider_id").GetString());
        Assert.Equal("model", args.GetProperty("model_id").GetString());
        Assert.Equal(mode, args.GetProperty("mode").GetString());
        if (mode == "live_audio")
            Assert.Equal(redecode, args.GetProperty("final_redecode").GetBoolean());
        else
            Assert.False(args.TryGetProperty("final_redecode", out _));
    }

    [Theory]
    [InlineData("file_upload")]
    [InlineData("live_audio")]
    public void SingleModeHasNoAlternative(string mode)
    {
        var only = Assert.Single(RecognitionModeOption.ForModel([mode], null));
        Assert.Equal(mode, only.Mode);
        Assert.Null(only.FinalRedecode);
    }

    [Fact]
    public void MissingCapabilitiesDoNotEnableRedecode()
    {
        Assert.Empty(RecognitionModeOption.ForModel(null, null));
        var options = RecognitionModeOption.ForModel(Dual, null);
        Assert.Equal(2, options.Count);
        Assert.All(options, option => Assert.Null(option.FinalRedecode));
    }
}
