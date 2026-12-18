using System.Text.Json;

namespace CapsWriter.Diagnostics;

public sealed class PostprocessingModelSetting
{
    private static readonly (string Label, string Model)[] Models =
    [
        ("GPT 6 Luna", "openai/gpt-6-luna"),
        ("Claude Haiku 5.5", "openai/claude-haiku-5-5"),
        ("Gemini 3.5 Flash Lite", "openai/gemini-3.5-flash-lite"),
        ("DeepSeek Flash", "openai/deepseek-flash"),
        ("Qwen 3.8 Flash", "openai/qwen3.8-flash"),
        ("Qwen 3.6 Flash", "openai/qwen3.6-flash"),
        ("Seed 2.0 Lite", "openai/doubao-seed-2-0-lite-260428"),
        ("MiMo V2.6 Pro", "openai/mimo-v2.6-pro"),
        ("MiMo V2.6 Flash", "openai/mimo-v2.6-flash"),
        ("MiMo V2.5 Pro", "openai/mimo-v2.5-pro"),
        ("MiMo V2.5", "openai/mimo-v2.5"),
    ];

    public static PostprocessingModelSetting Polish { get; } =
        new("润色模型", "set_llm_model", "polish_model", Models);
    public static PostprocessingModelSetting Translation { get; } =
        new("翻译模型", "set_translation_model", "translation_model", [("跟随润色模型", ""), .. Models]);

    private PostprocessingModelSetting(
        string label, string command, string logKey, (string, string)[] choices)
    {
        Label = label;
        Command = command;
        LogKey = logKey;
        Choices = Array.AsReadOnly(choices);
    }

    public string Label { get; }
    public string Command { get; }
    public string LogKey { get; }
    public IReadOnlyList<(string Label, string Model)> Choices { get; }

    public string ReadConfirmation(JsonElement result, string requested)
    {
        if (!result.TryGetProperty("model", out JsonElement confirmed)
            || confirmed.ValueKind != JsonValueKind.String
            || confirmed.GetString() != requested
            || (requested.Length == 0 && this != Translation))
        {
            throw new InvalidDataException($"Python 后端未确认{Label}设置");
        }
        return requested;
    }
}
