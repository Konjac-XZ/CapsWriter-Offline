using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace CapsWriter_WinUI.Services;

internal static class FeedbackProcessMemory
{
    private static readonly uint CountersSize = (uint)Marshal.SizeOf<ProcessMemoryCounters>();

    internal static Dictionary<string, object?> Sample(Process process)
    {
        var fields = new Dictionary<string, object?>();
        try
        {
            fields["pid"] = process.Id;
            // The launched Process already owns a handle. A PID lookup could hit a reused PID.
            if (GetProcessMemoryInfo(process.SafeHandle, out ProcessMemoryCounters counters, CountersSize))
            {
                fields["working_set_bytes"] = (ulong)counters.WorkingSetSize;
                fields["page_fault_count"] = counters.PageFaultCount;
            }
            else
            {
                fields["win32_error"] = Marshal.GetLastPInvokeError();
            }
        }
        catch (Win32Exception exception)
        {
            fields["win32_error"] = exception.NativeErrorCode;
        }
        catch (InvalidOperationException)
        {
            fields["error"] = "process_unavailable";
        }

        fields["sampled_at_utc"] = DateTimeOffset.UtcNow;
        fields["sampled_monotonic_ms"] = FeedbackTiming.MonotonicMilliseconds(Stopwatch.GetTimestamp());
        return fields;
    }

    [DllImport("kernel32.dll", EntryPoint = "K32GetProcessMemoryInfo", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetProcessMemoryInfo(
        SafeProcessHandle process, out ProcessMemoryCounters counters, uint size);

    [StructLayout(LayoutKind.Sequential)]
    private struct ProcessMemoryCounters
    {
        public uint Size;
        public uint PageFaultCount;
        public nuint PeakWorkingSetSize;
        public nuint WorkingSetSize;
        public nuint QuotaPeakPagedPoolUsage;
        public nuint QuotaPagedPoolUsage;
        public nuint QuotaPeakNonPagedPoolUsage;
        public nuint QuotaNonPagedPoolUsage;
        public nuint PagefileUsage;
        public nuint PeakPagefileUsage;
    }
}
