#pragma once

#include <windows.h>

#include <chrono>
#include <cstdint>
#include <exception>
#include <filesystem>
#include <mutex>
#include <new>
#include <optional>
#include <string>
#include <string_view>
#include <system_error>
#include <vector>

namespace caps_writer::diagnostics {

inline constexpr std::uint32_t kSchemaVersion = 1;
inline constexpr std::uint64_t kDefaultSegmentBytes = 4ULL * 1024ULL * 1024ULL;
inline constexpr std::uint64_t kMaximumRecordBytes = 256ULL * 1024ULL;

enum class Level {
    Trace,
    Debug,
    Info,
    Warning,
    Error,
    Critical,
};

struct ExceptionInfo {
    std::string type;
    std::string message;
    std::string stack;
    std::optional<std::int64_t> hresult;
    std::optional<std::uint32_t> win32_code;
    std::optional<std::string> code;
    std::vector<ExceptionInfo> chain;
};

struct DiagnosticRecord {
    std::uint32_t schema_version = kSchemaVersion;
    std::string timestamp_utc;
    std::string run_id;
    std::uint64_t sequence = 0;
    std::string event_id;
    Level level = Level::Debug;
    std::string component = "tip";
    std::uint32_t process_id = 0;
    std::string process_name;
    std::uint32_t thread_id = 0;
    std::string thread_name;
    std::string logger;
    std::string event;
    std::string message;
    std::string fields_json = "{}";
    std::optional<ExceptionInfo> exception;
    bool truncated = false;
    std::uint64_t original_utf8_bytes = 0;
};

struct SinkConfig {
    std::filesystem::path log_root;
    std::uint64_t segment_bytes = kDefaultSegmentBytes;
    bool retention_enabled = true;
};

std::string UuidV4();
std::string TimestampUtc();
std::string SerializeJsonLine(const DiagnosticRecord& record);
std::string SerializeTextLine(const DiagnosticRecord& record);
std::string SerializeNativeDiagnosticPayload(
    Level level,
    std::string_view run_id,
    std::string_view event_id,
    std::string_view event,
    std::string_view message);
ExceptionInfo MakeExceptionInfo(
    std::string_view type,
    std::string_view message,
    std::optional<HRESULT> hresult = std::nullopt,
    std::optional<DWORD> win32_code = std::nullopt,
    std::optional<std::string_view> code = std::nullopt) noexcept;

HRESULT ThreadCreationFailureHresult(const std::bad_alloc&) noexcept;
HRESULT ThreadCreationFailureHresult(const std::system_error&) noexcept;
HRESULT ThreadCreationFailureHresult(const std::exception&) noexcept;
HRESULT UnknownThreadCreationFailureHresult() noexcept;

class DiagnosticSink final {
public:
    explicit DiagnosticSink(SinkConfig config = {});
    DiagnosticSink(const DiagnosticSink&) = delete;
    DiagnosticSink& operator=(const DiagnosticSink&) = delete;
    ~DiagnosticSink() = default;

    bool EnsureInitialized() noexcept;
    bool initialized() const noexcept;
    const std::string& run_id() const noexcept;
    const std::filesystem::path& session_directory() const noexcept;
    std::uint32_t segment_index() const noexcept;

    std::string Log(
        Level level,
        std::string_view logger,
        std::string_view event,
        std::string_view message,
        std::string_view fields_json = "{}") noexcept;
    std::string LogException(
        Level level,
        std::string_view logger,
        std::string_view event,
        std::string_view message,
        ExceptionInfo exception,
        std::string_view fields_json = "{}") noexcept;

    void Close() noexcept;
    void RunRetention() noexcept;

private:
    enum class ChannelHealth { Healthy, Degraded, Disabled };

    std::string WriteRecord(DiagnosticRecord record);
    bool InitializeLocked() noexcept;
    bool OpenSegmentLocked(std::uint32_t index);
    bool RolloverLocked(std::size_t json_bytes, std::size_t text_bytes);
    bool WriteChannelLocked(
        HANDLE& handle,
        ChannelHealth& health,
        const std::string& data,
        const wchar_t* channel);
    void CloseSegmentLocked() noexcept;
    void Fallback(std::string_view message) const noexcept;
    DiagnosticRecord BuildRecord(
        Level level,
        std::string_view logger,
        std::string_view event,
        std::string_view message,
        std::string_view fields_json,
        std::optional<ExceptionInfo> exception);

    SinkConfig config_;
    mutable std::mutex mutex_;
    bool initialized_ = false;
    bool closed_ = false;
    std::string run_id_;
    std::filesystem::path session_directory_;
    HANDLE session_lock_ = INVALID_HANDLE_VALUE;
    HANDLE json_handle_ = INVALID_HANDLE_VALUE;
    HANDLE text_handle_ = INVALID_HANDLE_VALUE;
    ChannelHealth json_health_ = ChannelHealth::Healthy;
    ChannelHealth text_health_ = ChannelHealth::Healthy;
    std::chrono::steady_clock::time_point json_retry_after_{};
    std::chrono::steady_clock::time_point text_retry_after_{};
    std::chrono::steady_clock::time_point json_last_summary_{};
    std::chrono::steady_clock::time_point text_last_summary_{};
    std::uint64_t sequence_ = 0;
    std::uint64_t json_bytes_ = 0;
    std::uint64_t text_bytes_ = 0;
    std::uint64_t json_dropped_ = 0;
    std::uint64_t text_dropped_ = 0;
    std::uint32_t segment_index_ = 0;
};

// The singleton is intentionally allocated on first normal COM/TSF use and
// leaked. This prevents its destructor from doing file I/O under loader lock.
DiagnosticSink& NativeDiagnosticSink() noexcept;

}  // namespace caps_writer::diagnostics
