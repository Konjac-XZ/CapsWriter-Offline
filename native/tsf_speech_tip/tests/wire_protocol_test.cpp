#include "protocol.h"

#include <filesystem>
#include <fstream>
#include <iomanip>
#include <sstream>

using namespace caps_writer::tsf;

// The transport writes the packed header and UTF-16 buffer verbatim.
static bool Check(std::istream& input, std::uint16_t operation,
                  std::uint32_t status, const std::wstring& text) {
    FrameHeader header{kMagic, kVersion, operation, 0x0102030405060708ULL,
        {0x33, 0x22, 0x11, 0, 0x55, 0x44, 0x77, 0x66,
         0x88, 0x99, 0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff},
        static_cast<std::uint32_t>(text.size() * sizeof(wchar_t)), status};
    std::string bytes(reinterpret_cast<const char*>(&header), sizeof(header));
    bytes.append(reinterpret_cast<const char*>(text.data()), header.text_bytes);
    std::ostringstream encoded;
    encoded << std::hex << std::setfill('0');
    for (unsigned char byte : bytes) {
        encoded << std::setw(2) << static_cast<unsigned>(byte);
    }
    std::string line;
    return (input >> line) && line == encoded.str();
}

int wmain(int argc, wchar_t** argv) {
    if (argc != 2) return 1;
    std::ifstream file{std::filesystem::path(argv[1])};
    const auto ack = static_cast<std::uint16_t>(Operation::AckFlag) |
                     static_cast<std::uint16_t>(Operation::QueryWorkspaceSymbolContext);
    std::string extra;
    return Check(file, static_cast<std::uint16_t>(Operation::Begin),
                 static_cast<std::uint32_t>(CompositionStyle::Polishing), L"\u4e2d\U0001f3a4") &&
           Check(file, ack, static_cast<std::uint32_t>(Status::EditSessionTimeout), L"") &&
           !(file >> extra) ? 0 : 1;
}
