#pragma once

#include <cstddef>
#include <string_view>

namespace caps_writer::tsf {

constexpr std::size_t kMaximumTrackingTailPunctuationUnits = 4;

constexpr bool IsTrackingSentencePunctuation(wchar_t value) noexcept {
    switch (value) {
        case L'.':
        case L',':
        case L'!':
        case L'?':
        case L':':
        case L';':
        case L'\u3002':
        case L'\uff0c':
        case L'\uff01':
        case L'\uff1f':
        case L'\uff1a':
        case L'\uff1b':
        case L'\u2026':
            return true;
        default:
            return false;
    }
}

constexpr bool IsTrackingClosingPunctuation(wchar_t value) noexcept {
    switch (value) {
        case L'"':
        case L'\'':
        case L'\u201d':
        case L'\u2019':
        case L'\u300d':
        case L'\u300f':
        case L'\u3011':
        case L'\uff09':
        case L'\u300b':
            return true;
        default:
            return false;
    }
}

constexpr bool IsTrackingTailPunctuation(wchar_t value) noexcept {
    return IsTrackingSentencePunctuation(value) ||
        IsTrackingClosingPunctuation(value);
}

constexpr std::wstring_view StripTrackingTailPunctuation(
    std::wstring_view text) noexcept {
    while (!text.empty() && IsTrackingTailPunctuation(text.back())) {
        text.remove_suffix(1);
    }
    return text;
}

constexpr bool IsTrackingTailPunctuationDeletion(
    std::wstring_view previous,
    std::wstring_view current) noexcept {
    return current == StripTrackingTailPunctuation(previous) &&
        current.size() < previous.size();
}

constexpr std::size_t SelectTrackingTailPunctuationExtension(
    std::wstring_view tracked,
    std::wstring_view current_range,
    std::wstring_view following) noexcept {
    if (current_range.empty() || following.empty() ||
        IsTrackingTailPunctuation(current_range.back())) {
        return 0;
    }
    const auto tracked_body = StripTrackingTailPunctuation(tracked);
    if (current_range != tracked && current_range != tracked_body) {
        return 0;
    }
    if (!IsTrackingSentencePunctuation(following.front())) {
        return 0;
    }
    std::size_t extension = 1;
    while (extension < following.size() &&
           extension < kMaximumTrackingTailPunctuationUnits &&
           IsTrackingClosingPunctuation(following[extension])) {
        ++extension;
    }
    return extension;
}

}  // namespace caps_writer::tsf
