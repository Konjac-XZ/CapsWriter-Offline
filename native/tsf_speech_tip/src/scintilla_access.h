#pragma once

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <string>
#include <string_view>

#include "context_snapshot.h"

namespace caps_writer::tsf {

inline constexpr UINT kSciGetLength = 2006;
inline constexpr UINT kSciGetTextRangeFull = 2039;
inline constexpr UINT kSciGetCurrentPos = 2008;
inline constexpr UINT kSciGetAnchor = 2009;
inline constexpr UINT kSciGetCodePage = 2137;
inline constexpr UINT kSciGetText = 2182;
inline constexpr UINT kSciGetDocPointer = 2357;
inline constexpr UINT kSciPositionBefore = 2417;
inline constexpr UINT kSciPositionAfter = 2418;

struct ScintillaDocumentSnapshot {
    HWND window = nullptr;
    std::intptr_t document_pointer = 0;
    UINT code_page = CP_UTF8;
    std::size_t current_position = 0;
    std::size_t anchor_position = 0;
    std::size_t document_length = 0;
    std::size_t byte_offset = 0;
    std::string bytes;
};

struct ScintillaTextRangeFull {
    std::intptr_t minimum = 0;
    std::intptr_t maximum = 0;
    char* text = nullptr;
};

inline bool IsScintillaWindow(HWND window) noexcept {
    if (window == nullptr || !IsWindow(window)) {
        return false;
    }
    wchar_t class_name[64]{};
    return GetClassNameW(window, class_name, static_cast<int>(std::size(class_name))) > 0 &&
        _wcsicmp(class_name, L"Scintilla") == 0;
}

inline HWND FocusedScintillaWindow() noexcept {
    HWND focused = GetFocus();
    return IsScintillaWindow(focused) ? focused : nullptr;
}

inline UINT NormalizeScintillaCodePage(LRESULT value) noexcept {
    const UINT code_page = value > 0 &&
        static_cast<unsigned long long>(value) <=
            std::numeric_limits<UINT>::max()
        ? static_cast<UINT>(value)
        : 0U;
    return code_page == 0 ? GetACP() : code_page;
}

inline bool ReadScintillaDocumentRange(
    HWND window,
    std::size_t requested_start,
    std::size_t requested_end,
    ScintillaDocumentSnapshot* snapshot) {
    if (snapshot == nullptr || !IsScintillaWindow(window)) {
        return false;
    }
    const LRESULT raw_length = SendMessageW(window, kSciGetLength, 0, 0);
    if (raw_length < 0) {
        return false;
    }
    const std::size_t length = static_cast<std::size_t>(raw_length);
    requested_start = std::min(requested_start, length);
    requested_end = std::min(std::max(requested_start, requested_end), length);
    std::size_t start = requested_start;
    std::size_t end = requested_end;
    if (start > 0) {
        const LRESULT boundary = SendMessageW(
            window, kSciPositionBefore, static_cast<WPARAM>(start + 1), 0);
        if (boundary >= 0) {
            start = std::min(static_cast<std::size_t>(boundary), start);
        }
    }
    if (end > 0 && end < length) {
        const LRESULT boundary = SendMessageW(
            window, kSciPositionAfter, static_cast<WPARAM>(end - 1), 0);
        if (boundary >= 0) {
            end = std::min(
                length,
                std::max(end, static_cast<std::size_t>(boundary)));
        }
    }
    std::string bytes(end - start + 1, '\0');
    ScintillaTextRangeFull range{
        static_cast<std::intptr_t>(start),
        static_cast<std::intptr_t>(end),
        bytes.data(),
    };
    const LRESULT copied = SendMessageW(
        window,
        kSciGetTextRangeFull,
        0,
        reinterpret_cast<LPARAM>(&range));
    if (copied < 0 || static_cast<std::size_t>(copied) != end - start) {
        return false;
    }
    bytes.resize(end - start);

    const LRESULT raw_current = SendMessageW(window, kSciGetCurrentPos, 0, 0);
    const LRESULT raw_anchor = SendMessageW(window, kSciGetAnchor, 0, 0);
    if (raw_current < 0 || raw_anchor < 0) {
        return false;
    }
    snapshot->window = window;
    snapshot->document_pointer = static_cast<std::intptr_t>(
        SendMessageW(window, kSciGetDocPointer, 0, 0));
    snapshot->code_page = NormalizeScintillaCodePage(
        SendMessageW(window, kSciGetCodePage, 0, 0));
    snapshot->current_position = std::min(
        static_cast<std::size_t>(raw_current), length);
    snapshot->anchor_position = std::min(
        static_cast<std::size_t>(raw_anchor), length);
    snapshot->document_length = length;
    snapshot->byte_offset = start;
    snapshot->bytes = std::move(bytes);
    return snapshot->document_pointer != 0;
}

inline bool ReadScintillaDocument(
    HWND window,
    std::size_t maximum_bytes,
    ScintillaDocumentSnapshot* snapshot) {
    if (snapshot == nullptr || !IsScintillaWindow(window)) {
        return false;
    }
    const LRESULT raw_length = SendMessageW(window, kSciGetLength, 0, 0);
    if (raw_length < 0 ||
        static_cast<unsigned long long>(raw_length) > maximum_bytes) {
        return false;
    }
    return ReadScintillaDocumentRange(
        window, 0, static_cast<std::size_t>(raw_length), snapshot);
}

inline bool ReadScintillaDocumentWindow(
    HWND window,
    std::size_t target_start,
    std::size_t target_end,
    std::size_t surrounding_bytes,
    std::size_t maximum_target_bytes,
    ScintillaDocumentSnapshot* snapshot) {
    if (snapshot == nullptr || !IsScintillaWindow(window)) {
        return false;
    }
    const LRESULT raw_length = SendMessageW(window, kSciGetLength, 0, 0);
    if (raw_length < 0) {
        return false;
    }
    const std::size_t length = static_cast<std::size_t>(raw_length);
    target_start = std::min(target_start, length);
    target_end = std::min(std::max(target_start, target_end), length);
    if (target_end - target_start > maximum_target_bytes) {
        return false;
    }
    const std::size_t start = target_start > surrounding_bytes
        ? target_start - surrounding_bytes
        : 0;
    const std::size_t end = surrounding_bytes > length - target_end
        ? length
        : target_end + surrounding_bytes;
    return ReadScintillaDocumentRange(window, start, end, snapshot);
}

inline bool DecodeScintillaBytes(
    std::string_view bytes,
    UINT code_page,
    std::wstring* text) {
    if (text == nullptr) {
        return false;
    }
    text->clear();
    if (bytes.empty()) {
        return true;
    }
    const DWORD flags = code_page == CP_UTF8 ? MB_ERR_INVALID_CHARS : 0;
    const int required = MultiByteToWideChar(
        code_page,
        flags,
        bytes.data(),
        static_cast<int>(bytes.size()),
        nullptr,
        0);
    if (required <= 0) {
        return false;
    }
    text->resize(static_cast<std::size_t>(required));
    return MultiByteToWideChar(
               code_page,
               flags,
               bytes.data(),
               static_cast<int>(bytes.size()),
               text->data(),
               required) == required;
}

inline bool EncodeScintillaText(
    std::wstring_view text,
    UINT code_page,
    std::string* bytes) {
    if (bytes == nullptr) {
        return false;
    }
    bytes->clear();
    if (text.empty()) {
        return true;
    }
    const DWORD flags = code_page == CP_UTF8 ? WC_ERR_INVALID_CHARS : 0;
    const int required = WideCharToMultiByte(
        code_page,
        flags,
        text.data(),
        static_cast<int>(text.size()),
        nullptr,
        0,
        nullptr,
        nullptr);
    if (required <= 0) {
        return false;
    }
    bytes->resize(static_cast<std::size_t>(required));
    return WideCharToMultiByte(
               code_page,
               flags,
               text.data(),
               static_cast<int>(text.size()),
               bytes->data(),
               required,
               nullptr,
               nullptr) == required;
}

inline bool BuildScintillaContextPayload(
    const ScintillaDocumentSnapshot& snapshot,
    std::size_t surrounding_characters,
    std::size_t maximum_selection_characters,
    std::wstring* payload) {
    if (payload == nullptr) {
        return false;
    }
    const std::size_t selection_start = std::min(
        snapshot.current_position, snapshot.anchor_position);
    const std::size_t selection_end = std::max(
        snapshot.current_position, snapshot.anchor_position);
    if (selection_start < snapshot.byte_offset ||
        selection_end - snapshot.byte_offset > snapshot.bytes.size()) {
        return false;
    }
    const std::size_t local_start = selection_start - snapshot.byte_offset;
    const std::size_t local_end = selection_end - snapshot.byte_offset;
    std::wstring prefix;
    std::wstring selection;
    std::wstring suffix;
    if (!DecodeScintillaBytes(
            std::string_view(snapshot.bytes).substr(0, local_start),
            snapshot.code_page,
            &prefix) ||
        !DecodeScintillaBytes(
            std::string_view(snapshot.bytes).substr(
                local_start, local_end - local_start),
            snapshot.code_page,
            &selection) ||
        !DecodeScintillaBytes(
            std::string_view(snapshot.bytes).substr(local_end),
            snapshot.code_page,
            &suffix)) {
        return false;
    }
    if (prefix.size() > surrounding_characters) {
        prefix.erase(0, prefix.size() - surrounding_characters);
    }
    if (suffix.size() > surrounding_characters) {
        suffix.resize(surrounding_characters);
    }
    if (selection.size() > maximum_selection_characters) {
        if (snapshot.current_position <= snapshot.anchor_position) {
            selection.resize(maximum_selection_characters);
        } else {
            selection.erase(0, selection.size() - maximum_selection_characters);
        }
    }
    const unsigned long active_end =
        snapshot.current_position <= snapshot.anchor_position ? 1UL : 2UL;
    *payload = EncodeContextSnapshot(prefix, selection, suffix, active_end);
    return true;
}

inline bool BuildScintillaTrackingPayload(
    const ScintillaDocumentSnapshot& snapshot,
    std::size_t tracked_start,
    std::size_t tracked_end,
    std::size_t surrounding_characters,
    std::wstring* payload,
    std::wstring* tracked_text) {
    if (tracked_start > tracked_end || tracked_start < snapshot.byte_offset ||
        tracked_end - snapshot.byte_offset > snapshot.bytes.size() ||
        payload == nullptr || tracked_text == nullptr) {
        return false;
    }
    const std::size_t local_start = tracked_start - snapshot.byte_offset;
    const std::size_t local_end = tracked_end - snapshot.byte_offset;
    std::wstring prefix;
    std::wstring suffix;
    if (!DecodeScintillaBytes(
            std::string_view(snapshot.bytes).substr(0, local_start),
            snapshot.code_page,
            &prefix) ||
        !DecodeScintillaBytes(
            std::string_view(snapshot.bytes).substr(
                local_start, local_end - local_start),
            snapshot.code_page,
            tracked_text) ||
        !DecodeScintillaBytes(
            std::string_view(snapshot.bytes).substr(local_end),
            snapshot.code_page,
            &suffix)) {
        return false;
    }
    if (prefix.size() > surrounding_characters) {
        prefix.erase(0, prefix.size() - surrounding_characters);
    }
    if (suffix.size() > surrounding_characters) {
        suffix.resize(surrounding_characters);
    }
    *payload = EncodeContextSnapshot(prefix, *tracked_text, suffix, 2UL);
    return true;
}

}  // namespace caps_writer::tsf
