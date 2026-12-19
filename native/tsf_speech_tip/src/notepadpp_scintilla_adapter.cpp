#include "notepadpp_scintilla_adapter.h"

#include "scintilla_access.h"

#include <commctrl.h>

#include <array>
#include <utility>

namespace caps_writer::tsf {
namespace {

constexpr UINT kSciGetModEventMask = 2378;
constexpr int kScnUpdateUi = 2007;
constexpr int kScnModified = 2008;
constexpr int kScModInsertText = 0x1;
constexpr int kScModDeleteText = 0x2;
constexpr int kScUpdateSelection = 0x2;

struct ScintillaNotification {
    NMHDR header{};
    std::intptr_t position = 0;
    int ch = 0;
    int modifiers = 0;
    int modification_type = 0;
    const char* text = nullptr;
    std::intptr_t length = 0;
    std::intptr_t lines_added = 0;
    int message = 0;
    std::uintptr_t wparam = 0;
    std::intptr_t lparam = 0;
    std::intptr_t line = 0;
    int fold_level_now = 0;
    int fold_level_previous = 0;
    int margin = 0;
    int list_type = 0;
    int x = 0;
    int y = 0;
    int token = 0;
    std::intptr_t annotation_lines_added = 0;
    int updated = 0;
};

}  // namespace

struct NotepadPlusPlusScintillaAdapter::Impl {
    HWND dispatch_window = nullptr;
    HWND observer_window = nullptr;
    HWND notification_parent = nullptr;
    HWND selection_window = nullptr;
    std::intptr_t document_pointer = 0;
    UINT process_message = 0;
    std::size_t maximum_events = 0;
    std::size_t maximum_copied_text_bytes = 0;
    bool events_posted = false;
    bool desynchronized = false;
    std::vector<NotepadPlusPlusScintillaEdit> pending_edits;

    [[nodiscard]] bool HasTrackedDocument(HWND window) const noexcept {
        return IsScintillaWindow(window) &&
            static_cast<std::intptr_t>(SendMessageW(
                window, kSciGetDocPointer, 0, 0)) == document_pointer;
    }

    void PostProcessing() noexcept {
        if (events_posted || dispatch_window == nullptr) {
            return;
        }
        events_posted = PostMessageW(
            dispatch_window, process_message, 0, 0) != FALSE;
        if (!events_posted) {
            desynchronized = true;
        }
    }

    void Queue(const ScintillaNotification& notification) noexcept {
        const HWND source = notification.header.hwndFrom;
        if (source == nullptr || !HasTrackedDocument(source)) {
            return;
        }
        if (notification.header.code == kScnUpdateUi) {
            if ((notification.updated & kScUpdateSelection) != 0) {
                selection_window = source;
                PostProcessing();
            }
            return;
        }
        if (notification.header.code != kScnModified) {
            return;
        }
        if (!HasTrackedDocument(observer_window)) {
            observer_window = source;
        }
        if (source != observer_window) {
            return;
        }
        const bool inserted =
            (notification.modification_type & kScModInsertText) != 0;
        const bool deleted =
            (notification.modification_type & kScModDeleteText) != 0;
        // Styling, folding and BEFORE* notifications carry no applied text edit.
        if (!inserted && !deleted) {
            return;
        }
        if ((inserted && deleted) || notification.position < 0 ||
            notification.length <= 0 || pending_edits.size() >= maximum_events) {
            desynchronized = true;
            PostProcessing();
            return;
        }
        try {
            const std::size_t length =
                static_cast<std::size_t>(notification.length);
            NotepadPlusPlusScintillaEdit event{
                {inserted ? ScintillaTextEditKind::Insert
                          : ScintillaTextEditKind::Delete,
                 static_cast<std::size_t>(notification.position),
                 length},
                {},
                notification.lines_added,
                notification.text != nullptr &&
                    length <= maximum_copied_text_bytes};
            if (event.has_text) {
                event.text.assign(notification.text, length);
            }
            pending_edits.push_back(std::move(event));
        } catch (...) {
            desynchronized = true;
        }
        PostProcessing();
    }

    static LRESULT CALLBACK ParentSubclassProc(
        HWND window,
        UINT message,
        WPARAM wparam,
        LPARAM lparam,
        UINT_PTR subclass_id,
        DWORD_PTR reference) {
        auto* self = reinterpret_cast<Impl*>(reference);
        if (self != nullptr && message == WM_NOTIFY && lparam != 0) {
            self->Queue(
                *reinterpret_cast<const ScintillaNotification*>(lparam));
        }
        if (message == WM_NCDESTROY) {
            if (self != nullptr && self->notification_parent == window) {
                self->notification_parent = nullptr;
                self->desynchronized = true;
                self->PostProcessing();
            }
            RemoveWindowSubclass(window, ParentSubclassProc, subclass_id);
        }
        return DefSubclassProc(window, message, wparam, lparam);
    }
};

NotepadPlusPlusScintillaAdapter::NotepadPlusPlusScintillaAdapter() noexcept =
    default;

NotepadPlusPlusScintillaAdapter::~NotepadPlusPlusScintillaAdapter() {
    Detach();
}

bool NotepadPlusPlusScintillaAdapter::IsTargetProcess() noexcept {
    static const bool enabled = []() noexcept {
        std::array<wchar_t, 32768> path{};
        const DWORD length = GetModuleFileNameW(
            nullptr, path.data(), static_cast<DWORD>(path.size()));
        if (length == 0 || length >= path.size()) {
            return false;
        }
        const wchar_t* name = path.data();
        for (DWORD index = 0; index < length; ++index) {
            if (path[index] == L'\\' || path[index] == L'/') {
                name = path.data() + index + 1;
            }
        }
        return _wcsicmp(name, L"notepad++.exe") == 0;
    }();
    return enabled;
}

bool NotepadPlusPlusScintillaAdapter::Attach(
    HWND dispatch_window,
    HWND scintilla_window,
    std::intptr_t document_pointer,
    UINT process_message,
    std::size_t maximum_events,
    std::size_t maximum_copied_text_bytes) noexcept {
    Detach();
    const HWND parent = GetParent(scintilla_window);
    DWORD process_id = 0;
    const DWORD window_thread =
        GetWindowThreadProcessId(scintilla_window, &process_id);
    const DWORD parent_thread = GetWindowThreadProcessId(parent, nullptr);
    const DWORD dispatch_thread =
        GetWindowThreadProcessId(dispatch_window, nullptr);
    const LRESULT event_mask = SendMessageW(
        scintilla_window, kSciGetModEventMask, 0, 0);
    if (parent == nullptr || window_thread == 0 ||
        window_thread != parent_thread || window_thread != dispatch_thread ||
        process_id != GetCurrentProcessId() || maximum_events == 0 ||
        process_message == 0 ||
        (event_mask & (kScModInsertText | kScModDeleteText)) !=
            (kScModInsertText | kScModDeleteText)) {
        return false;
    }
    try {
        impl_ = std::make_unique<Impl>();
        impl_->dispatch_window = dispatch_window;
        impl_->observer_window = scintilla_window;
        impl_->selection_window = scintilla_window;
        impl_->document_pointer = document_pointer;
        impl_->process_message = process_message;
        impl_->maximum_events = maximum_events;
        impl_->maximum_copied_text_bytes = maximum_copied_text_bytes;
        impl_->notification_parent = parent;
        if (!SetWindowSubclass(
                parent,
                Impl::ParentSubclassProc,
                reinterpret_cast<UINT_PTR>(impl_.get()),
                reinterpret_cast<DWORD_PTR>(impl_.get()))) {
            impl_.reset();
            return false;
        }
    } catch (...) {
        impl_.reset();
        return false;
    }
    return true;
}

void NotepadPlusPlusScintillaAdapter::Detach() noexcept {
    if (impl_ != nullptr && impl_->notification_parent != nullptr) {
        RemoveWindowSubclass(
            impl_->notification_parent,
            Impl::ParentSubclassProc,
            reinterpret_cast<UINT_PTR>(impl_.get()));
    }
    impl_.reset();
}

bool NotepadPlusPlusScintillaAdapter::attached() const noexcept {
    return impl_ != nullptr && impl_->notification_parent != nullptr;
}

bool NotepadPlusPlusScintillaAdapter::HasTrackedDocument(
    HWND window) const noexcept {
    return impl_ != nullptr && impl_->HasTrackedDocument(window);
}

NotepadPlusPlusScintillaEventBatch
NotepadPlusPlusScintillaAdapter::TakeEventBatch() noexcept {
    NotepadPlusPlusScintillaEventBatch batch;
    if (impl_ == nullptr) {
        return batch;
    }
    batch.edits = std::move(impl_->pending_edits);
    batch.document_window = impl_->observer_window;
    batch.selection_window = impl_->selection_window;
    batch.desynchronized = impl_->desynchronized;
    impl_->pending_edits.clear();
    impl_->events_posted = false;
    impl_->desynchronized = false;
    return batch;
}

}  // namespace caps_writer::tsf
