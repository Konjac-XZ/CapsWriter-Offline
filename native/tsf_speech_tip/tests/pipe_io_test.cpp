#include "pipe_io.h"

#include <cassert>
#include <string>
#include <thread>
#include <vector>

using namespace caps_writer::tsf;

static void TestStalledReader(bool interrupt) {
    const auto name = LR"(\\.\pipe\CapsWriter.test.)" + std::to_wstring(GetCurrentProcessId());
    PipeHandle reader(CreateNamedPipeW(name.c_str(), PIPE_ACCESS_INBOUND,
        PIPE_TYPE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
        1, 4096, 4096, 0, nullptr));
    assert(reader.get() != INVALID_HANDLE_VALUE);
    PipeHandle writer(CreateFileW(name.c_str(), GENERIC_WRITE, 0, nullptr,
        OPEN_EXISTING, FILE_FLAG_OVERLAPPED, nullptr));
    assert(writer.get() != INVALID_HANDLE_VALUE);
    PipeHandle stop(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    assert(stop.get());
    // Verify that this is a working pipe before deliberately starving it.
    const char first = 'A';
    assert(WritePipeExact(writer.get(), stop.get(), &first, 1));
    const std::vector<char> payload(4 * 1024 * 1024);
    std::jthread signal;
    if (interrupt) {
        signal = std::jthread([&] {
            Sleep(100);
            SetEvent(stop.get());
        });
    }
    const auto start = GetTickCount64();
    assert(!WritePipeExact(writer.get(), stop.get(), payload.data(),
        static_cast<DWORD>(payload.size()), interrupt ? 15000 : 100));
    if (interrupt) {
        assert(WaitForSingleObject(stop.get(), 0) == WAIT_OBJECT_0);
    } else {
        assert(GetTickCount64() - start >= 75);
    }
}

int main() {
    TestStalledReader(false);
    TestStalledReader(true);
}
