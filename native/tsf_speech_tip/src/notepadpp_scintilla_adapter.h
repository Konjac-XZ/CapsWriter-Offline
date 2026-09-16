#pragma once

#include <windows.h>

#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "scintilla_tracking.h"

namespace caps_writer::tsf {

struct NotepadPlusPlusScintillaEdit {
    ScintillaTextEdit edit{};
    std::string text;
    std::intptr_t lines_added = 0;
    bool has_text = false;
};

struct NotepadPlusPlusScintillaEventBatch {
    std::vector<NotepadPlusPlusScintillaEdit> edits;
    HWND document_window = nullptr;
    HWND selection_window = nullptr;
    bool desynchronized = false;
};

class NotepadPlusPlusScintillaAdapter final {
public:
    NotepadPlusPlusScintillaAdapter() noexcept;
    ~NotepadPlusPlusScintillaAdapter();

    NotepadPlusPlusScintillaAdapter(
        const NotepadPlusPlusScintillaAdapter&) = delete;
    NotepadPlusPlusScintillaAdapter& operator=(
        const NotepadPlusPlusScintillaAdapter&) = delete;

    static bool IsTargetProcess() noexcept;

    bool Attach(
        HWND dispatch_window,
        HWND scintilla_window,
        std::intptr_t document_pointer,
        UINT process_message,
        std::size_t maximum_events,
        std::size_t maximum_copied_text_bytes) noexcept;
    void Detach() noexcept;

    [[nodiscard]] bool attached() const noexcept;
    [[nodiscard]] bool HasTrackedDocument(HWND window) const noexcept;
    [[nodiscard]] NotepadPlusPlusScintillaEventBatch TakeEventBatch() noexcept;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace caps_writer::tsf
