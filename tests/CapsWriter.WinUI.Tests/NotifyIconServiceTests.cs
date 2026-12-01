using System.Diagnostics;
using System.Runtime.InteropServices;
using CapsWriter_WinUI.Services;
using Xunit;

namespace CapsWriter.WinUI.Tests;

public sealed class NotifyIconServiceTests
{
    [Fact]
    public void LostIconRecoversFromTaskbarMessageTimerAndReactivation()
    {
        // Exercise real user32/shell32 registration on one thread with its own
        // message pump. No Explorer restart or changes to the running app needed.
        using NotifyIconService service = new(IntPtr.Zero, () => []);
        IntPtr window = FindWindow($"CapsWriter.NotifyIcon.{Environment.ProcessId}", null);
        Assert.NotEqual(IntPtr.Zero, window);
        bool topLevel = false;
        EnumWindows((candidate, _) =>
        {
            topLevel |= candidate == window;
            return true;
        }, IntPtr.Zero);
        Assert.True(topLevel, "The tray window must be eligible for TaskbarCreated broadcasts.");

        IconIdentifier identifier = new()
        {
            Size = (uint)Marshal.SizeOf<IconIdentifier>(), Window = window, Id = 1,
        };
        Assert.Equal(0, Shell_NotifyIconGetRect(ref identifier, out _));

        DeleteIcon(window);
        SendMessage(window, RegisterWindowMessage("TaskbarCreated"), IntPtr.Zero, IntPtr.Zero);
        Assert.Equal(0, Shell_NotifyIconGetRect(ref identifier, out _));
        // Duplicate creation notifications must preserve the existing registration.
        SendMessage(window, RegisterWindowMessage("TaskbarCreated"), IntPtr.Zero, IntPtr.Zero);
        Assert.Equal(0, Shell_NotifyIconGetRect(ref identifier, out _));

        DeleteIcon(window);
        Stopwatch timeout = Stopwatch.StartNew();
        while (Shell_NotifyIconGetRect(ref identifier, out _) != 0 && timeout.Elapsed < TimeSpan.FromSeconds(8))
        {
            while (PeekMessage(out NativeMessage message, window, 0, 0, 1))
            {
                DispatchMessage(ref message);
            }
            Thread.Sleep(20);
        }
        Assert.Equal(0, Shell_NotifyIconGetRect(ref identifier, out _));

        DeleteIcon(window);
        service.EnsureIcon();
        Assert.Equal(0, Shell_NotifyIconGetRect(ref identifier, out _));
        service.Dispose();
        service.EnsureIcon();
        Assert.NotEqual(0, Shell_NotifyIconGetRect(ref identifier, out _));
        Assert.Equal(IntPtr.Zero, FindWindow($"CapsWriter.NotifyIcon.{Environment.ProcessId}", null));
    }

    private static void DeleteIcon(IntPtr window)
    {
        // NIM_DELETE reads only cbSize, hWnd and uID; allocate the full native
        // NOTIFYICONDATAW size, with the remaining fields zero initialized.
        int size = IntPtr.Size == 8 ? 976 : 956;
        IntPtr data = Marshal.AllocHGlobal(size);
        try
        {
            Marshal.Copy(new byte[size], 0, data, size);
            Marshal.WriteInt32(data, size);
            Marshal.WriteIntPtr(data, IntPtr.Size == 8 ? 8 : 4, window);
            Marshal.WriteInt32(data, IntPtr.Size == 8 ? 16 : 8, 1);
            Assert.True(Shell_NotifyIcon(2, data));
            IconIdentifier identifier = new()
            {
                Size = (uint)Marshal.SizeOf<IconIdentifier>(), Window = window, Id = 1,
            };
            Assert.NotEqual(0, Shell_NotifyIconGetRect(ref identifier, out _));
        }
        finally
        {
            Marshal.FreeHGlobal(data);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct IconIdentifier
    {
        public uint Size;
        public IntPtr Window;
        public uint Id;
        public Guid Guid;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    private struct NativeMessage
    {
        public IntPtr Window;
        public uint Message;
        public nuint WParam;
        public nint LParam;
        public uint Time;
        public int X, Y;
        public uint Private;
    }

    private delegate bool EnumWindowCallback(IntPtr window, IntPtr parameter);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindow(string className, string? title);
    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool EnumWindows(EnumWindowCallback callback, IntPtr parameter);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern uint RegisterWindowMessage(string name);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr SendMessage(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool PeekMessage(out NativeMessage message, IntPtr window, uint min, uint max, uint remove);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr DispatchMessage(ref NativeMessage message);
    [DllImport("shell32.dll", EntryPoint = "Shell_NotifyIconW")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool Shell_NotifyIcon(uint action, IntPtr data);
    [DllImport("shell32.dll")]
    private static extern int Shell_NotifyIconGetRect(ref IconIdentifier identifier, out Rect rect);
}
