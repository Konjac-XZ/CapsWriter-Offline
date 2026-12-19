cmake_minimum_required(VERSION 3.24)
project(CapsWriterSpeechTip LANGUAGES CXX)

# An in-process TIP cannot control which MSVCP140.dll the host loaded first.
# Keep the STL and its mutex implementation together, including in tests.
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")

add_library(CapsWriterSpeechTip SHARED
    CapsWriterSpeechTip.def
    src/diagnostic_log.cpp
    src/notepadpp_scintilla_adapter.cpp
    src/speech_tip.cpp
)

target_compile_features(CapsWriterSpeechTip PRIVATE cxx_std_20)
target_compile_definitions(CapsWriterSpeechTip PRIVATE
    UNICODE
    _UNICODE
    WIN32_LEAN_AND_MEAN
    NOMINMAX
)
target_compile_options(CapsWriterSpeechTip PRIVATE /W4 /permissive- /EHsc)
target_link_libraries(CapsWriterSpeechTip PRIVATE ole32 oleaut32 advapi32 uuid comctl32)

set_target_properties(CapsWriterSpeechTip PROPERTIES
    PREFIX ""
    OUTPUT_NAME "CapsWriterSpeechTip"
)

add_executable(VerifyTipRegistration src/verify_registration.cpp)
target_compile_features(VerifyTipRegistration PRIVATE cxx_std_20)
target_link_libraries(VerifyTipRegistration PRIVATE ole32 uuid)

include(CTest)
if(BUILD_TESTING)
    # Keep checks active under Release/RelWithDebInfo for every test below.
    add_compile_options("/FI${CMAKE_CURRENT_SOURCE_DIR}/tests/test_assertions.h")
    add_executable(PipeIoTest tests/pipe_io_test.cpp)
    target_compile_features(PipeIoTest PRIVATE cxx_std_20)
    target_include_directories(PipeIoTest PRIVATE src)
    add_test(NAME PipeIoTest COMMAND PipeIoTest)
    set_tests_properties(PipeIoTest PROPERTIES TIMEOUT 10)

    add_executable(WireProtocolTest tests/wire_protocol_test.cpp)
    target_compile_features(WireProtocolTest PRIVATE cxx_std_20)
    target_include_directories(WireProtocolTest PRIVATE src)
    add_test(NAME WireProtocolTest COMMAND WireProtocolTest
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/tsf_v1.hex")

    add_executable(HostPolicyTest tests/host_policy_test.cpp)
    target_compile_features(HostPolicyTest PRIVATE cxx_std_20)
    target_include_directories(HostPolicyTest PRIVATE src)
    target_compile_definitions(HostPolicyTest PRIVATE UNICODE _UNICODE)
    target_link_libraries(HostPolicyTest PRIVATE advapi32 ole32)
    set_target_properties(HostPolicyTest PROPERTIES OUTPUT_NAME HPScan)
    add_test(NAME HostPolicyTest
        COMMAND HostPolicyTest $<TARGET_FILE:CapsWriterSpeechTip>)
    add_executable(RuntimeCompatibilityTest tests/host_policy_test.cpp)
    target_compile_features(RuntimeCompatibilityTest PRIVATE cxx_std_20)
    target_include_directories(RuntimeCompatibilityTest PRIVATE src)
    target_compile_definitions(RuntimeCompatibilityTest PRIVATE
        UNICODE _UNICODE CAPSW_TEST_ALLOWED_HOST)
    target_link_libraries(RuntimeCompatibilityTest PRIVATE advapi32 ole32)
    add_test(NAME RuntimeCompatibilityTest
        COMMAND RuntimeCompatibilityTest $<TARGET_FILE:CapsWriterSpeechTip>)

    add_executable(DiagnosticLogTest
        src/diagnostic_log.cpp
        tests/diagnostic_log_test.cpp
    )
    target_compile_features(DiagnosticLogTest PRIVATE cxx_std_20)
    target_compile_definitions(DiagnosticLogTest PRIVATE
        UNICODE
        _UNICODE
        WIN32_LEAN_AND_MEAN
        NOMINMAX
    )
    target_compile_options(DiagnosticLogTest PRIVATE /W4 /permissive- /EHsc)
    target_include_directories(DiagnosticLogTest PRIVATE src)
    target_link_libraries(DiagnosticLogTest PRIVATE ole32)
    add_test(
        NAME DiagnosticLogTest
        COMMAND DiagnosticLogTest $<TARGET_FILE:CapsWriterSpeechTip>
    )

    add_executable(EditSessionQueueTest
        tests/edit_session_queue_test.cpp
    )
    target_compile_features(EditSessionQueueTest PRIVATE cxx_std_20)
    target_compile_definitions(EditSessionQueueTest PRIVATE
        UNICODE
        _UNICODE
        WIN32_LEAN_AND_MEAN
        NOMINMAX
    )
    target_compile_options(EditSessionQueueTest PRIVATE /W4 /permissive- /EHsc)
    target_include_directories(EditSessionQueueTest PRIVATE src)
    add_test(NAME EditSessionQueueTest COMMAND EditSessionQueueTest)

    add_executable(ContextSnapshotTest
        tests/context_snapshot_test.cpp
    )
    target_compile_features(ContextSnapshotTest PRIVATE cxx_std_20)
    target_compile_options(ContextSnapshotTest PRIVATE /W4 /permissive- /EHsc)
    target_include_directories(ContextSnapshotTest PRIVATE src)
    add_test(NAME ContextSnapshotTest COMMAND ContextSnapshotTest)

    add_executable(ScintillaTrackingTest
        src/notepadpp_scintilla_adapter.cpp
        tests/scintilla_tracking_test.cpp
    )
    target_compile_features(ScintillaTrackingTest PRIVATE cxx_std_20)
    target_compile_definitions(ScintillaTrackingTest PRIVATE
        UNICODE
        _UNICODE
        WIN32_LEAN_AND_MEAN
        NOMINMAX
    )
    if(MSVC)
        target_compile_options(ScintillaTrackingTest PRIVATE /W4 /WX /permissive-)
    endif()
    target_include_directories(ScintillaTrackingTest PRIVATE src)
    target_link_libraries(ScintillaTrackingTest PRIVATE User32 comctl32)
    add_test(NAME ScintillaTrackingTest COMMAND ScintillaTrackingTest)

    add_executable(EditRecordPolicyTest
        tests/edit_record_policy_test.cpp
    )
    target_compile_features(EditRecordPolicyTest PRIVATE cxx_std_20)
    target_compile_definitions(EditRecordPolicyTest PRIVATE
        UNICODE
        _UNICODE
        WIN32_LEAN_AND_MEAN
        NOMINMAX
    )
    target_compile_options(EditRecordPolicyTest PRIVATE /W4 /permissive- /EHsc)
    target_include_directories(EditRecordPolicyTest PRIVATE src)
    add_test(NAME EditRecordPolicyTest COMMAND EditRecordPolicyTest)

    add_executable(OutgoingFrameQueueTest
        tests/outgoing_frame_queue_test.cpp
    )
    target_compile_features(OutgoingFrameQueueTest PRIVATE cxx_std_20)
    target_compile_options(OutgoingFrameQueueTest PRIVATE /W4 /permissive- /EHsc)
    target_include_directories(OutgoingFrameQueueTest PRIVATE src)
    add_test(NAME OutgoingFrameQueueTest COMMAND OutgoingFrameQueueTest)

    add_executable(DisplayAttributesTest
        tests/display_attributes_test.cpp
    )
    target_compile_features(DisplayAttributesTest PRIVATE cxx_std_20)
    target_compile_definitions(DisplayAttributesTest PRIVATE
        UNICODE
        _UNICODE
        WIN32_LEAN_AND_MEAN
        NOMINMAX
    )
    target_compile_options(DisplayAttributesTest PRIVATE /W4 /permissive- /EHsc)
    target_include_directories(DisplayAttributesTest PRIVATE src)
    target_link_libraries(DisplayAttributesTest PRIVATE uuid)
    add_test(NAME DisplayAttributesTest COMMAND DisplayAttributesTest)

    add_executable(DisplayAttributeProviderTest
        tests/display_attribute_provider_test.cpp
    )
    target_compile_features(DisplayAttributeProviderTest PRIVATE cxx_std_20)
    target_compile_definitions(DisplayAttributeProviderTest PRIVATE
        UNICODE
        _UNICODE
        WIN32_LEAN_AND_MEAN
        NOMINMAX
    )
    target_compile_options(
        DisplayAttributeProviderTest PRIVATE /W4 /permissive- /EHsc
    )
    target_include_directories(DisplayAttributeProviderTest PRIVATE src)
    target_link_libraries(DisplayAttributeProviderTest PRIVATE ole32 oleaut32 uuid)
    add_test(
        NAME DisplayAttributeProviderTest
        COMMAND DisplayAttributeProviderTest $<TARGET_FILE:CapsWriterSpeechTip>
    )
endif()
