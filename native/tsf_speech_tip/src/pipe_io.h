#pragma once

#include <windows.h>
#include <cstdint>

namespace caps_writer::tsf {

class PipeHandle {
public:
    explicit PipeHandle(HANDLE handle) noexcept : handle_(handle) {}
    PipeHandle(const PipeHandle&) = delete;
    PipeHandle& operator=(const PipeHandle&) = delete;
    ~PipeHandle() { reset(); }
    HANDLE get() const noexcept { return handle_; }
    void reset(HANDLE handle = nullptr) noexcept {
        if (handle_ && handle_ != INVALID_HANDLE_VALUE) {
            CloseHandle(handle_);
        }
        handle_ = handle;
    }
private:
    HANDLE handle_;
};

// A pending request borrows both its caller's buffer and this OVERLAPPED.
// Cancel and drain before either leaves scope, including on exception.
class PipeRequest {
public:
    PipeRequest(HANDLE pipe, HANDLE event) noexcept : pipe_(pipe) {
        ResetEvent(event);
        state_.hEvent = event;
    }
    PipeRequest(const PipeRequest&) = delete;
    PipeRequest& operator=(const PipeRequest&) = delete;
    ~PipeRequest() {
        if (pending_) {
            CancelIoEx(pipe_, &state_);
            DWORD ignored = 0;
            GetOverlappedResult(pipe_, &state_, &ignored, TRUE);
        }
    }
    OVERLAPPED* state() noexcept { return &state_; }
    bool pending() noexcept {
        pending_ = GetLastError() == ERROR_IO_PENDING;
        return pending_;
    }
    bool finish(DWORD& count) noexcept {
        if (!GetOverlappedResult(pipe_, &state_, &count, FALSE)) {
            return false;
        }
        pending_ = false;
        return true;
    }
private:
    HANDLE pipe_;
    OVERLAPPED state_{};
    bool pending_ = false;
};

inline bool WritePipeExact(HANDLE pipe, HANDLE stop, const void* source,
                           DWORD byte_count, DWORD timeout_ms = 2000) noexcept {
    PipeHandle event(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    if (!event.get()) return false;
    HANDLE waits[]{stop, event.get()};
    const auto started = GetTickCount64();
    const auto* cursor = static_cast<const std::uint8_t*>(source);
    DWORD total = 0;
    while (total < byte_count) {
        if (WaitForSingleObject(stop, 0) != WAIT_TIMEOUT) return false;
        PipeRequest request(pipe, event.get());
        DWORD written = 0;
        if (!WriteFile(pipe, cursor + total, byte_count - total, &written, request.state())) {
            if (!request.pending()) return false;
            const auto elapsed = GetTickCount64() - started;
            if (elapsed >= timeout_ms ||
                WaitForMultipleObjects(2, waits, FALSE, timeout_ms - static_cast<DWORD>(elapsed))
                    != WAIT_OBJECT_0 + 1 ||
                !request.finish(written)) {
                return false;
            }
        }
        if (!written) return false;
        total += written;
    }
    return true;
}

}  // namespace caps_writer::tsf
