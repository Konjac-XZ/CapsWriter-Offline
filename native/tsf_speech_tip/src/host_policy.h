#pragma once

#include <windows.h>
#include <cwchar>

namespace caps_writer {

inline bool MatchesBlockedProcess(const wchar_t* image, const wchar_t* entry) noexcept {
    // Only exact executable basenames are accepted; no substring or path matches.
    return entry[0] != L'\0' && wcspbrk(entry, L"\\/:") == nullptr &&
        CompareStringOrdinal(image, -1, entry, -1, TRUE) == CSTR_EQUAL;
}

inline bool IsHostBlocked() noexcept {
    // Runs outside loader lock, before constructing any service or logger.
    wchar_t path[32768]{};
    const DWORD length = GetModuleFileNameW(nullptr, path, ARRAYSIZE(path));
    if (length == 0 || length >= ARRAYSIZE(path)) return true;
    const wchar_t* image = wcsrchr(path, L'\\');
    image = image == nullptr ? path : image + 1;
    if (MatchesBlockedProcess(image, L"HPScan.exe")) return true;

    // Use the same registry view in both architectures. Bounded, allocation-free
    // reads deliberately avoid logger/STL initialization in excluded hosts.
    wchar_t entries[32768]{};
    DWORD size = sizeof(entries) - 2 * sizeof(wchar_t);
    const LSTATUS status = RegGetValueW(
        HKEY_CURRENT_USER, L"Software\\CapsWriter-Offline\\TSF",
        L"blocked_processes", RRF_RT_REG_MULTI_SZ | RRF_SUBKEY_WOW6464KEY,
        nullptr, entries, &size);
    if (status != ERROR_SUCCESS) return false;
    for (const wchar_t* entry = entries; *entry; entry += wcslen(entry) + 1) {
        if (MatchesBlockedProcess(image, entry)) return true;
    }
    return false;
}

}  // namespace caps_writer
