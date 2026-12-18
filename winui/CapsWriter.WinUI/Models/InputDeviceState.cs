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

    public string DisplayName
    {
        get
        {
            int end = Name.IndexOf(" (", StringComparison.Ordinal);
            return end > 0 ? Name[..end] : Name;
        }
    }

    internal static string[] TrayLabels(IReadOnlyList<InputDeviceState> devices)
    {
        var groups = devices.ToLookup(device => device.DisplayName, StringComparer.OrdinalIgnoreCase);
        HashSet<string> used = new(StringComparer.OrdinalIgnoreCase);
        string[] labels = new string[devices.Count];
        for (int index = 0; index < devices.Count; index++)
        {
            InputDeviceState device = devices[index];
            string shortName = device.DisplayName;
            string name = groups[shortName].Count() > 1 ? device.Name : shortName;
            string label = name;
            for (int suffix = 2; !used.Add(label); suffix++)
            {
                label = $"{name} #{suffix}";
            }
            labels[index] = label;
        }
        return labels;
    }
}
