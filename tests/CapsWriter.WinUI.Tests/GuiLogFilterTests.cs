using CapsWriter_WinUI.Services;
using Xunit;

namespace CapsWriter.WinUI.Tests;

public sealed class GuiLogFilterTests
{
    public static IEnumerable<object[]> LevelMatrix()
    {
        string[] levels = ["TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"];
        for (int threshold = 0; threshold < levels.Length; threshold++)
        {
            for (int message = 0; message < levels.Length; message++)
            {
                yield return [levels[message], levels[threshold], message >= threshold];
            }
        }
    }

    [Theory]
    [MemberData(nameof(LevelMatrix))]
    public void EveryThresholdIncludesItselfAndMoreSevereLevels(
        string level, string minimumLevel, bool expected)
    {
        Assert.Equal(expected, GuiLogFilter.IsEnabled(level, minimumLevel));
    }

    [Theory]
    [InlineData(" trace ", " INFO ", false)]
    [InlineData(" Debug ", "info", false)]
    [InlineData(" info ", " INFO ", true)]
    [InlineData(" Warning ", "info", true)]
    [InlineData(" error ", " INFO ", true)]
    [InlineData(" CrItIcAl ", " info ", true)]
    public void InfoThresholdNormalizesCaseAndSurroundingWhitespace(
        string level, string minimumLevel, bool expected)
    {
        Assert.Equal(expected, GuiLogFilter.IsEnabled(level, minimumLevel));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData(" ")]
    [InlineData("VERBOSE")]
    [InlineData("INFORMATION")]
    public void UnknownMessageLevelsUseDebugSeverity(string? level)
    {
        Assert.True(GuiLogFilter.IsEnabled(level, "TRACE"));
        Assert.True(GuiLogFilter.IsEnabled(level, "DEBUG"));
        Assert.False(GuiLogFilter.IsEnabled(level, "INFO"));
    }

    [Theory]
    [InlineData("")]
    [InlineData(" ")]
    [InlineData("VERBOSE")]
    [InlineData("INFORMATION")]
    public void UnknownThresholdsAreRejected(string minimumLevel)
    {
        Assert.Throws<ArgumentOutOfRangeException>(() => GuiLogFilter.IsEnabled("INFO", minimumLevel));
    }

    [Fact]
    public void ChangingThresholdImmediatelyChangesEligibility()
    {
        Assert.True(GuiLogFilter.IsEnabled("DEBUG", "DEBUG"));
        Assert.False(GuiLogFilter.IsEnabled("DEBUG", "INFO"));
        Assert.True(GuiLogFilter.IsEnabled("DEBUG", "TRACE"));
        Assert.True(GuiLogFilter.IsEnabled("INFO", "INFO"));
        Assert.False(GuiLogFilter.IsEnabled("INFO", "WARNING"));
        Assert.True(GuiLogFilter.IsEnabled("INFO", "INFO"));
    }
}
