#include "diagnostic_log.h"

#include <objbase.h>

#include <algorithm>
#include <array>
#include <cstdio>
#include <cwctype>
#include <limits>
#include <map>
#include <sstream>
#include <system_error>

namespace caps_writer::diagnostics {
namespace {

constexpr std::uint64_t kRetentionMaximumBytes = 64ULL * 1024ULL * 1024ULL;
constexpr std::uint64_t kRetentionLowWaterBytes = 56ULL * 1024ULL * 1024ULL;
constexpr bool kJsonlLoggingEnabled = false;
constexpr auto kRetentionMaximumAge = std::chrono::hours(24 * 7);
constexpr std::size_t kMaximumFallbackBytes = 4 * 1024;
constexpr std::size_t kMaximumExceptionChain = 8;

std::string WideToUtf8(std::wstring_view value) {
    if (value.empty()) {
        return {};
    }
    const int required = WideCharToMultiByte(
        CP_UTF8, WC_ERR_INVALID_CHARS, value.data(),
        static_cast<int>(value.size()), nullptr, 0, nullptr, nullptr);
    if (required <= 0) {
        return "<invalid utf-16>";
    }
    std::string result(static_cast<std::size_t>(required), '\0');
    WideCharToMultiByte(
        CP_UTF8, WC_ERR_INVALID_CHARS, value.data(),
        static_cast<int>(value.size()), result.data(), required, nullptr, nullptr);
    return result;
}

std::wstring Utf8ToWide(std::string_view value) {
    if (value.empty()) {
        return {};
    }
    const int required = MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, value.data(),
        static_cast<int>(value.size()), nullptr, 0);
    if (required <= 0) {
        return L"<invalid utf-8>";
    }
    std::wstring result(static_cast<std::size_t>(required), L'\0');
    MultiByteToWideChar(
        CP_UTF8, MB_ERR_INVALID_CHARS, value.data(),
        static_cast<int>(value.size()), result.data(), required);
    return result;
}

std::size_t Utf8SequenceLength(std::string_view value, std::size_t index) {
    const auto first = static_cast<unsigned char>(value[index]);
    std::size_t length = 0;
    std::uint32_t code_point = 0;
    if (first >= 0xc2 && first <= 0xdf) {
        length = 2;
        code_point = first & 0x1fU;
    } else if (first >= 0xe0 && first <= 0xef) {
        length = 3;
        code_point = first & 0x0fU;
    } else if (first >= 0xf0 && first <= 0xf4) {
        length = 4;
        code_point = first & 0x07U;
    } else {
        return 0;
    }
    if (index + length > value.size()) {
        return 0;
    }
    for (std::size_t offset = 1; offset < length; ++offset) {
        const auto continuation = static_cast<unsigned char>(value[index + offset]);
        if ((continuation & 0xc0U) != 0x80U) {
            return 0;
        }
        code_point = (code_point << 6U) | (continuation & 0x3fU);
    }
    if ((length == 3 && code_point < 0x800U) ||
        (length == 4 && code_point < 0x10000U) ||
        (code_point >= 0xd800U && code_point <= 0xdfffU) ||
        code_point > 0x10ffffU) {
        return 0;
    }
    return length;
}

bool IsValidUtf8(std::string_view value) {
    for (std::size_t index = 0; index < value.size();) {
        const auto byte = static_cast<unsigned char>(value[index]);
        if (byte < 0x80U) {
            ++index;
            continue;
        }
        const std::size_t length = Utf8SequenceLength(value, index);
        if (length == 0) {
            return false;
        }
        index += length;
    }
    return true;
}

void AppendJsonEscaped(std::string& target, std::string_view value) {
    static constexpr char kHex[] = "0123456789abcdef";
    target.push_back('"');
    for (std::size_t index = 0; index < value.size();) {
        const unsigned char character = static_cast<unsigned char>(value[index]);
        if (character >= 0x80U) {
            const std::size_t length = Utf8SequenceLength(value, index);
            if (length == 0) {
                target += "\\ufffd";
                ++index;
            } else {
                target.append(value.substr(index, length));
                index += length;
            }
            continue;
        }
        ++index;
        switch (character) {
        case '"': target += "\\\""; break;
        case '\\': target += "\\\\"; break;
        case '\b': target += "\\b"; break;
        case '\f': target += "\\f"; break;
        case '\n': target += "\\n"; break;
        case '\r': target += "\\r"; break;
        case '\t': target += "\\t"; break;
        default:
            if (character < 0x20 || character == 0x7f) {
                target += "\\u00";
                target.push_back(kHex[(character >> 4U) & 0x0fU]);
                target.push_back(kHex[character & 0x0fU]);
            } else {
                target.push_back(static_cast<char>(character));
            }
        }
    }
    target.push_back('"');
}

std::string EscapeText(std::string_view value) {
    std::string result;
    result.reserve(value.size());
    static constexpr char kHex[] = "0123456789abcdef";
    for (std::size_t index = 0; index < value.size();) {
        const unsigned char character = static_cast<unsigned char>(value[index]);
        if (character >= 0x80U) {
            const std::size_t length = Utf8SequenceLength(value, index);
            if (length == 0) {
                result += "\\ufffd";
                ++index;
            } else {
                result.append(value.substr(index, length));
                index += length;
            }
            continue;
        }
        ++index;
        switch (character) {
        case '\\': result += "\\\\"; break;
        case '\n': result += "\\n"; break;
        case '\r': result += "\\r"; break;
        case '\t': result += "\\t"; break;
        default:
            if (character < 0x20 || character == 0x7f) {
                result += "\\x";
                result.push_back(kHex[(character >> 4U) & 0x0fU]);
                result.push_back(kHex[character & 0x0fU]);
            } else {
                result.push_back(static_cast<char>(character));
            }
        }
    }
    return result;
}

std::string LevelName(Level level) {
    switch (level) {
    case Level::Trace: return "TRACE";
    case Level::Debug: return "DEBUG";
    case Level::Info: return "INFO";
    case Level::Warning: return "WARNING";
    case Level::Error: return "ERROR";
    case Level::Critical: return "CRITICAL";
    }
    return "ERROR";
}

void AppendExceptionJson(
    std::string& target,
    const ExceptionInfo& exception,
    std::size_t& remaining_chain) {
    target += "{\"type\":";
    AppendJsonEscaped(target, exception.type.empty() ? "<unknown>" : exception.type);
    target += ",\"message\":";
    AppendJsonEscaped(target, exception.message.empty() ? "<no message>" : exception.message);
    target += ",\"stack\":";
    AppendJsonEscaped(target, exception.stack.empty() ? "<unavailable>" : exception.stack);
    if (exception.hresult.has_value()) {
        target += ",\"hresult\":" + std::to_string(*exception.hresult);
    }
    if (exception.win32_code.has_value()) {
        target += ",\"win32_code\":" + std::to_string(*exception.win32_code);
    }
    if (exception.code.has_value()) {
        target += ",\"code\":";
        AppendJsonEscaped(target, *exception.code);
    }
    target += ",\"chain\":[";
    std::size_t emitted = 0;
    for (const auto& chained : exception.chain) {
        if (remaining_chain == 0) {
            break;
        }
        --remaining_chain;
        if (emitted > 0) {
            target.push_back(',');
        }
        AppendExceptionJson(target, chained, remaining_chain);
        ++emitted;
    }
    target += "]}";
}

std::filesystem::path DefaultLogRoot() {
    std::array<wchar_t, 32768> buffer{};
    const DWORD override_length = GetEnvironmentVariableW(
        L"CAPSWRITER_LOG_DIR", buffer.data(), static_cast<DWORD>(buffer.size()));
    if (override_length > 0 && override_length < buffer.size()) {
        std::filesystem::path candidate(buffer.data());
        if (candidate.is_absolute()) {
            return candidate.lexically_normal();
        }
    }
    const DWORD local_length = GetEnvironmentVariableW(
        L"LOCALAPPDATA", buffer.data(), static_cast<DWORD>(buffer.size()));
    if (local_length > 0 && local_length < buffer.size()) {
        return std::filesystem::path(buffer.data()) /
            L"CapsWriter-Offline" / L"Logs";
    }
    return std::filesystem::temp_directory_path() /
        L"CapsWriter-Offline" / L"Logs";
}

std::string ProcessName() {
    std::array<wchar_t, 32768> path{};
    const DWORD length = GetModuleFileNameW(
        nullptr, path.data(), static_cast<DWORD>(path.size()));
    if (length == 0 || length >= path.size()) {
        return "<unknown>";
    }
    return WideToUtf8(std::filesystem::path(path.data()).filename().wstring());
}

std::string ThreadName() {
    using GetThreadDescriptionFn = HRESULT(WINAPI*)(HANDLE, PWSTR*);
    const auto module = GetModuleHandleW(L"Kernel32.dll");
    const auto function = reinterpret_cast<GetThreadDescriptionFn>(
        module == nullptr ? nullptr : GetProcAddress(module, "GetThreadDescription"));
    if (function == nullptr) {
        return {};
    }
    PWSTR value = nullptr;
    const HRESULT result = function(GetCurrentThread(), &value);
    if (FAILED(result) || value == nullptr) {
        return {};
    }
    const std::string name = WideToUtf8(value);
    LocalFree(value);
    return name;
}

std::string CaptureStack() {
    std::array<void*, 32> frames{};
    const USHORT count = CaptureStackBackTrace(
        1, static_cast<DWORD>(frames.size()), frames.data(), nullptr);
    std::ostringstream stream;
    for (USHORT index = 0; index < count; ++index) {
        if (index > 0) {
            stream << ' ';
        }
        stream << "0x" << std::hex
               << reinterpret_cast<std::uintptr_t>(frames[index]);
    }
    return count == 0 ? "<unavailable>" : stream.str();
}

class JsonValidator final {
public:
    explicit JsonValidator(std::string_view input) : input_(input) {}

    bool IsObject() {
        SkipWhitespace();
        if (!ParseObject(0)) {
            return false;
        }
        SkipWhitespace();
        return position_ == input_.size();
    }

private:
    void SkipWhitespace() {
        while (position_ < input_.size() &&
               (input_[position_] == ' ' || input_[position_] == '\t' ||
                input_[position_] == '\r' || input_[position_] == '\n')) {
            ++position_;
        }
    }

    bool Consume(char value) {
        SkipWhitespace();
        if (position_ >= input_.size() || input_[position_] != value) {
            return false;
        }
        ++position_;
        return true;
    }

    bool ParseString() {
        if (!Consume('"')) {
            return false;
        }
        while (position_ < input_.size()) {
            const unsigned char value = input_[position_++];
            if (value == '"') {
                return true;
            }
            if (value < 0x20) {
                return false;
            }
            if (value != '\\') {
                continue;
            }
            if (position_ >= input_.size()) {
                return false;
            }
            const char escaped = input_[position_++];
            if (escaped == '"' || escaped == '\\' || escaped == '/' ||
                escaped == 'b' || escaped == 'f' || escaped == 'n' ||
                escaped == 'r' || escaped == 't') {
                continue;
            }
            if (escaped != 'u' || position_ + 4 > input_.size()) {
                return false;
            }
            for (int index = 0; index < 4; ++index) {
                const char hex = input_[position_++];
                if (!((hex >= '0' && hex <= '9') ||
                      (hex >= 'a' && hex <= 'f') ||
                      (hex >= 'A' && hex <= 'F'))) {
                    return false;
                }
            }
        }
        return false;
    }

    bool ParseLiteral(std::string_view literal) {
        SkipWhitespace();
        if (input_.substr(position_, literal.size()) != literal) {
            return false;
        }
        position_ += literal.size();
        return true;
    }

    bool ParseNumber() {
        SkipWhitespace();
        const std::size_t start = position_;
        if (position_ < input_.size() && input_[position_] == '-') {
            ++position_;
        }
        if (position_ >= input_.size()) {
            return false;
        }
        if (input_[position_] == '0') {
            ++position_;
        } else if (input_[position_] >= '1' && input_[position_] <= '9') {
            while (position_ < input_.size() &&
                   input_[position_] >= '0' && input_[position_] <= '9') {
                ++position_;
            }
        } else {
            return false;
        }
        if (position_ < input_.size() && input_[position_] == '.') {
            ++position_;
            const std::size_t fraction = position_;
            while (position_ < input_.size() &&
                   input_[position_] >= '0' && input_[position_] <= '9') {
                ++position_;
            }
            if (position_ == fraction) {
                return false;
            }
        }
        if (position_ < input_.size() &&
            (input_[position_] == 'e' || input_[position_] == 'E')) {
            ++position_;
            if (position_ < input_.size() &&
                (input_[position_] == '+' || input_[position_] == '-')) {
                ++position_;
            }
            const std::size_t exponent = position_;
            while (position_ < input_.size() &&
                   input_[position_] >= '0' && input_[position_] <= '9') {
                ++position_;
            }
            if (position_ == exponent) {
                return false;
            }
        }
        return position_ > start;
    }

    bool ParseArray(std::size_t depth) {
        if (depth > 32 || !Consume('[')) {
            return false;
        }
        SkipWhitespace();
        if (position_ < input_.size() && input_[position_] == ']') {
            ++position_;
            return true;
        }
        while (ParseValue(depth + 1)) {
            SkipWhitespace();
            if (position_ < input_.size() && input_[position_] == ']') {
                ++position_;
                return true;
            }
            if (!Consume(',')) {
                return false;
            }
        }
        return false;
    }

    bool ParseObject(std::size_t depth) {
        if (depth > 32 || !Consume('{')) {
            return false;
        }
        SkipWhitespace();
        if (position_ < input_.size() && input_[position_] == '}') {
            ++position_;
            return true;
        }
        while (ParseString() && Consume(':') && ParseValue(depth + 1)) {
            SkipWhitespace();
            if (position_ < input_.size() && input_[position_] == '}') {
                ++position_;
                return true;
            }
            if (!Consume(',')) {
                return false;
            }
        }
        return false;
    }

    bool ParseValue(std::size_t depth) {
        SkipWhitespace();
        if (position_ >= input_.size()) {
            return false;
        }
        switch (input_[position_]) {
        case '{': return ParseObject(depth);
        case '[': return ParseArray(depth);
        case '"': return ParseString();
        case 't': return ParseLiteral("true");
        case 'f': return ParseLiteral("false");
        case 'n': return ParseLiteral("null");
        default: return ParseNumber();
        }
    }

    std::string_view input_;
    std::size_t position_ = 0;
};

std::string NormalizeFields(std::string_view value) {
    if (IsValidUtf8(value) && JsonValidator(value).IsObject()) {
        std::string compact;
        compact.reserve(value.size());
        bool in_string = false;
        bool escaped = false;
        for (const char character : value) {
            if (in_string) {
                compact.push_back(character);
                if (escaped) {
                    escaped = false;
                } else if (character == '\\') {
                    escaped = true;
                } else if (character == '"') {
                    in_string = false;
                }
            } else if (character == '"') {
                in_string = true;
                compact.push_back(character);
            } else if (character != ' ' && character != '\t' &&
                       character != '\r' && character != '\n') {
                compact.push_back(character);
            }
        }
        return compact;
    }
    return "{\"serialization_error\":true}";
}

void TruncateUtf8(std::string& value, std::size_t bytes) {
    if (value.size() <= bytes) {
        return;
    }
    value.resize(bytes);
    while (!value.empty() && !IsValidUtf8(value)) {
        value.pop_back();
    }
    value += "<truncated>";
}

std::filesystem::path SegmentPath(
    const std::filesystem::path& session,
    std::uint32_t index,
    const wchar_t* extension) {
    wchar_t name[64]{};
    std::swprintf(name, std::size(name), L"events.s%04u.%ls", index, extension);
    return session / name;
}

HANDLE OpenAppendFile(const std::filesystem::path& path) {
    HANDLE handle = CreateFileW(
        path.c_str(), FILE_APPEND_DATA | FILE_READ_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr, OPEN_ALWAYS,
        FILE_ATTRIBUTE_NORMAL, nullptr);
    if (handle != INVALID_HANDLE_VALUE) {
        SetFilePointer(handle, 0, nullptr, FILE_END);
    }
    return handle;
}

std::uint64_t FileSize(HANDLE handle) {
    LARGE_INTEGER size{};
    return handle != INVALID_HANDLE_VALUE && GetFileSizeEx(handle, &size)
        ? static_cast<std::uint64_t>(size.QuadPart)
        : 0;
}

bool WriteAll(HANDLE handle, const std::string& data) {
    std::size_t total = 0;
    while (total < data.size()) {
        const DWORD requested = static_cast<DWORD>(std::min<std::size_t>(
            data.size() - total, std::numeric_limits<DWORD>::max()));
        DWORD written = 0;
        if (!WriteFile(handle, data.data() + total, requested, &written, nullptr) ||
            written == 0) {
            return false;
        }
        total += written;
    }
    return true;
}

bool IsKnownSessionName(const std::wstring& name) {
    return name.starts_with(L"core_") || name.starts_with(L"winui_") ||
        name.starts_with(L"tip_");
}

bool HasReparsePoint(const std::filesystem::path& path) {
    const DWORD attributes = GetFileAttributesW(path.c_str());
    return attributes == INVALID_FILE_ATTRIBUTES ||
        (attributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0;
}

struct SessionCandidate {
    std::filesystem::path path;
    std::filesystem::file_time_type activity;
    std::uint64_t bytes = 0;
    bool closed = false;
};

std::uint64_t RegularTreeBytes(const std::filesystem::path& directory) {
    std::uint64_t bytes = 0;
    std::error_code error;
    for (const auto& entry : std::filesystem::directory_iterator(directory, error)) {
        if (error || entry.is_symlink(error) || HasReparsePoint(entry.path()) ||
            entry.is_directory(error) ||
            !entry.is_regular_file(error)) {
            error.clear();
            continue;
        }
        bytes += entry.file_size(error);
        error.clear();
    }
    return bytes;
}

void RemoveKnownSession(const SessionCandidate& candidate) {
    std::error_code error;
    for (const auto& entry : std::filesystem::directory_iterator(candidate.path, error)) {
        if (error || entry.is_symlink(error) || HasReparsePoint(entry.path()) ||
            entry.is_directory(error) ||
            !entry.is_regular_file(error)) {
            error.clear();
            continue;
        }
        const auto name = entry.path().filename().wstring();
        if (name == L"session.lock" || name == L"session.closed.json" ||
            (name.starts_with(L"events.s") &&
             (name.ends_with(L".jsonl") || name.ends_with(L".log")))) {
            std::filesystem::remove(entry.path(), error);
            error.clear();
        }
    }
    std::filesystem::remove(candidate.path, error);
}

std::optional<std::uint32_t> SegmentNumber(
    const std::wstring& name,
    const std::wstring& extension) {
    constexpr std::wstring_view prefix = L"events.s";
    if (!name.starts_with(prefix) || !name.ends_with(extension)) {
        return std::nullopt;
    }
    const std::size_t digits_size = name.size() - prefix.size() - extension.size();
    if (digits_size != 4) {
        return std::nullopt;
    }
    std::uint32_t number = 0;
    for (std::size_t index = prefix.size(); index < prefix.size() + digits_size;
         ++index) {
        if (name[index] < L'0' || name[index] > L'9') {
            return std::nullopt;
        }
        number = number * 10U + static_cast<std::uint32_t>(name[index] - L'0');
    }
    return number;
}

std::uint64_t RemoveClosedSegmentPairs(
    const std::filesystem::path& session,
    std::uint64_t bytes_to_free) {
    struct Pair {
        std::filesystem::path json;
        std::filesystem::path text;
        std::uint64_t bytes = 0;
    };
    std::map<std::uint32_t, Pair> pairs;
    std::error_code error;
    for (const auto& entry : std::filesystem::directory_iterator(session, error)) {
        if (error || entry.is_symlink(error) || HasReparsePoint(entry.path()) ||
            !entry.is_regular_file(error)) {
            error.clear();
            continue;
        }
        const auto name = entry.path().filename().wstring();
        if (const auto index = SegmentNumber(name, L".jsonl"); index.has_value()) {
            pairs[*index].json = entry.path();
            pairs[*index].bytes += entry.file_size(error);
            error.clear();
        } else if (const auto text_index = SegmentNumber(name, L".log");
                   text_index.has_value()) {
            pairs[*text_index].text = entry.path();
            pairs[*text_index].bytes += entry.file_size(error);
            error.clear();
        }
    }
    if (pairs.size() <= 1) {
        return 0;
    }
    const std::uint32_t open_index = pairs.rbegin()->first;
    std::uint64_t freed = 0;
    for (const auto& [index, pair] : pairs) {
        if (index == open_index || pair.json.empty() || pair.text.empty()) {
            continue;
        }
        std::filesystem::remove(pair.json, error);
        const bool json_removed = !error;
        error.clear();
        std::filesystem::remove(pair.text, error);
        const bool text_removed = !error;
        error.clear();
        if (json_removed && text_removed) {
            freed += pair.bytes;
        }
        if (freed >= bytes_to_free) {
            break;
        }
    }
    return freed;
}

}  // namespace

std::string UuidV4() {
    GUID guid{};
    if (FAILED(CoCreateGuid(&guid))) {
        const auto ticks = static_cast<std::uint64_t>(
            std::chrono::steady_clock::now().time_since_epoch().count());
        const std::uint64_t mixed = ticks ^
            (static_cast<std::uint64_t>(GetCurrentProcessId()) << 32U) ^
            static_cast<std::uint64_t>(GetCurrentThreadId());
        char fallback[64]{};
        std::snprintf(
            fallback, sizeof(fallback), "%08x-%04x-4%03x-8%03x-%012llx",
            static_cast<unsigned>(mixed >> 32U),
            static_cast<unsigned>((mixed >> 16U) & 0xffffU),
            static_cast<unsigned>((mixed >> 4U) & 0x0fffU),
            static_cast<unsigned>((mixed >> 20U) & 0x0fffU),
            static_cast<unsigned long long>(mixed & 0xffffffffffffULL));
        return fallback;
    }
    wchar_t buffer[64]{};
    StringFromGUID2(guid, buffer, static_cast<int>(std::size(buffer)));
    std::wstring value(buffer);
    if (value.size() >= 2 && value.front() == L'{' && value.back() == L'}') {
        value = value.substr(1, value.size() - 2);
    }
    std::transform(value.begin(), value.end(), value.begin(), ::towlower);
    return WideToUtf8(value);
}

std::string TimestampUtc() {
    SYSTEMTIME value{};
    GetSystemTime(&value);
    char buffer[64]{};
    std::snprintf(
        buffer, sizeof(buffer), "%04u-%02u-%02uT%02u:%02u:%02u.%03uZ",
        value.wYear, value.wMonth, value.wDay, value.wHour, value.wMinute,
        value.wSecond, value.wMilliseconds);
    return buffer;
}

std::string SerializeJsonLine(const DiagnosticRecord& record) {
    std::string output = "{\"schema_version\":" +
        std::to_string(record.schema_version) + ",\"timestamp_utc\":";
    AppendJsonEscaped(output, record.timestamp_utc);
    output += ",\"run_id\":"; AppendJsonEscaped(output, record.run_id);
    output += ",\"sequence\":" + std::to_string(record.sequence);
    output += ",\"event_id\":"; AppendJsonEscaped(output, record.event_id);
    output += ",\"level\":"; AppendJsonEscaped(output, LevelName(record.level));
    output += ",\"component\":"; AppendJsonEscaped(output, record.component);
    output += ",\"process_id\":" + std::to_string(record.process_id);
    output += ",\"process_name\":"; AppendJsonEscaped(output, record.process_name);
    output += ",\"thread_id\":" + std::to_string(record.thread_id);
    output += ",\"thread_name\":"; AppendJsonEscaped(output, record.thread_name);
    output += ",\"logger\":"; AppendJsonEscaped(output, record.logger);
    output += ",\"event\":"; AppendJsonEscaped(output, record.event);
    output += ",\"message\":"; AppendJsonEscaped(output, record.message);
    output += ",\"fields\":" + NormalizeFields(record.fields_json);
    output += ",\"exception\":";
    if (record.exception.has_value()) {
        std::size_t remaining_chain = kMaximumExceptionChain;
        AppendExceptionJson(output, *record.exception, remaining_chain);
    } else {
        output += "null";
    }
    if (record.truncated) {
        output += ",\"truncated\":true,\"original_utf8_bytes\":" +
            std::to_string(record.original_utf8_bytes);
    }
    output += "}\n";
    return output;
}

std::string SerializeTextLine(const DiagnosticRecord& record) {
    std::string output = record.timestamp_utc + " " + LevelName(record.level) +
        " run=" + record.run_id + " seq=" + std::to_string(record.sequence) +
        " event_id=" + record.event_id + " component=" + record.component +
        " pid=" + std::to_string(record.process_id) +
        " process=" + EscapeText(record.process_name) +
        " tid=" + std::to_string(record.thread_id) +
        " logger=" + EscapeText(record.logger) +
        " event=" + EscapeText(record.event) +
        " message=" + EscapeText(record.message) +
        " fields=" + EscapeText(NormalizeFields(record.fields_json));
    if (record.exception.has_value()) {
        output += " exception_type=" + EscapeText(record.exception->type) +
            " exception_message=" + EscapeText(
                record.exception->message.empty()
                    ? "<no message>" : record.exception->message) +
            " stack=" + EscapeText(record.exception->stack);
    }
    if (record.truncated) {
        output += " truncated=true original_utf8_bytes=" +
            std::to_string(record.original_utf8_bytes);
    }
    output += "\n";
    return output;
}

std::string SerializeNativeDiagnosticPayload(
    Level level,
    std::string_view run_id,
    std::string_view event_id,
    std::string_view event,
    std::string_view message) {
    std::string output = "{\"schema_version\":1,\"level\":";
    AppendJsonEscaped(output, LevelName(level));
    output += ",\"run_id\":";
    AppendJsonEscaped(output, run_id);
    output += ",\"event_id\":";
    AppendJsonEscaped(output, event_id);
    output += ",\"event\":";
    AppendJsonEscaped(output, event);
    output += ",\"message\":";
    AppendJsonEscaped(output, message.empty() ? "<no message>" : message);
    output += ",\"fields\":{}}";
    return output;
}

ExceptionInfo MakeExceptionInfo(
    std::string_view type,
    std::string_view message,
    std::optional<HRESULT> hresult,
    std::optional<DWORD> win32_code,
    std::optional<std::string_view> code) noexcept {
    try {
        return ExceptionInfo{
            .type = std::string(type.empty() ? "<unknown>" : type),
            .message = std::string(message.empty() ? "<no message>" : message),
            .stack = CaptureStack(),
            .hresult = hresult.has_value()
                ? std::optional<std::int64_t>(static_cast<std::int64_t>(*hresult))
                : std::nullopt,
            .win32_code = win32_code,
            .code = code.has_value()
                ? std::optional<std::string>(std::string(*code))
                : std::nullopt,
        };
    } catch (...) {
        return {};
    }
}

HRESULT ThreadCreationFailureHresult(const std::bad_alloc&) noexcept {
    return E_OUTOFMEMORY;
}

HRESULT ThreadCreationFailureHresult(const std::system_error& exception) noexcept {
    const int value = exception.code().value();
    if ((exception.code().category() == std::system_category() ||
         exception.code().category() == std::generic_category()) &&
        value > 0 && value <= static_cast<int>(std::numeric_limits<WORD>::max())) {
        return HRESULT_FROM_WIN32(static_cast<DWORD>(value));
    }
    return E_FAIL;
}

HRESULT ThreadCreationFailureHresult(const std::exception&) noexcept {
    return E_FAIL;
}

HRESULT UnknownThreadCreationFailureHresult() noexcept {
    return E_FAIL;
}

DiagnosticSink::DiagnosticSink(SinkConfig config) : config_(std::move(config)) {
    if (config_.log_root.empty()) {
        config_.log_root = DefaultLogRoot();
    }
    if (config_.segment_bytes == 0) {
        config_.segment_bytes = kDefaultSegmentBytes;
    }
}

bool DiagnosticSink::EnsureInitialized() noexcept {
    try {
        std::scoped_lock lock(mutex_);
        return initialized_ || InitializeLocked();
    } catch (...) {
        Fallback("logging initialization failed before the native sink lock");
        return false;
    }
}

bool DiagnosticSink::initialized() const noexcept {
    try {
        std::scoped_lock lock(mutex_);
        return initialized_;
    } catch (...) {
        return false;
    }
}

const std::string& DiagnosticSink::run_id() const noexcept { return run_id_; }

const std::filesystem::path& DiagnosticSink::session_directory() const noexcept {
    return session_directory_;
}

std::uint32_t DiagnosticSink::segment_index() const noexcept {
    return segment_index_;
}

bool DiagnosticSink::InitializeLocked() noexcept {
    try {
        closed_ = false;
        std::error_code error;
        std::filesystem::create_directories(config_.log_root, error);
        if (error || HasReparsePoint(config_.log_root)) {
            Fallback("logging initialization failed: log root unavailable or reparse point");
            return false;
        }
        run_id_ = UuidV4();
        std::string directory_run_id = run_id_;
        std::erase(directory_run_id, '-');
        std::string stamp = TimestampUtc();
        stamp.erase(std::remove_if(stamp.begin(), stamp.end(), [](char value) {
            return value == '-' || value == ':';
        }), stamp.end());
        const std::string name = "tip_" + stamp + "_p" +
            std::to_string(GetCurrentProcessId()) + "_r" + directory_run_id;
        session_directory_ = config_.log_root / Utf8ToWide(name);
        std::filesystem::create_directory(session_directory_, error);
        if (error || HasReparsePoint(session_directory_)) {
            Fallback("logging initialization failed: session directory unavailable");
            return false;
        }
        session_lock_ = CreateFileW(
            (session_directory_ / L"session.lock").c_str(),
            GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ, nullptr,
            CREATE_NEW, FILE_ATTRIBUTE_NORMAL, nullptr);
        if (session_lock_ == INVALID_HANDLE_VALUE || !OpenSegmentLocked(0)) {
            Fallback("logging initialization failed: session files unavailable");
            CloseSegmentLocked();
            if (session_lock_ != INVALID_HANDLE_VALUE) {
                CloseHandle(session_lock_);
                session_lock_ = INVALID_HANDLE_VALUE;
            }
            return false;
        }
        initialized_ = true;
        if (config_.retention_enabled) {
            RunRetention();
        }
    } catch (...) {
        Fallback("logging initialization failed: unexpected native exception");
        initialized_ = false;
    }
    return initialized_;
}

bool DiagnosticSink::OpenSegmentLocked(std::uint32_t index) {
    if constexpr (kJsonlLoggingEnabled) {
        json_handle_ = OpenAppendFile(SegmentPath(session_directory_, index, L"jsonl"));
    } else {
        json_handle_ = INVALID_HANDLE_VALUE;
    }
    text_handle_ = OpenAppendFile(SegmentPath(session_directory_, index, L"log"));
    json_health_ = !kJsonlLoggingEnabled
        ? ChannelHealth::Disabled
        : (json_handle_ == INVALID_HANDLE_VALUE
            ? ChannelHealth::Degraded : ChannelHealth::Healthy);
    text_health_ = text_handle_ == INVALID_HANDLE_VALUE
        ? ChannelHealth::Degraded : ChannelHealth::Healthy;
    json_bytes_ = FileSize(json_handle_);
    text_bytes_ = FileSize(text_handle_);
    segment_index_ = index;
    return text_handle_ != INVALID_HANDLE_VALUE
        || (kJsonlLoggingEnabled && json_handle_ != INVALID_HANDLE_VALUE);
}

bool DiagnosticSink::RolloverLocked(
    std::size_t json_bytes,
    std::size_t text_bytes) {
    if (json_bytes_ + json_bytes <= config_.segment_bytes &&
        text_bytes_ + text_bytes <= config_.segment_bytes) {
        return true;
    }
    CloseSegmentLocked();
    const bool opened = OpenSegmentLocked(segment_index_ + 1);
    if (opened && config_.retention_enabled) {
        RunRetention();
    }
    return opened;
}

bool DiagnosticSink::WriteChannelLocked(
    HANDLE& handle,
    ChannelHealth& health,
    const std::string& data,
    const wchar_t* channel) {
    auto& retry_after = channel[0] == L'j' ? json_retry_after_ : text_retry_after_;
    auto& dropped = channel[0] == L'j' ? json_dropped_ : text_dropped_;
    auto& last_summary =
        channel[0] == L'j' ? json_last_summary_ : text_last_summary_;
    const auto now = std::chrono::steady_clock::now();
    if (handle == INVALID_HANDLE_VALUE && now >= retry_after) {
        const auto extension = channel[0] == L'j' ? L"jsonl" : L"log";
        handle = OpenAppendFile(SegmentPath(session_directory_, segment_index_, extension));
        if (handle != INVALID_HANDLE_VALUE) {
            const bool recovered = health == ChannelHealth::Degraded;
            health = ChannelHealth::Healthy;
            if (recovered) {
                Fallback(channel[0] == L'j'
                    ? "logging.sink_recovered channel=jsonl"
                    : "logging.sink_recovered channel=text");
                dropped = 0;
            }
        } else {
            retry_after = now + std::chrono::seconds(30);
        }
    }
    if (handle != INVALID_HANDLE_VALUE && WriteAll(handle, data)) {
        return true;
    }
    if (handle != INVALID_HANDLE_VALUE) {
        CloseHandle(handle);
        handle = INVALID_HANDLE_VALUE;
    }
    const bool first_transition = health != ChannelHealth::Degraded;
    health = ChannelHealth::Degraded;
    retry_after = now + std::chrono::seconds(30);
    ++dropped;
    if (first_transition) {
        last_summary = now;
        Fallback(channel[0] == L'j'
            ? "native JSONL diagnostic sink degraded"
            : "native text diagnostic sink degraded");
    } else if (now - last_summary >= std::chrono::minutes(5)) {
        char summary[256]{};
        std::snprintf(
            summary,
            sizeof(summary),
            "logging sink remains degraded channel=%s dropped=%llu",
            channel[0] == L'j' ? "jsonl" : "text",
            static_cast<unsigned long long>(dropped));
        Fallback(summary);
        last_summary = now;
    }
    return false;
}

void DiagnosticSink::CloseSegmentLocked() noexcept {
    if (json_handle_ != INVALID_HANDLE_VALUE) {
        CloseHandle(json_handle_);
        json_handle_ = INVALID_HANDLE_VALUE;
    }
    if (text_handle_ != INVALID_HANDLE_VALUE) {
        CloseHandle(text_handle_);
        text_handle_ = INVALID_HANDLE_VALUE;
    }
    json_bytes_ = 0;
    text_bytes_ = 0;
}

DiagnosticRecord DiagnosticSink::BuildRecord(
    Level level,
    std::string_view logger,
    std::string_view event,
    std::string_view message,
    std::string_view fields_json,
    std::optional<ExceptionInfo> exception) {
    const std::string safe_message = message.empty() ? "<no message>" : std::string(message);
    return DiagnosticRecord{
        .timestamp_utc = TimestampUtc(),
        .run_id = run_id_,
        .sequence = ++sequence_,
        .event_id = UuidV4(),
        .level = level,
        .process_id = GetCurrentProcessId(),
        .process_name = ProcessName(),
        .thread_id = GetCurrentThreadId(),
        .thread_name = ThreadName(),
        .logger = std::string(logger),
        .event = std::string(event),
        .message = safe_message,
        .fields_json = NormalizeFields(fields_json),
        .exception = std::move(exception),
    };
}

std::string DiagnosticSink::Log(
    Level level,
    std::string_view logger,
    std::string_view event,
    std::string_view message,
    std::string_view fields_json) noexcept {
    return LogException(
        level, logger, event, message, ExceptionInfo{}, fields_json);
}

std::string DiagnosticSink::LogException(
    Level level,
    std::string_view logger,
    std::string_view event,
    std::string_view message,
    ExceptionInfo exception,
    std::string_view fields_json) noexcept {
    try {
        std::scoped_lock lock(mutex_);
        if (!initialized_ && !InitializeLocked()) {
            Fallback(message);
            return {};
        }
        std::optional<ExceptionInfo> value;
        if (!exception.type.empty() || !exception.message.empty() ||
            !exception.stack.empty() || exception.hresult.has_value() ||
            exception.win32_code.has_value() || exception.code.has_value()) {
            value = std::move(exception);
        }
        return WriteRecord(BuildRecord(
            level, logger, event, message, fields_json, std::move(value)));
    } catch (...) {
        Fallback("native diagnostic record construction or write failed");
        return {};
    }
}

std::string DiagnosticSink::WriteRecord(DiagnosticRecord record) {
    std::string json = SerializeJsonLine(record);
    std::string text = SerializeTextLine(record);
    const std::uint64_t original_bytes = std::max(json.size(), text.size());
    if (original_bytes > kMaximumRecordBytes) {
        record.truncated = true;
        record.original_utf8_bytes = original_bytes;
        TruncateUtf8(record.message, 192 * 1024);
        record.fields_json = "{\"truncated\":true}";
        if (record.exception.has_value()) {
            TruncateUtf8(record.exception->message, 8192);
            TruncateUtf8(record.exception->stack, 8192);
            record.exception->chain.clear();
        }
        json = SerializeJsonLine(record);
        text = SerializeTextLine(record);
        while (std::max(json.size(), text.size()) > kMaximumRecordBytes &&
               record.message.size() > 64) {
            TruncateUtf8(record.message, record.message.size() / 2);
            json = SerializeJsonLine(record);
            text = SerializeTextLine(record);
        }
        if (std::max(json.size(), text.size()) > kMaximumRecordBytes &&
            record.exception.has_value()) {
            record.exception->message = "<truncated>";
            record.exception->stack = "<truncated>";
            json = SerializeJsonLine(record);
            text = SerializeTextLine(record);
        }
        if (std::max(json.size(), text.size()) > kMaximumRecordBytes) {
            TruncateUtf8(record.process_name, 1024);
            TruncateUtf8(record.thread_name, 1024);
            TruncateUtf8(record.logger, 1024);
            TruncateUtf8(record.event, 1024);
            if (record.exception.has_value()) {
                TruncateUtf8(record.exception->type, 1024);
                if (record.exception->code.has_value()) {
                    TruncateUtf8(*record.exception->code, 1024);
                }
            }
            json = SerializeJsonLine(record);
            text = SerializeTextLine(record);
        }
    }
    if (!RolloverLocked(kJsonlLoggingEnabled ? json.size() : 0, text.size())) {
        Fallback("native diagnostic rollover failed");
    }
    if constexpr (kJsonlLoggingEnabled) {
        const bool json_written = WriteChannelLocked(
            json_handle_, json_health_, json, L"json");
        if (json_written) {
            json_bytes_ += json.size();
        }
    }
    const bool text_written = WriteChannelLocked(
        text_handle_, text_health_, text, L"text");
    if (text_written) {
        text_bytes_ += text.size();
    }
    return record.event_id;
}

void DiagnosticSink::Fallback(std::string_view message) const noexcept {
    const std::size_t length = std::min(message.size(), kMaximumFallbackBytes);
    constexpr wchar_t prefix[] = L"CapsWriter TIP diagnostic fallback: ";
    std::array<wchar_t, kMaximumFallbackBytes + std::size(prefix) + 2> output{};
    std::copy(std::begin(prefix), std::end(prefix) - 1, output.begin());
    const std::size_t prefix_length = std::size(prefix) - 1;
    int converted = MultiByteToWideChar(
        CP_UTF8, 0, message.data(), static_cast<int>(length),
        output.data() + prefix_length,
        static_cast<int>(output.size() - prefix_length - 2));
    if (converted < 0) {
        converted = 0;
    }
    output[prefix_length + static_cast<std::size_t>(converted)] = L'\n';
    OutputDebugStringW(output.data());
}

void DiagnosticSink::Close() noexcept {
    try {
        std::scoped_lock lock(mutex_);
        if (!initialized_ || closed_) {
            return;
        }
        CloseSegmentLocked();
        try {
            const DiagnosticRecord marker{
                .timestamp_utc = TimestampUtc(),
                .run_id = run_id_,
                .sequence = sequence_,
                .event_id = UuidV4(),
                .level = Level::Debug,
                .process_id = GetCurrentProcessId(),
                .process_name = ProcessName(),
                .thread_id = GetCurrentThreadId(),
                .thread_name = ThreadName(),
                .logger = "capswriter.tsf",
                .event = "logging.session_closed",
                .message = "Native TIP diagnostic session closed",
            };
            HANDLE marker_handle = CreateFileW(
                (session_directory_ / L"session.closed.json").c_str(), GENERIC_WRITE,
                FILE_SHARE_READ, nullptr, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, nullptr);
            if (marker_handle != INVALID_HANDLE_VALUE) {
                WriteAll(marker_handle, SerializeJsonLine(marker));
                CloseHandle(marker_handle);
            }
        } catch (...) {
            Fallback("native diagnostic closed marker write failed");
        }
        if (session_lock_ != INVALID_HANDLE_VALUE) {
            CloseHandle(session_lock_);
            session_lock_ = INVALID_HANDLE_VALUE;
        }
        closed_ = true;
        initialized_ = false;
    } catch (...) {
        Fallback("native diagnostic session close failed");
        return;
    }
}

void DiagnosticSink::RunRetention() noexcept {
    if (!config_.retention_enabled) {
        return;
    }
    HANDLE retention_mutex = CreateMutexW(
        nullptr, FALSE, L"Local\\CapsWriterOffline.LogRetention.v1");
    if (retention_mutex == nullptr) {
        return;
    }
    if (WaitForSingleObject(retention_mutex, 0) != WAIT_OBJECT_0) {
        CloseHandle(retention_mutex);
        return;
    }
    try {
        std::vector<SessionCandidate> sessions;
        std::error_code error;
        std::uint64_t total_bytes = 0;
        for (const auto& entry : std::filesystem::directory_iterator(config_.log_root, error)) {
            if (error || entry.is_symlink(error) || !entry.is_directory(error) ||
                HasReparsePoint(entry.path()) ||
                !IsKnownSessionName(entry.path().filename().wstring())) {
                error.clear();
                continue;
            }
            SessionCandidate candidate{
                .path = entry.path(),
                .activity = entry.last_write_time(error),
                .bytes = RegularTreeBytes(entry.path()),
                .closed = std::filesystem::exists(
                    entry.path() / L"session.closed.json", error),
            };
            error.clear();
            total_bytes += candidate.bytes;
            sessions.push_back(std::move(candidate));
        }
        std::sort(sessions.begin(), sessions.end(), [](const auto& left, const auto& right) {
            return left.activity < right.activity;
        });
        const auto now = std::filesystem::file_time_type::clock::now();
        for (auto& candidate : sessions) {
            if (candidate.path == session_directory_ || !candidate.closed) {
                continue;
            }
            if (now - candidate.activity > kRetentionMaximumAge) {
                RemoveKnownSession(candidate);
                total_bytes = total_bytes > candidate.bytes
                    ? total_bytes - candidate.bytes : 0;
                candidate.bytes = 0;
            }
        }
        if (total_bytes > kRetentionMaximumBytes) {
            for (auto& candidate : sessions) {
                if (total_bytes <= kRetentionLowWaterBytes) {
                    break;
                }
                if (candidate.bytes == 0 || candidate.path == session_directory_ ||
                    !candidate.closed) {
                    continue;
                }
                RemoveKnownSession(candidate);
                total_bytes = total_bytes > candidate.bytes
                    ? total_bytes - candidate.bytes : 0;
                candidate.bytes = 0;
            }
        }
        if (total_bytes > kRetentionMaximumBytes) {
            for (auto& candidate : sessions) {
                if (total_bytes <= kRetentionLowWaterBytes) {
                    break;
                }
                if (candidate.bytes == 0 || candidate.closed ||
                    candidate.path == session_directory_) {
                    continue;
                }
                const std::uint64_t needed = total_bytes - kRetentionLowWaterBytes;
                const std::uint64_t freed =
                    RemoveClosedSegmentPairs(candidate.path, needed);
                total_bytes = total_bytes > freed ? total_bytes - freed : 0;
            }
        }
        if (total_bytes > kRetentionMaximumBytes) {
            Fallback("logging.retention_unenforceable: no safe native log targets");
        }
    } catch (...) {
        Fallback("native retention failed");
    }
    ReleaseMutex(retention_mutex);
    CloseHandle(retention_mutex);
}

DiagnosticSink& NativeDiagnosticSink() noexcept {
    static DiagnosticSink* sink = new DiagnosticSink();
    return *sink;
}

}  // namespace caps_writer::diagnostics
