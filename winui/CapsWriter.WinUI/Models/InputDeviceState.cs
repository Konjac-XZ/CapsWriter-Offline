using System.Text.Json.Serialization;

namespace CapsWriter_WinUI.Models;

public sealed class InputDeviceState
{
    [JsonPropertyName("id")]
    public string Id { get; set; } = string.Empty;

    [JsonPropertyName("name")]
    public string Name { get; set; } = string.Empty;

    [JsonPropertyName("selected")]
    public bool Selected { get; set; }

    public string DisplayName => Name.Split(" (", 2, StringSplitOptions.None)[0];
}
