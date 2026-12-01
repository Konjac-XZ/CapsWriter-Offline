using CapsWriter_WinUI.Models;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace CapsWriter_WinUI.Pages;

public sealed partial class RegexReplacementsPage : Page
{
    private readonly PythonServiceClient _client;
    private readonly DispatcherQueueTimer _refreshTimer;
    private bool _loadedRules;
    private bool _loadingRules;
    private string? _lastReadError;

    public RegexReplacementsPage()
    {
        InitializeComponent();
        _client = ((App)Application.Current).ServiceClient;
        _refreshTimer = DispatcherQueue.CreateTimer();
        _refreshTimer.Interval = TimeSpan.FromMilliseconds(750);
        _refreshTimer.Tick += async (_, _) => await RefreshRulesAsync();
    }

    private async void Page_Loaded(object sender, RoutedEventArgs e)
    {
        _refreshTimer.Start();
        await RefreshRulesAsync();
    }

    private void Page_Unloaded(object sender, RoutedEventArgs e) => _refreshTimer.Stop();

    private async void Retry_Click(object sender, RoutedEventArgs e) => await RefreshRulesAsync();

    private async Task RefreshRulesAsync()
    {
        IReadOnlyList<RegexReplacementRule>? asrBaseline = AsrEditor.CaptureCleanBaseline();
        IReadOnlyList<RegexReplacementRule>? polishBaseline = PolishEditor.CaptureCleanBaseline();
        if (_loadingRules || (_loadedRules && asrBaseline is null && polishBaseline is null))
        {
            return;
        }

        _loadingRules = true;
        RetryButton.IsEnabled = false;
        if (!_loadedRules && _lastReadError is null)
        {
            LoadStatusBar.IsOpen = true;
            LoadStatusBar.Severity = InfoBarSeverity.Informational;
            LoadStatusBar.Message = "正在读取正则替换规则…";
            RetryButton.Visibility = Visibility.Collapsed;
        }
        try
        {
            using CancellationTokenSource timeout = new(TimeSpan.FromSeconds(5));
            RegexReplacementRulesState state = await _client.GetRegexRulesAsync(timeout.Token);
            if (_loadedRules)
            {
                AsrEditor.ApplyFileRules(state.Asr, asrBaseline);
                PolishEditor.ApplyFileRules(state.Polish, polishBaseline);
            }
            else
            {
                AsrEditor.LoadRules(state.Asr);
                PolishEditor.LoadRules(state.Polish);
                _loadedRules = true;
            }
            _lastReadError = null;
            LoadStatusBar.IsOpen = false;
        }
        catch (Exception exception)
        {
            string message = exception is OperationCanceledException ? "读取超时。" : exception.Message;
            if (message != _lastReadError)
            {
                _client.ReportLocalException("regex_rules.read_failed", "读取正则替换规则失败", exception);
                _lastReadError = message;
                LoadStatusBar.Severity = InfoBarSeverity.Error;
                LoadStatusBar.Message = $"读取失败：{message}";
                RetryButton.Visibility = Visibility.Visible;
                LoadStatusBar.IsOpen = true;
            }
        }
        finally
        {
            _loadingRules = false;
            RetryButton.IsEnabled = true;
        }
    }
}
