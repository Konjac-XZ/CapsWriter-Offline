#include "diagnostic_log.h"

#include <windows.h>

#include <algorithm>
#include <cassert>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <new>
#include <string>
#include <system_error>

namespace {

std::filesystem::path MakeTestRoot() {
    return std::filesystem::temp_directory_path() /
        (L"CapsWriterTipDiagnosticTest_" +
         std::to_wstring(GetCurrentProcessId()) + L"_" +
         std::filesystem::path(caps_writer::diagnostics::UuidV4()).wstring());
}

std::string ReadFile(const std::filesystem::path& path) {
    std::ifstream stream(path, std::ios::binary);
    return std::string(
        std::istreambuf_iterator<char>(stream),
        std::istreambuf_iterator<char>());
}

void CreateSparseFile(const std::filesystem::path& path, std::uint64_t bytes) {
    std::ofstream stream(path, std::ios::binary | std::ios::trunc);
    assert(stream.good());
    stream.seekp(static_cast<std::streamoff>(bytes - 1));
    stream.put('\0');
}

void TestSerialization() {
    using namespace caps_writer::diagnostics;
    DiagnosticRecord record{
        .timestamp_utc = "2026-08-13T12:01:32.123Z",
        .run_id = "11111111-1111-4111-8111-111111111111",
        .sequence = 7,
        .event_id = "22222222-2222-4222-8222-222222222222",
        .level = Level::Error,
        .process_id = 42,
        .process_name = "host.exe",
        .thread_id = 9,
        .thread_name = "worker",
        .logger = "capswriter.tsf",
        .event = "tsf.test_failed",
        .message = "line one\nline two\r\n",
        .fields_json = "{\n  \"value\": 1\r\n}",
        .exception = MakeExceptionInfo("ReadError", ""),
    };
    const std::string json = SerializeJsonLine(record);
    const std::string text = SerializeTextLine(record);
    assert(json.ends_with("\n"));
    assert(text.ends_with("\n"));
    assert(json.find("\"schema_version\":1") != std::string::npos);
    assert(json.find("\"sequence\":7") != std::string::npos);
    assert(json.find("\"message\":\"line one\\nline two\\r\\n\"") !=
        std::string::npos);
    assert(json.find("\"message\":\"<no message>\"") != std::string::npos);
    assert(json.find("\"stack\":") != std::string::npos);
    assert(json.find("\"fields\":{\"value\":1}") != std::string::npos);
    assert(std::count(json.begin(), json.end(), '\n') == 1);
    assert(text.find("line one\\nline two\\r\\n") != std::string::npos);
    assert(text.find('\r') == std::string::npos);
    assert(text.find('\n') == text.size() - 1);

    record.fields_json = "{invalid json}";
    const std::string invalid_fields = SerializeJsonLine(record);
    assert(invalid_fields.find("\"fields\":{\"serialization_error\":true}") !=
        std::string::npos);

    DiagnosticRecord default_record{};
    default_record.timestamp_utc = "2026-08-13T12:01:32.123Z";
    const std::string default_json = SerializeJsonLine(default_record);
    assert(default_json.find("\"level\":\"DEBUG\"") != std::string::npos);

    const std::string native_payload = SerializeNativeDiagnosticPayload(
        Level::Trace,
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
        "tsf.pipe.connected",
        "connected\ninternal");
    assert(native_payload.find("\"level\":\"TRACE\"") != std::string::npos);
    assert(native_payload.find("\"message\":\"connected\\ninternal\"") !=
        std::string::npos);
    assert(native_payload.find('\n') == std::string::npos);
}

void TestDllMainDoesNotInitializeLogging(const std::filesystem::path& dll_path) {
    const auto root = MakeTestRoot();
    if (!SetEnvironmentVariableW(L"CAPSWRITER_LOG_DIR", root.c_str())) {
        std::abort();
    }
    HMODULE module = LoadLibraryW(dll_path.c_str());
    if (module == nullptr || std::filesystem::exists(root)) {
        std::abort();
    }
    if (!FreeLibrary(module) || std::filesystem::exists(root)) {
        std::abort();
    }
    SetEnvironmentVariableW(L"CAPSWRITER_LOG_DIR", nullptr);
}

void TestLazySessionRolloverAndIsolation() {
    using namespace caps_writer::diagnostics;
    const auto root = MakeTestRoot();
    std::error_code error;
    {
        DiagnosticSink first(SinkConfig{
            .log_root = root,
            .segment_bytes = 1100,
            .retention_enabled = false,
        });
        assert(!std::filesystem::exists(root));
        assert(!first.initialized());

        const std::string first_event = first.Log(
            Level::Debug, "capswriter.tsf.test", "test.first", "first");
        assert(!first_event.empty());
        assert(first.initialized());
        assert(std::filesystem::exists(first.session_directory() / L"session.lock"));
        const auto first_session = first.session_directory();
        const auto first_run = first.run_id();

        for (int index = 0; index < 12; ++index) {
            first.Log(
                Level::Warning,
                "capswriter.tsf.test",
                "test.rollover",
                std::string(350, static_cast<char>('a' + (index % 20))),
                "{\"index\":" + std::to_string(index) + "}");
        }
        assert(first.segment_index() > 0);
        for (std::uint32_t index = 0; index <= first.segment_index(); ++index) {
            wchar_t json_name[64]{};
            wchar_t text_name[64]{};
            std::swprintf(json_name, std::size(json_name), L"events.s%04u.jsonl", index);
            std::swprintf(text_name, std::size(text_name), L"events.s%04u.log", index);
            assert(std::filesystem::exists(first_session / json_name));
            assert(std::filesystem::exists(first_session / text_name));
        }

        DiagnosticSink second(SinkConfig{
            .log_root = root,
            .segment_bytes = 1100,
            .retention_enabled = false,
        });
        assert(second.EnsureInitialized());
        assert(second.run_id() != first_run);
        assert(second.session_directory() != first_session);
        second.Log(Level::Debug, "capswriter.tsf.test", "test.second", "second");
        const auto second_session = second.session_directory();
        second.Close();
        assert(std::filesystem::exists(second_session / L"session.closed.json"));
        const std::string closed_marker =
            ReadFile(second_session / L"session.closed.json");
        assert(closed_marker.find("\"event\":\"logging.session_closed\"") !=
            std::string::npos);
        assert(closed_marker.find("\"level\":\"DEBUG\"") != std::string::npos);

        const std::uint32_t final_segment = first.segment_index();
        first.Close();
        assert(std::filesystem::exists(first_session / L"session.closed.json"));
        std::string json;
        std::string text;
        for (std::uint32_t index = 0; index <= final_segment; ++index) {
            wchar_t json_name[64]{};
            wchar_t text_name[64]{};
            std::swprintf(json_name, std::size(json_name), L"events.s%04u.jsonl", index);
            std::swprintf(text_name, std::size(text_name), L"events.s%04u.log", index);
            json += ReadFile(first_session / json_name);
            text += ReadFile(first_session / text_name);
        }
        assert(json.find(first_run) != std::string::npos);
        assert(text.find(first_run) != std::string::npos);
        assert(json.find(first_event) != std::string::npos);
        assert(text.find(first_event) != std::string::npos);
        std::uint64_t expected_sequence = 1;
        std::size_t cursor = 0;
        while ((cursor = json.find("\"sequence\":", cursor)) != std::string::npos) {
            cursor += std::string("\"sequence\":").size();
            assert(std::stoull(json.substr(cursor)) == expected_sequence++);
            const std::size_t event_start = json.find("\"event_id\":\"", cursor);
            assert(event_start != std::string::npos);
            const std::size_t id_start =
                event_start + std::string("\"event_id\":\"").size();
            const std::string event_id = json.substr(id_start, 36);
            assert(text.find("event_id=" + event_id) != std::string::npos);
        }
        assert(expected_sequence == 14);
        (void)expected_sequence;
    }
    std::filesystem::remove_all(root, error);
}

void TestMaximumRecordRemainsParseable() {
    using namespace caps_writer::diagnostics;
    const auto root = MakeTestRoot();
    std::error_code error;
    DiagnosticSink sink(SinkConfig{
        .log_root = root,
        .segment_bytes = kDefaultSegmentBytes,
        .retention_enabled = false,
    });
    sink.Log(
        Level::Error,
        "capswriter.tsf.test",
        "test.large",
        std::string(400 * 1024, '\x01'));
    const auto session = sink.session_directory();
    sink.Close();
    const std::string json = ReadFile(session / L"events.s0000.jsonl");
    assert(json.size() <= kMaximumRecordBytes);
    assert(json.find("\"truncated\":true") != std::string::npos);
    assert(json.front() == '{' && json.ends_with("}\n"));
    std::filesystem::remove_all(root, error);
}

void TestInitializationFailureStaysNonFatal() {
    using namespace caps_writer::diagnostics;
    const auto root = MakeTestRoot();
    std::ofstream(root).put('x');
    DiagnosticSink sink(SinkConfig{
        .log_root = root,
        .segment_bytes = kDefaultSegmentBytes,
        .retention_enabled = false,
    });
    assert(!sink.EnsureInitialized());
    assert(sink.Log(
        Level::Error, "capswriter.tsf.test", "test.fallback", "fallback").empty());
    std::error_code error;
    std::filesystem::remove(root, error);
}

void TestRetentionOrderingAndProtection() {
    using namespace caps_writer::diagnostics;
    const auto root = MakeTestRoot();
    std::error_code error;
    std::filesystem::create_directories(root, error);
    assert(!error);

    const auto old_closed = root / L"tip_20200101T000000.000Z_p1_rold";
    std::filesystem::create_directory(old_closed, error);
    assert(!error);
    CreateSparseFile(old_closed / L"events.s0000.jsonl", 1024);
    CreateSparseFile(old_closed / L"events.s0000.log", 1024);
    std::ofstream(old_closed / L"session.lock").put('\0');
    std::ofstream(old_closed / L"session.closed.json").put('\n');
    std::ofstream(old_closed / L"do-not-delete.txt").put('x');
    std::filesystem::last_write_time(
        old_closed,
        std::filesystem::file_time_type::clock::now() -
            std::chrono::hours(24 * 8),
        error);
    assert(!error);

    const auto active = root / L"tip_20260813T120000.000Z_p2_ractive";
    std::filesystem::create_directory(active, error);
    assert(!error);
    CreateSparseFile(active / L"events.s0000.jsonl", 20ULL * 1024ULL * 1024ULL);
    CreateSparseFile(active / L"events.s0000.log", 20ULL * 1024ULL * 1024ULL);
    CreateSparseFile(active / L"events.s0001.jsonl", 20ULL * 1024ULL * 1024ULL);
    CreateSparseFile(active / L"events.s0001.log", 20ULL * 1024ULL * 1024ULL);
    std::ofstream(active / L"session.lock").put('\0');

    DiagnosticSink sink(SinkConfig{
        .log_root = root,
        .segment_bytes = kDefaultSegmentBytes,
        .retention_enabled = true,
    });
    assert(sink.EnsureInitialized());
    assert(std::filesystem::exists(old_closed / L"do-not-delete.txt"));
    assert(!std::filesystem::exists(old_closed / L"events.s0000.jsonl"));
    assert(!std::filesystem::exists(old_closed / L"events.s0000.log"));
    assert(!std::filesystem::exists(active / L"events.s0000.jsonl"));
    assert(!std::filesystem::exists(active / L"events.s0000.log"));
    assert(std::filesystem::exists(active / L"events.s0001.jsonl"));
    assert(std::filesystem::exists(active / L"events.s0001.log"));
    assert(std::filesystem::exists(active / L"session.lock"));
    sink.Close();
    std::filesystem::remove_all(root, error);
}

void TestThreadCreationMappings() {
    using namespace caps_writer::diagnostics;
    const std::bad_alloc out_of_memory;
    assert(ThreadCreationFailureHresult(out_of_memory) == E_OUTOFMEMORY);

    const std::system_error denied(
        std::error_code(ERROR_ACCESS_DENIED, std::system_category()));
    assert(ThreadCreationFailureHresult(denied) ==
        HRESULT_FROM_WIN32(ERROR_ACCESS_DENIED));

    const std::runtime_error ordinary("ordinary");
    assert(ThreadCreationFailureHresult(ordinary) == E_FAIL);
    assert(UnknownThreadCreationFailureHresult() == E_FAIL);
}

}  // namespace

int main(int argc, char** argv) {
    if (argc != 2) {
        return 1;
    }
    TestDllMainDoesNotInitializeLogging(std::filesystem::path(argv[1]));
    TestSerialization();
    TestLazySessionRolloverAndIsolation();
    TestMaximumRecordRemainsParseable();
    TestInitializationFailureStaysNonFatal();
    TestRetentionOrderingAndProtection();
    TestThreadCreationMappings();
    return 0;
}
