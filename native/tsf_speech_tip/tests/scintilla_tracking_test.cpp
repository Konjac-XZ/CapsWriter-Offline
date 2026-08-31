#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>

#include "scintilla_access.h"
#include "scintilla_tracking.h"

namespace {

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
    using caps_writer::tsf::EncodeContextSnapshot;
    using caps_writer::tsf::FindScintillaDocumentChange;
    using caps_writer::tsf::LocateScintillaCommittedText;
    using caps_writer::tsf::RebaseScintillaTrackedRange;
    using caps_writer::tsf::ScintillaByteRange;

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
    HWND window = CreateWindowExW(
        0,
        L"Scintilla",
        L"",
        0,
        0,
        0,
        0,
        0,
        HWND_MESSAGE,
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
    DestroyWindow(window);
    UnregisterClassW(L"Scintilla", window_class.hInstance);

    return 0;
}
