namespace CapsWriter_WinUI.Services;

internal readonly record struct ConfigurationDraft(string Baseline, string Text)
{
    public bool NeedsRecovery(string current) => Text != Baseline && Text != current;

    public bool CanResume(string current, bool sameTarget) =>
        sameTarget && Baseline == current && NeedsRecovery(current);
}
