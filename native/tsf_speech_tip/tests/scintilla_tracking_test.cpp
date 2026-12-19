#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>

#include "notepadpp_scintilla_adapter.h"
#include "scintilla_access.h"
#include "scintilla_tracking.h"

namespace {

constexpr UINT kTestProcessMessage = WM_APP + 1;

struct TestScintillaNotification {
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

void Check(bool condition, const char* message) {
    if (!condition) {
        std::cerr << message << '\n';
        std::exit(1);
    }
}

LRESULT CALLBACK MockScintillaWindowProc(
    HWND window,
    UINT message,
    WPARAM wparam,
    LPARAM lparam) {
    static const std::string document =
        std::string("prefix-") + "\xE4\xB8\xAD\xE6\x96\x87" + "-suffix";
    switch (message) {
        case caps_writer::tsf::kSciGetLength:
            return static_cast<LRESULT>(document.size());
        case caps_writer::tsf::kSciGetText: {
            if (lparam == 0 || wparam == 0) {
                return 0;
            }
            const std::size_t copied =
                (std::min)(document.size(), static_cast<std::size_t>(wparam - 1));
            std::memcpy(reinterpret_cast<void*>(lparam), document.data(), copied);
            reinterpret_cast<char*>(lparam)[copied] = '\0';
            return static_cast<LRESULT>(copied);
        }
        case caps_writer::tsf::kSciGetTextRangeFull: {
            auto* range = reinterpret_cast<
                caps_writer::tsf::ScintillaTextRangeFull*>(lparam);
            if (range == nullptr || range->text == nullptr || range->minimum < 0 ||
                range->maximum < range->minimum ||
                static_cast<std::size_t>(range->maximum) > document.size()) {
                return 0;
            }
            const std::size_t count = static_cast<std::size_t>(
                range->maximum - range->minimum);
            std::memcpy(
                range->text,
                document.data() + static_cast<std::size_t>(range->minimum),
                count);
            range->text[count] = '\0';
            return static_cast<LRESULT>(count);
        }
        case caps_writer::tsf::kSciGetCurrentPos:
            return 13;
        case caps_writer::tsf::kSciGetAnchor:
            return 7;
        case caps_writer::tsf::kSciGetCodePage:
            return CP_UTF8;
        case caps_writer::tsf::kSciGetDocPointer:
            return 0x1234;
        case 2378:  // SCI_GETMODEVENTMASK
            return 0x3;
        case caps_writer::tsf::kSciPositionBefore: {
            std::size_t position = (std::min)(
                static_cast<std::size_t>(wparam), document.size());
            if (position == 0) {
                return 0;
            }
            --position;
            while (position > 0 &&
                   (static_cast<unsigned char>(document[position]) & 0xC0U) ==
                       0x80U) {
                --position;
            }
            return static_cast<LRESULT>(position);
        }
        case caps_writer::tsf::kSciPositionAfter: {
            std::size_t position = (std::min)(
                static_cast<std::size_t>(wparam), document.size());
            while (position > 0 && position < document.size() &&
                   (static_cast<unsigned char>(document[position]) & 0xC0U) ==
                       0x80U) {
                --position;
            }
            if (position >= document.size()) {
                return static_cast<LRESULT>(document.size());
            }
            const unsigned char lead = static_cast<unsigned char>(document[position]);
            const std::size_t width = lead < 0x80U ? 1U : (lead < 0xE0U ? 2U : 3U);
            return static_cast<LRESULT>((std::min)(position + width, document.size()));
        }
        default:
            return DefWindowProcW(window, message, wparam, lparam);
    }
}

}  // namespace

int main() {
    using caps_writer::tsf::BuildScintillaContextPayload;
    using caps_writer::tsf::ApplyScintillaTextEdit;
    using caps_writer::tsf::ClassifyScintillaTailDeletion;
    using caps_writer::tsf::EncodeContextSnapshot;
    using caps_writer::tsf::FindScintillaDocumentChange;
    using caps_writer::tsf::LocateScintillaCommittedText;
    using caps_writer::tsf::RebaseScintillaTrackedRange;
    using caps_writer::tsf::ScintillaByteRange;
    using caps_writer::tsf::ScintillaTailRecoveryKind;
    using caps_writer::tsf::ScintillaTailRecoveryState;
    using caps_writer::tsf::ScintillaTextEdit;
    using caps_writer::tsf::ScintillaTextEditKind;
    using caps_writer::tsf::IsScintillaTailRecoveryCaretAtEnd;
    using caps_writer::tsf::SelectScintillaTailRecoveryInsertion;

    const std::string repeated = "same--same--same";
    const auto located = LocateScintillaCommittedText(repeated, "same", 10, 32);
    Check(located.has_value(), "repeated committed text was not located");
    Check(located->start == 6 && located->end == 10,
          "the occurrence ending at the caret must win");

    const auto unicode = LocateScintillaCommittedText(
        std::string("before-") + "\xE4\xB8\xAD\xE6\x96\x87" + "-after",
        "\xE4\xB8\xAD\xE6\x96\x87",
        13,
        32);
    Check(unicode.has_value() && unicode->start == 7 && unicode->end == 13,
          "UTF-8 byte positions changed");

    const auto insertion = FindScintillaDocumentChange("abcTEXTxyz", "abcTE!XTxyz");
    Check(insertion.has_value(), "insertion change was not detected");
    const auto expanded = RebaseScintillaTrackedRange(
        ScintillaByteRange{3, 7}, *insertion, 11);
    Check(expanded.start == 3 && expanded.end == 8,
          "in-range insertion must expand the tracked bytes");

    const auto before = FindScintillaDocumentChange("abcTEXT", "++abcTEXT");
    const auto shifted = RebaseScintillaTrackedRange(
        ScintillaByteRange{3, 7}, *before, 9);
    Check(shifted.start == 5 && shifted.end == 9,
          "edit before the target must shift both anchors");

    const auto replacement = FindScintillaDocumentChange("abcTEXTxyz", "abcNEWxyz");
    const auto replaced = RebaseScintillaTrackedRange(
        ScintillaByteRange{3, 7}, *replacement, 9);
    Check(replaced.start == 3 && replaced.end == 6,
          "replacement must map to the replacement bytes");

    const auto deletion = FindScintillaDocumentChange("abcTEXTxyz", "abcxyz");
    const auto deleted = RebaseScintillaTrackedRange(
        ScintillaByteRange{3, 7}, *deletion, 6);
    Check(deleted.start == 3 && deleted.end == 3,
          "real document deletion must produce an empty target");

    std::size_t event_document_size = 10;
    ScintillaByteRange event_range{3, 7};
    Check(ApplyScintillaTextEdit(
              &event_range,
              &event_document_size,
              ScintillaTextEdit{ScintillaTextEditKind::Insert, 1, 2}) &&
              event_range.start == 5 && event_range.end == 9 &&
              event_document_size == 12,
          "an exact insertion event before the range must shift both anchors");
    Check(ApplyScintillaTextEdit(
              &event_range,
              &event_document_size,
              ScintillaTextEdit{ScintillaTextEditKind::Insert, 7, 1}) &&
              event_range.start == 5 && event_range.end == 10 &&
              event_document_size == 13,
          "an exact insertion event inside the range must extend its end");

    std::size_t replacement_size = 4;
    ScintillaByteRange replacement_range{0, 4};
    Check(ApplyScintillaTextEdit(
              &replacement_range,
              &replacement_size,
              ScintillaTextEdit{ScintillaTextEditKind::Delete, 0, 4}) &&
              replacement_range.start == 0 && replacement_range.end == 0,
          "a replacement delete may temporarily collapse the range");
    Check(ApplyScintillaTextEdit(
              &replacement_range,
              &replacement_size,
              ScintillaTextEdit{ScintillaTextEditKind::Insert, 0, 5}) &&
              replacement_range.start == 5 && replacement_range.end == 5,
          "inward gravity must leave a boundary insert outside by default");
    ScintillaByteRange invalid_event_range{0, 5};
    std::size_t invalid_event_size = 4;
    Check(!ApplyScintillaTextEdit(
              &invalid_event_range,
              &invalid_event_size,
              ScintillaTextEdit{ScintillaTextEditKind::Delete, 0, 1}),
          "an invalid tracked range must force snapshot resynchronization");

    const auto terminal_deletion = FindScintillaDocumentChange(
        "prefix-sentence!", "prefix-sentence");
    Check(terminal_deletion.has_value(),
          "terminal deletion change was not detected");
    auto terminal_range = RebaseScintillaTrackedRange(
        ScintillaByteRange{7, 16}, *terminal_deletion, 15);
    Check(terminal_range.start == 7 && terminal_range.end == 15,
          "terminal deletion must first contract the inward range");

    const std::string old_utf8 =
        std::string("prefix-") + "\xE4\xB8\x80" + "-suffix";
    const std::string new_utf8 =
        std::string("prefix-") + "\xE4\xB9\x80" + "-suffix";
    const auto utf8_replacement = FindScintillaDocumentChange(
        old_utf8, new_utf8, true);
    Check(utf8_replacement.has_value(), "UTF-8 replacement was not detected");
    Check(utf8_replacement->old_start == 7 &&
              utf8_replacement->old_end == 10 &&
              utf8_replacement->new_end == 10,
          "UTF-8 change boundaries must not split a code point");
    const auto utf8_rebased = RebaseScintillaTrackedRange(
        ScintillaByteRange{7, 10}, *utf8_replacement, new_utf8.size());
    Check(utf8_rebased.start == 7 && utf8_rebased.end == 10,
          "UTF-8 replacement must preserve the complete tracked character");

    const std::string flow_sentence =
        std::string("\xE7\x94\xB1\xE4\xBA\x8E\xE7\xAF\x87\xE5\xB9\x85") +
        " Prompt Flow A " +
        "\xE5\xBD\x93\xE4\xB8\xAD\xE6\x8F\x90\xE4\xBE\x9B\xE3\x80\x82";
    std::string flow_removed = flow_sentence;
    const std::size_t flow_start = flow_removed.find("Flow");
    Check(flow_start != std::string::npos,
          "Flow fixture was not constructed");
    flow_removed.erase(flow_start, 4);
    const auto internal_eof_deletion = FindScintillaDocumentChange(
        flow_sentence, flow_removed, true);
    Check(internal_eof_deletion.has_value(),
          "internal EOF-range deletion was not detected");
    const auto eof_rebased = RebaseScintillaTrackedRange(
        ScintillaByteRange{0, flow_sentence.size()},
        *internal_eof_deletion,
        flow_removed.size());
    Check(eof_rebased.start == 0 && eof_rebased.end == flow_removed.size(),
          "an internal deletion must shrink an EOF range exactly once");
    std::wstring eof_observed;
    Check(caps_writer::tsf::DecodeScintillaBytes(
              std::string_view(flow_removed).substr(
                  eof_rebased.start, eof_rebased.end - eof_rebased.start),
              CP_UTF8,
              &eof_observed),
          "the rebased EOF range must end on a valid UTF-8 boundary");
    Check(eof_observed.ends_with(L"\u5F53\u4E2D\u63D0\u4F9B\u3002"),
          "the UTF-8 suffix after an internal deletion was truncated");

    const std::string flow_bytes = "Flow";
    const std::string appendix_bytes = "\xE9\x99\x84\xE5\xBD\x95";
    std::size_t flow_event_size = flow_sentence.size();
    ScintillaByteRange flow_event_range{0, flow_event_size};
    Check(ApplyScintillaTextEdit(
              &flow_event_range,
              &flow_event_size,
              ScintillaTextEdit{
                  ScintillaTextEditKind::Delete, flow_start, flow_bytes.size()}) &&
              ApplyScintillaTextEdit(
                  &flow_event_range,
                  &flow_event_size,
                  ScintillaTextEdit{
                      ScintillaTextEditKind::Insert,
                      flow_start,
                      appendix_bytes.size()}) &&
              flow_event_size == flow_sentence.size() - flow_bytes.size() +
                      appendix_bytes.size() &&
              flow_event_range.start == 0 &&
              flow_event_range.end == flow_event_size,
          "Flow replacement events must update the byte length exactly once");

    ScintillaTailRecoveryState punctuation{
        ScintillaTailRecoveryKind::Punctuation};
    Check(ClassifyScintillaTailDeletion(L"\u3002\u201d") ==
              ScintillaTailRecoveryKind::Punctuation,
          "terminal punctuation deletion must open a punctuation slot");
    Check(ClassifyScintillaTailDeletion(L"tail\u3002") ==
              ScintillaTailRecoveryKind::Substantive,
          "deleting real tail text must open a substantive slot");
    Check(IsScintillaTailRecoveryCaretAtEnd(15, 15, 15),
          "a collapsed caret at the right anchor must continue recovery");
    Check(!IsScintillaTailRecoveryCaretAtEnd(14, 15, 15),
          "a selection must close tail recovery");
    const auto recovered_punctuation = SelectScintillaTailRecoveryInsertion(
        punctuation, L"\uff01\u201dnext");
    Check(recovered_punctuation.accepted_units == 2 &&
              recovered_punctuation.close &&
              recovered_punctuation.terminal_seen,
          "punctuation recovery must stop before the next sentence");
    terminal_range.end += recovered_punctuation.accepted_units * 3;
    Check(terminal_range.end == 21,
          "UTF-8 terminal and closing punctuation must extend by their bytes");
    const auto rejected_plain = SelectScintillaTailRecoveryInsertion(
        punctuation, L"plain");
    Check(rejected_plain.accepted_units == 0 && rejected_plain.close,
          "punctuation recovery must not absorb ordinary following text");

    ScintillaTailRecoveryState substantive{
        ScintillaTailRecoveryKind::Substantive};
    const auto recovered_text = SelectScintillaTailRecoveryInsertion(
        substantive, L"replacement");
    Check(recovered_text.accepted_units == 11 && !recovered_text.close,
          "substantive tail replacement must remain open while typing");
    substantive.captured_units = 11;
    const auto recovered_terminal = SelectScintillaTailRecoveryInsertion(
        substantive, L"\u3002\u201dnext");
    Check(recovered_terminal.accepted_units == 2 &&
              recovered_terminal.close &&
              recovered_terminal.terminal_seen,
          "substantive recovery must include terminal closers only");
    substantive.captured_units = 16;
    const auto overflow = SelectScintillaTailRecoveryInsertion(
        substantive, L"x");
    Check(overflow.reject && overflow.accepted_units == 0,
          "the seventeenth UTF-16 unit must reject tail recovery");
    substantive.captured_units = 15;
    const auto surrogate_overflow = SelectScintillaTailRecoveryInsertion(
        substantive, L"\U0001F600");
    Check(surrogate_overflow.reject,
          "a surrogate pair must count as two UTF-16 units");

    caps_writer::tsf::ScintillaDocumentSnapshot snapshot;
    snapshot.code_page = CP_UTF8;
    snapshot.bytes =
        std::string("\xE5\x89\x8D") + "\xF0\x9F\x98\x80" + "selected" +
        "\xE5\x90\x8E";
    snapshot.anchor_position = 7;
    snapshot.current_position = 15;
    std::wstring payload;
    Check(BuildScintillaContextPayload(snapshot, 4096, 4096, &payload),
          "UTF-8 Scintilla context payload was not built");
    Check(payload == EncodeContextSnapshot(
                         L"\x524D\U0001F600", L"selected", L"\x540E", 2),
          "UTF-8 byte offsets were not converted to UTF-16 snapshot offsets");

    snapshot.anchor_position = 15;
    snapshot.current_position = 7;
    Check(BuildScintillaContextPayload(snapshot, 4096, 4096, &payload),
          "reverse selection payload was not built");
    Check(payload == EncodeContextSnapshot(
                         L"\x524D\U0001F600", L"selected", L"\x540E", 1),
          "reverse selection active end changed");

    WNDCLASSEXW window_class{};
    window_class.cbSize = sizeof(window_class);
    window_class.lpfnWndProc = MockScintillaWindowProc;
    window_class.hInstance = GetModuleHandleW(nullptr);
    window_class.lpszClassName = L"Scintilla";
    const ATOM atom = RegisterClassExW(&window_class);
    Check(atom != 0, "mock Scintilla window class was not registered");
    WNDCLASSEXW parent_class{};
    parent_class.cbSize = sizeof(parent_class);
    parent_class.lpfnWndProc = DefWindowProcW;
    parent_class.hInstance = window_class.hInstance;
    parent_class.lpszClassName = L"CapsWriterScintillaTestParent";
    const ATOM parent_atom = RegisterClassExW(&parent_class);
    Check(parent_atom != 0, "mock parent window class was not registered");
    HWND parent = CreateWindowExW(
        0,
        parent_class.lpszClassName,
        L"",
        0,
        0,
        0,
        0,
        0,
        nullptr,
        nullptr,
        parent_class.hInstance,
        nullptr);
    Check(parent != nullptr, "mock parent window was not created");
    HWND window = CreateWindowExW(
        0,
        L"Scintilla",
        L"",
        WS_CHILD,
        0,
        0,
        0,
        0,
        parent,
        nullptr,
        window_class.hInstance,
        nullptr);
    Check(window != nullptr, "mock Scintilla window was not created");
    caps_writer::tsf::ScintillaDocumentSnapshot direct;
    Check(caps_writer::tsf::ReadScintillaDocument(window, 1024, &direct),
          "Scintilla messages did not produce a document snapshot");
    Check(direct.bytes ==
              std::string("prefix-") + "\xE4\xB8\xAD\xE6\x96\x87" + "-suffix",
          "Scintilla document bytes changed");
    Check(direct.current_position == 13 && direct.anchor_position == 7,
          "Scintilla byte selection positions changed");
    Check(direct.document_pointer == 0x1234 && direct.code_page == CP_UTF8,
          "Scintilla document identity or code page changed");
    caps_writer::tsf::ScintillaDocumentSnapshot windowed;
    Check(caps_writer::tsf::ReadScintillaDocumentWindow(
              window, 7, 13, 2, 16, &windowed),
          "bounded Scintilla window was not read");
    Check(windowed.byte_offset == 5 && windowed.document_length == direct.bytes.size(),
          "bounded Scintilla window metadata changed");
    std::wstring tracked_payload;
    std::wstring tracked_text;
    Check(caps_writer::tsf::BuildScintillaTrackingPayload(
              windowed, 7, 13, 1024, &tracked_payload, &tracked_text),
          "bounded tracking payload was not built");
    Check(tracked_text == L"\x4E2D\x6587",
          "bounded UTF-8 tracking target changed");
    Check(tracked_payload == EncodeContextSnapshot(
                                 L"x-", L"\x4E2D\x6587", L"-s", 2),
          "bounded tracking surroundings changed");

    caps_writer::tsf::NotepadPlusPlusScintillaAdapter adapter;
    Check(adapter.Attach(
              parent, window, 0x1234, kTestProcessMessage, 8, 32),
          "Scintilla notification adapter did not attach");
    std::string inserted = "text";
    TestScintillaNotification notification{};
    notification.header.hwndFrom = window;
    notification.header.code = 2008;  // SCN_MODIFIED
    notification.position = 7;
    // Style and BEFOREINSERT notifications can be interleaved with edits.
    for (const int flags : {0x4, 0x400, 0x800}) {
        notification.modification_type = flags;
        SendMessageW(parent, WM_NOTIFY, 0, reinterpret_cast<LPARAM>(&notification));
    }
    notification.modification_type = 0x1;  // SC_MOD_INSERTTEXT
    notification.text = inserted.data();
    notification.length = static_cast<std::intptr_t>(inserted.size());
    SendMessageW(
        parent,
        WM_NOTIFY,
        0,
        reinterpret_cast<LPARAM>(&notification));
    inserted[0] = 'X';
    MSG posted{};
    Check(PeekMessageW(
              &posted,
              parent,
              kTestProcessMessage,
              kTestProcessMessage,
              PM_REMOVE) != FALSE,
          "Scintilla notification adapter did not defer processing");
    const auto batch = adapter.TakeEventBatch();
    Check(!batch.desynchronized && batch.edits.size() == 1,
          "Scintilla notification adapter did not queue one edit");
    Check(batch.document_window == window,
          "Scintilla notification adapter lost the document window");
    Check(batch.edits[0].edit.kind == ScintillaTextEditKind::Insert &&
              batch.edits[0].edit.position == 7 &&
              batch.edits[0].edit.length == 4 &&
              batch.edits[0].text == "text",
          "Scintilla notification adapter did not preserve the edit payload");
    adapter.Detach();
    DestroyWindow(window);
    DestroyWindow(parent);
    UnregisterClassW(L"Scintilla", window_class.hInstance);
    UnregisterClassW(parent_class.lpszClassName, parent_class.hInstance);

    return 0;
}
