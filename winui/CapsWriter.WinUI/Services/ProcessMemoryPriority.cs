using System.ComponentModel;
using System.Runtime.InteropServices;
using CapsWriter.Diagnostics;

namespace CapsWriter_WinUI.Services;

internal static class ProcessMemoryPriority
{
    private const int ProcessMemoryPriorityClass = 0;
    private const uint Normal = 5;
    private const uint InformationSize = sizeof(uint);

    internal static void EnsureNormal()
    {
        try
        {
            nint process = GetCurrentProcess();
            uint previous = ReadPriority(process);
            uint current = previous;
            if (previous < Normal)
            {
                uint target = Normal;
                if (!SetProcessInformation(process, ProcessMemoryPriorityClass, ref target, InformationSize))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                }
                current = ReadPriority(process);
                if (current < Normal)
                {
                    throw new InvalidOperationException($"Memory priority after setting Normal is {current}");
                }
            }

            WinUiDiagnostics.Log(previous == current ? DiagnosticLevel.Debug : DiagnosticLevel.Info,
                "process.memory_priority_checked", "已检查 WinUI 内存优先级", new Dictionary<string, object?>
                {
                    ["previous"] = previous,
                    ["current"] = current,
                });
        }
        catch (Exception exception) when (exception is Win32Exception or InvalidOperationException or EntryPointNotFoundException)
        {
            WinUiDiagnostics.Log(DiagnosticLevel.Warning,
                "process.memory_priority_check_failed", "无法检查或恢复 WinUI 内存优先级", exception: exception);
        }
    }

    private static uint ReadPriority(nint process)
    {
        if (!GetProcessInformation(process, ProcessMemoryPriorityClass, out uint priority, InformationSize))
        {
            throw new Win32Exception(Marshal.GetLastWin32Error());
        }
        return priority;
    }

    [DllImport("kernel32.dll")]
    private static extern nint GetCurrentProcess();

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetProcessInformation(nint process, int informationClass, out uint priority, uint size);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool SetProcessInformation(nint process, int informationClass, ref uint priority, uint size);
}
