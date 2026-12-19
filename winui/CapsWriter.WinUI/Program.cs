using System.Diagnostics;
using CapsWriter.Diagnostics;
using CapsWriter_WinUI.Services;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.Windows.AppLifecycle;

namespace CapsWriter_WinUI;

public static class Program
{
    private const string MainInstanceKey = "CapsWriter.MainInstance";
    private static AppInstance? _mainInstance;
    private static App? _application;

    // Keep the real CLR entry point synchronous. With async Task Main, the C#
    // compiler emits an unannotated <Main> wrapper, so [STAThread] does not
    // initialize COM for the WinUI thread (Clipboard then fails with 0x800401F0).
    [STAThread]
    public static void Main(string[] args)
    {
        if (args is ["--bluetooth-remote-self-test"])
        {
            BluetoothRemoteService.RunSelfTest();
            return;
        }

        ConfigureDiagnostics();
        try
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Debug,
                "winui.starting",
                "CapsWriter WinUI is starting");
            WinRT.ComWrappersSupport.InitializeComWrappers();

            AppInstance current = AppInstance.GetCurrent();
            AppActivationArguments activationArgs = current.GetActivatedEventArgs();
            _mainInstance = AppInstance.FindOrRegisterForKey(MainInstanceKey);
            if (!_mainInstance.IsCurrent)
            {
                try
                {
                    _mainInstance.RedirectActivationToAsync(activationArgs).GetAwaiter().GetResult();
                }
                catch (Exception exception)
                {
                    WinUiDiagnostics.Log(
                        DiagnosticLevel.Error,
                        "winui.secondary_activation_failed",
                        "Failed to redirect secondary activation",
                        exception: exception);
                    throw;
                }
                return;
            }

            ProcessMemoryPriority.EnsureNormal();
            _mainInstance.Activated += MainInstance_Activated;
            Application.Start(initializationParams =>
            {
                DispatcherQueueSynchronizationContext context = new(
                    DispatcherQueue.GetForCurrentThread());
                SynchronizationContext.SetSynchronizationContext(context);
                _ = initializationParams;
                _application = new App();
            });
        }
        catch (Exception exception)
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Critical,
                "winui.unhandled_main_exception",
                "CapsWriter WinUI terminated unexpectedly",
                exception: exception);
            throw;
        }
        finally
        {
            WinUiDiagnostics.Shutdown();
        }
    }

    private static void ConfigureDiagnostics()
    {
        try
        {
            WinUiDiagnostics.Configure();
        }
        catch (Exception exception)
        {
            Debug.WriteLine($"Unable to configure CapsWriter diagnostics: {exception}");
        }
        AppDomain.CurrentDomain.UnhandledException += (_, eventArgs) =>
        {
            if (eventArgs.ExceptionObject is Exception exception)
            {
                TryLogUnhandled("winui.appdomain_unhandled", exception);
            }
        };
        TaskScheduler.UnobservedTaskException += (_, eventArgs) =>
        {
            TryLogUnhandled("winui.unobserved_task_exception", eventArgs.Exception);
            eventArgs.SetObserved();
        };
    }

    private static void TryLogUnhandled(string eventName, Exception exception)
    {
        try
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Critical,
                eventName,
                "Unhandled WinUI exception",
                exception: exception);
            // A terminating AppDomain may never reach Main's finally block.
            WinUiDiagnostics.Session?.FlushAsync().Wait(TimeSpan.FromSeconds(1));
        }
        catch
        {
            Debug.WriteLine(exception);
        }
    }

    private static void MainInstance_Activated(object? sender, AppActivationArguments args)
    {
        try
        {
            _application?.ShowMainWindow();
        }
        catch (Exception exception)
        {
            WinUiDiagnostics.Log(
                DiagnosticLevel.Error,
                "winui.activation_failed",
                "Failed to activate main window",
                exception: exception);
        }
    }
}
