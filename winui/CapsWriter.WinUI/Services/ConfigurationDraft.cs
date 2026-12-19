namespace CapsWriter_WinUI.Services;

internal readonly record struct ConfigurationDraft(string Baseline, string Text, bool Unconfirmed = false)
{
    public bool NeedsRecovery(string current) => (Unconfirmed || Text != Baseline) && Text != current;

    public bool CanResume(string current, bool sameTarget) =>
        sameTarget && Baseline == current && NeedsRecovery(current);
}
