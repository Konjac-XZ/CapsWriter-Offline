#pragma once

#include <cstddef>
#include <string_view>

namespace caps_writer::tsf {

inline constexpr std::size_t kTrackingMaximumRebaseUtf16Units = 16;

enum class TrackingRebaseValidation {
    Idempotent,
    Extend,
    EmptyTarget,
    NotExtension,
    TooLong,
    CrossesLine,
};

constexpr TrackingRebaseValidation ValidateTrackingRebase(
    std::wstring_view current,
    std::wstring_view target) noexcept {
    if (target.empty()) {
        return TrackingRebaseValidation::EmptyTarget;
    }
    if (target == current) {
        return TrackingRebaseValidation::Idempotent;
    }
    if (target.size() <= current.size() || !target.starts_with(current)) {
        return TrackingRebaseValidation::NotExtension;
    }
    const std::wstring_view extension = target.substr(current.size());
    if (extension.size() > kTrackingMaximumRebaseUtf16Units) {
        return TrackingRebaseValidation::TooLong;
    }
    if (extension.find(L'\r') != std::wstring_view::npos ||
        extension.find(L'\n') != std::wstring_view::npos) {
        return TrackingRebaseValidation::CrossesLine;
    }
    return TrackingRebaseValidation::Extend;
}

}  // namespace caps_writer::tsf
