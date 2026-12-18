using System.Text.Json;
using Xunit;

namespace CapsWriter.Diagnostics.Tests;

public sealed class PostprocessingModelSettingTests
{
    [Fact]
    public void TranslationOffersTheSameModelsPlusFollow()
    {
        var polish = PostprocessingModelSetting.Polish;
        var translation = PostprocessingModelSetting.Translation;
        Assert.Equal("set_llm_model", polish.Command);
        Assert.Equal("set_translation_model", translation.Command);
        Assert.Equal(("跟随润色模型", ""), translation.Choices[0]);
        Assert.Equal(polish.Choices, translation.Choices.Skip(1));
        Assert.All(polish.Choices, choice => Assert.NotEmpty(choice.Model));
    }

    [Fact]
    public void OnlyTranslationAcceptsAnEmptyConfirmation()
    {
        var result = JsonSerializer.SerializeToElement(new { model = "" });
        Assert.Equal("", PostprocessingModelSetting.Translation.ReadConfirmation(result, ""));
        Assert.Throws<InvalidDataException>(() =>
            PostprocessingModelSetting.Polish.ReadConfirmation(result, ""));
    }

    [Fact]
    public void EachSettingRequiresItsOwnRequestedModel()
    {
        foreach (var setting in new[] { PostprocessingModelSetting.Polish, PostprocessingModelSetting.Translation })
        {
            const string model = "openai/mimo-v2.5";
            var confirmed = JsonSerializer.SerializeToElement(new { model });
            Assert.Equal(model, setting.ReadConfirmation(confirmed, model));
            Assert.Throws<InvalidDataException>(() =>
                setting.ReadConfirmation(confirmed, "openai/gpt-6-luna"));
            Assert.Throws<InvalidDataException>(() =>
                setting.ReadConfirmation(JsonSerializer.SerializeToElement(new { }), model));
        }
    }
}
