"""Keep the current Windows process at the normal memory priority."""

import ctypes
from ctypes import wintypes

_PROCESS_MEMORY_PRIORITY = 0
_MEMORY_PRIORITY_NORMAL = 5


def ensure_normal_memory_priority() -> tuple[int, int]:
    """Return the priority before and after restoring a lowered value."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.argtypes = ()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    for api in (kernel.GetProcessInformation, kernel.SetProcessInformation):
        api.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.POINTER(wintypes.ULONG),
            wintypes.DWORD,
        )
        api.restype = wintypes.BOOL

    process = kernel.GetCurrentProcess()
    priority = wintypes.ULONG()
    size = ctypes.sizeof(priority)
    if not kernel.GetProcessInformation(
        process, _PROCESS_MEMORY_PRIORITY, ctypes.byref(priority), size
    ):
        raise ctypes.WinError(ctypes.get_last_error())

    previous = priority.value
    if previous >= _MEMORY_PRIORITY_NORMAL:
        return previous, previous

    priority.value = _MEMORY_PRIORITY_NORMAL
    if not kernel.SetProcessInformation(
        process, _PROCESS_MEMORY_PRIORITY, ctypes.byref(priority), size
    ) or not kernel.GetProcessInformation(
        process, _PROCESS_MEMORY_PRIORITY, ctypes.byref(priority), size
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    if priority.value < _MEMORY_PRIORITY_NORMAL:
        raise OSError(f"Memory priority after setting Normal is {priority.value}")
    return previous, priority.value
