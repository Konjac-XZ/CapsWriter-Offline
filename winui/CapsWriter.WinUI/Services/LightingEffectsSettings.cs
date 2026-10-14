using Windows.Storage;

namespace CapsWriter_WinUI.Services;

public sealed record LightingEffectsPreferences(
    bool Enabled = true,
    double Brightness = 100,
    double Width = 128,
    double FadeSpeed = 1,
    double StageSpeed = 1);

public sealed class LightingEffectsSettings
{
    private const string Key = "LightingEffects";
    public LightingEffectsPreferences Current { get; private set; }
    public event EventHandler? Changed;

    public LightingEffectsSettings()
    {
        string? saved = ApplicationData.Current.LocalSettings.Values[Key] as string;
        try
        {
            Current = saved is null ? new() : Normalize(
                System.Text.Json.JsonSerializer.Deserialize<LightingEffectsPreferences>(saved) ?? new());
        }
        catch (System.Text.Json.JsonException)
        {
            Current = new();
        }
    }

    public void Update(LightingEffectsPreferences preferences)
    {
        preferences = Normalize(preferences);
        if (preferences == Current) return;
        ApplicationData.Current.LocalSettings.Values[Key] =
            System.Text.Json.JsonSerializer.Serialize(preferences);
        Current = preferences;
        Changed?.Invoke(this, EventArgs.Empty);
    }

    private static LightingEffectsPreferences Normalize(LightingEffectsPreferences value) => value with
    {
        Brightness = Clamp(value.Brightness, 20, 100, 100),
        Width = Clamp(value.Width, 32, 256, 128),
        FadeSpeed = Clamp(value.FadeSpeed, 0.5, 3, 1),
        StageSpeed = Clamp(value.StageSpeed, 0.5, 3, 1),
    };

    private static double Clamp(double value, double minimum, double maximum, double fallback) =>
        double.IsFinite(value) ? Math.Clamp(value, minimum, maximum) : fallback;
}
