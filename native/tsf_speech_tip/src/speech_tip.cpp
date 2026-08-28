#include <windows.h>
#include <inputscope.h>
#include <msctf.h>
#include <oleauto.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <new>
#include <optional>
#include <string>
#include <thread>
#include <unordered_map>
#include <utility>

#include "edit_session_queue.h"
#include "edit_session_policy.h"
#include "display_attributes.h"
#include "edit_record_policy.h"
#include "context_snapshot.h"
#include "diagnostic_log.h"
#include "edit_session_watchdog.h"
#include "outgoing_frame_queue.h"
#include "protocol.h"
#include "tracking_rebase_policy.h"
#include "tracking_tail_policy.h"

using caps_writer::tsf::CompositionStyle;
using caps_writer::tsf::DisplayAttributeGuid;
using caps_writer::tsf::Frame;
using caps_writer::tsf::FrameHeader;
using caps_writer::tsf::Operation;
using caps_writer::tsf::ParseCompositionStyle;
using caps_writer::tsf::SameSession;
using caps_writer::tsf::Status;

namespace {

// {B635F2D7-83A5-462D-A3CE-DA8284B49D93}
constexpr CLSID kTextServiceClsid = {
    0xb635f2d7,
    0x83a5,
    0x462d,
    {0xa3, 0xce, 0xda, 0x82, 0x84, 0xb4, 0x9d, 0x93},
};

// {68CE1F8D-F760-4D4D-A738-BC80C01E6726}
constexpr GUID kLanguageProfileGuid = {
    0x68ce1f8d,
    0xf760,
    0x4d4d,
    {0xa7, 0x38, 0xbc, 0x80, 0xc0, 0x1e, 0x67, 0x26},
};

// {1713DD5A-68E7-4A5B-9AF6-592A595C778D}
constexpr GUID kInputScopePropertyGuid = {
    0x1713dd5a,
    0x68e7,
    0x4a5b,
    {0x9a, 0xf6, 0x59, 0x2a, 0x59, 0x5c, 0x77, 0x8d},
};

constexpr wchar_t kProfileDescription[] = L"CapsWriter Speech Composition (Experimental)";
constexpr wchar_t kWindowClassName[] = L"CapsWriter.TsfSpeechTip.Dispatch.v1";
constexpr UINT kPipeFrameMessage = WM_APP + 0x341;
constexpr UINT kPumpEditQueueMessage = WM_APP + 0x342;
constexpr UINT kForegroundChangedMessage = WM_APP + 0x343;
constexpr UINT_PTR kEditSessionWatchdogTimer = 1;
constexpr UINT kEditSessionWatchdogTimeoutMs = 750;
constexpr ULONGLONG kEditSessionRetryCooldownMs = 1000;
constexpr ULONGLONG kTrackingMaximumLifetimeMs = 120000;
constexpr std::size_t kTrackingMaximumPrefixRecoveryCharacters = 16;
constexpr LONG kTrackingSnapshotSurroundingCharacters = 1024;
constexpr DWORD kDisconnectedRetryInitialMs = 100;
constexpr DWORD kDisconnectedRetryMaximumMs = 5000;
// Foreground WinEvents are the fast path, but Electron startup can briefly
// transfer focus between sibling processes and coalesce a foreground wake.
// Keep a low-frequency recovery check so a loaded TIP cannot sleep forever
// after missing that transition.
constexpr DWORD kBackgroundRecoveryPollMs = 1000;
constexpr std::size_t kMaximumOutgoingFrames = 256;
constexpr LONG kContextSurroundingCharacters = 4096;
constexpr std::size_t kContextSelectionCharacters = 4096;

HINSTANCE g_instance = nullptr;
std::atomic<long> g_object_count{0};
std::atomic<long> g_lock_count{0};

template <typename T>
void SafeRelease(T*& value) noexcept {
    if (value != nullptr) {
        value->Release();
        value = nullptr;
    }
}

bool WriteExact(HANDLE pipe, const void* source, DWORD byte_count) {
    HANDLE write_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (write_event == nullptr) {
        return false;
    }
    const auto* cursor = static_cast<const std::uint8_t*>(source);
    DWORD total = 0;
    bool success = true;
    while (total < byte_count) {
        ResetEvent(write_event);
        OVERLAPPED overlapped{};
        overlapped.hEvent = write_event;
        DWORD written = 0;
        if (!WriteFile(
                pipe,
                cursor + total,
                byte_count - total,
                &written,
                &overlapped)) {
            if (GetLastError() != ERROR_IO_PENDING ||
                WaitForSingleObject(write_event, INFINITE) != WAIT_OBJECT_0 ||
                !GetOverlappedResult(pipe, &overlapped, &written, FALSE)) {
                success = false;
                break;
            }
        }
        if (written == 0) {
            success = false;
            break;
        }
        total += written;
    }
    CloseHandle(write_event);
    return success;
}

class TextService;

class DisplayAttributeInfo final : public ITfDisplayAttributeInfo {
public:
    explicit DisplayAttributeInfo(CompositionStyle style) noexcept
        : style_(style), attribute_(caps_writer::tsf::MakeDisplayAttribute(style)) {
        ++g_object_count;
    }

    STDMETHODIMP QueryInterface(REFIID iid, void** object) override {
        if (object == nullptr) {
            return E_INVALIDARG;
        }
        *object = nullptr;
        if (iid != IID_IUnknown && iid != IID_ITfDisplayAttributeInfo) {
            return E_NOINTERFACE;
        }
        *object = static_cast<ITfDisplayAttributeInfo*>(this);
        AddRef();
        return S_OK;
    }

    STDMETHODIMP_(ULONG) AddRef() override { return ++ref_count_; }

    STDMETHODIMP_(ULONG) Release() override {
        const ULONG remaining = --ref_count_;
        if (remaining == 0) {
            delete this;
        }
        return remaining;
    }

    STDMETHODIMP GetGUID(GUID* guid) override {
        if (guid == nullptr) {
            return E_INVALIDARG;
        }
        *guid = DisplayAttributeGuid(style_);
        return S_OK;
    }

    STDMETHODIMP GetDescription(BSTR* description) override {
        if (description == nullptr) {
            return E_INVALIDARG;
        }
        *description = SysAllocString(
            style_ == CompositionStyle::Polishing
                ? L"CapsWriter polishing composition"
                : L"CapsWriter transcription composition");
        return *description != nullptr ? S_OK : E_OUTOFMEMORY;
    }

    STDMETHODIMP GetAttributeInfo(TF_DISPLAYATTRIBUTE* attribute) override {
        if (attribute == nullptr) {
            return E_INVALIDARG;
        }
        *attribute = attribute_;
        return S_OK;
    }

    STDMETHODIMP SetAttributeInfo(const TF_DISPLAYATTRIBUTE* attribute) override {
        if (attribute == nullptr) {
            return E_INVALIDARG;
        }
        return E_NOTIMPL;
    }

    STDMETHODIMP Reset() override {
        attribute_ = caps_writer::tsf::MakeDisplayAttribute(style_);
        return S_OK;
    }

private:
    ~DisplayAttributeInfo() { --g_object_count; }

    std::atomic<ULONG> ref_count_{1};
    CompositionStyle style_;
    TF_DISPLAYATTRIBUTE attribute_{};
};

HRESULT CreateDisplayAttributeInfo(
    CompositionStyle style,
    ITfDisplayAttributeInfo** info) {
    if (info == nullptr) {
        return E_INVALIDARG;
    }
    *info = new (std::nothrow) DisplayAttributeInfo(style);
    return *info != nullptr ? S_OK : E_OUTOFMEMORY;
}

class DisplayAttributeEnumerator final : public IEnumTfDisplayAttributeInfo {
public:
    explicit DisplayAttributeEnumerator(ULONG position = 0) noexcept
        : position_(position) {
        ++g_object_count;
    }

    STDMETHODIMP QueryInterface(REFIID iid, void** object) override {
        if (object == nullptr) {
            return E_INVALIDARG;
        }
        *object = nullptr;
        if (iid != IID_IUnknown && iid != IID_IEnumTfDisplayAttributeInfo) {
            return E_NOINTERFACE;
        }
        *object = static_cast<IEnumTfDisplayAttributeInfo*>(this);
        AddRef();
        return S_OK;
    }

    STDMETHODIMP_(ULONG) AddRef() override { return ++ref_count_; }

    STDMETHODIMP_(ULONG) Release() override {
        const ULONG remaining = --ref_count_;
        if (remaining == 0) {
            delete this;
        }
        return remaining;
    }

    STDMETHODIMP Clone(IEnumTfDisplayAttributeInfo** enumeration) override {
        if (enumeration == nullptr) {
            return E_INVALIDARG;
        }
        *enumeration = new (std::nothrow) DisplayAttributeEnumerator(position_);
        return *enumeration != nullptr ? S_OK : E_OUTOFMEMORY;
    }

    STDMETHODIMP Next(
        ULONG count,
        ITfDisplayAttributeInfo** info,
        ULONG* fetched) override {
        if (info == nullptr) {
            return E_INVALIDARG;
        }
        ULONG fetched_count = 0;
        while (fetched_count < count && position_ < 2) {
            const CompositionStyle style = position_ == 0
                ? CompositionStyle::Transcription
                : CompositionStyle::Polishing;
            const HRESULT result = CreateDisplayAttributeInfo(
                style, &info[fetched_count]);
            if (FAILED(result)) {
                if (fetched != nullptr) {
                    *fetched = fetched_count;
                }
                return result;
            }
            ++position_;
            ++fetched_count;
        }
        if (fetched != nullptr) {
            *fetched = fetched_count;
        }
        return fetched_count == count ? S_OK : S_FALSE;
    }

    STDMETHODIMP Reset() override {
        position_ = 0;
        return S_OK;
    }

    STDMETHODIMP Skip(ULONG count) override {
        const ULONG remaining = 2 - std::min(position_, 2UL);
        const ULONG skipped = std::min(count, remaining);
        position_ += skipped;
        return skipped == count ? S_OK : S_FALSE;
    }

private:
    ~DisplayAttributeEnumerator() { --g_object_count; }

    std::atomic<ULONG> ref_count_{1};
    ULONG position_ = 0;
};

class EditSession final : public ITfEditSession {
public:
    EditSession(
        TextService* service,
        ITfContext* context,
        Frame frame,
        std::uint64_t request_id) noexcept;

    STDMETHODIMP QueryInterface(REFIID iid, void** object) override;
    STDMETHODIMP_(ULONG) AddRef() override;
    STDMETHODIMP_(ULONG) Release() override;
    STDMETHODIMP DoEditSession(TfEditCookie edit_cookie) override;

private:
    ~EditSession();

    std::atomic<ULONG> ref_count_{1};
    TextService* service_;
    ITfContext* context_;
    Frame frame_;
    std::uint64_t request_id_;
};

class TextService final
    : public ITfTextInputProcessorEx,
      public ITfCompositionSink,
      public ITfTextEditSink,
      public ITfDisplayAttributeProvider {
public:
    TextService() noexcept { ++g_object_count; }

    STDMETHODIMP QueryInterface(REFIID iid, void** object) override {
        if (object == nullptr) {
            return E_INVALIDARG;
        }
        *object = nullptr;
        if (iid == IID_IUnknown || iid == IID_ITfTextInputProcessor ||
            iid == IID_ITfTextInputProcessorEx) {
            *object = static_cast<ITfTextInputProcessorEx*>(this);
        } else if (iid == IID_ITfCompositionSink) {
            *object = static_cast<ITfCompositionSink*>(this);
        } else if (iid == IID_ITfTextEditSink) {
            *object = static_cast<ITfTextEditSink*>(this);
        } else if (iid == IID_ITfDisplayAttributeProvider) {
            *object = static_cast<ITfDisplayAttributeProvider*>(this);
        } else {
            return E_NOINTERFACE;
        }
        AddRef();
        return S_OK;
    }

    STDMETHODIMP_(ULONG) AddRef() override { return ++ref_count_; }

    STDMETHODIMP_(ULONG) Release() override {
        const ULONG remaining = --ref_count_;
        if (remaining == 0) {
            delete this;
        }
        return remaining;
    }

    STDMETHODIMP EnumDisplayAttributeInfo(
        IEnumTfDisplayAttributeInfo** enumeration) override {
        if (enumeration == nullptr) {
            return E_INVALIDARG;
        }
        *enumeration = new (std::nothrow) DisplayAttributeEnumerator();
        return *enumeration != nullptr ? S_OK : E_OUTOFMEMORY;
    }

    STDMETHODIMP GetDisplayAttributeInfo(
        REFGUID guid,
        ITfDisplayAttributeInfo** info) override {
        if (IsEqualGUID(guid, caps_writer::tsf::kTranscriptionDisplayAttributeGuid)) {
            return CreateDisplayAttributeInfo(CompositionStyle::Transcription, info);
        }
        if (IsEqualGUID(guid, caps_writer::tsf::kPolishingDisplayAttributeGuid)) {
            return CreateDisplayAttributeInfo(CompositionStyle::Polishing, info);
        }
        if (info != nullptr) {
            *info = nullptr;
        }
        return E_INVALIDARG;
    }

    STDMETHODIMP Activate(ITfThreadMgr* thread_manager, TfClientId client_id) override {
        return ActivateEx(thread_manager, client_id, 0);
    }

    STDMETHODIMP ActivateEx(
        ITfThreadMgr* thread_manager,
        TfClientId client_id,
        DWORD /*flags*/) override {
        auto& diagnostics = caps_writer::diagnostics::NativeDiagnosticSink();
        diagnostics.EnsureInitialized();
        if (thread_manager == nullptr || thread_manager_ != nullptr) {
            diagnostics.Log(
                caps_writer::diagnostics::Level::Error,
                "capswriter.tsf.service",
                "tsf.activation.invalid_argument",
                "TSF activation received an invalid thread manager or duplicate activation");
            return E_INVALIDARG;
        }
        thread_manager_ = thread_manager;
        thread_manager_->AddRef();
        client_id_ = client_id;
        activation_thread_id_ = GetCurrentThreadId();
        const HRESULT window_result = CreateDispatchWindow();
        if (FAILED(window_result)) {
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Error,
                "capswriter.tsf.service",
                "tsf.activation.dispatch_window_failed",
                "Failed to create the TSF dispatch window",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "HRESULT", "CreateDispatchWindow failed", window_result));
            SafeRelease(thread_manager_);
            client_id_ = TF_CLIENTID_NULL;
            return window_result;
        }
        stop_pipe_.store(false);
        pipe_wake_event_ = CreateEventW(nullptr, FALSE, FALSE, nullptr);
        if (pipe_wake_event_ == nullptr) {
            const DWORD error = GetLastError();
            const HRESULT result = HRESULT_FROM_WIN32(error);
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Error,
                "capswriter.tsf.service",
                "tsf.activation.wake_event_failed",
                "Failed to create the TIP pipe wake event",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "Win32Error", "CreateEventW failed", result, error));
            DestroyWindow(dispatch_window_);
            dispatch_window_ = nullptr;
            SafeRelease(thread_manager_);
            client_id_ = TF_CLIENTID_NULL;
            activation_thread_id_ = 0;
            return result;
        }
        foreground_hook_ = SetWinEventHook(
            EVENT_SYSTEM_FOREGROUND,
            EVENT_SYSTEM_FOREGROUND,
            nullptr,
            &TextService::ForegroundEventProc,
            0,
            0,
            WINEVENT_OUTOFCONTEXT);
        if (foreground_hook_ == nullptr) {
            const DWORD error = GetLastError();
            const HRESULT result = error == ERROR_SUCCESS
                ? E_FAIL
                : HRESULT_FROM_WIN32(error);
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Error,
                "capswriter.tsf.service",
                "tsf.activation.foreground_hook_failed",
                "Failed to install the foreground window hook",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "Win32Error", "SetWinEventHook failed", result, error));
            CloseHandle(pipe_wake_event_);
            pipe_wake_event_ = nullptr;
            DestroyWindow(dispatch_window_);
            dispatch_window_ = nullptr;
            SafeRelease(thread_manager_);
            client_id_ = TF_CLIENTID_NULL;
            activation_thread_id_ = 0;
            return result;
        }
        {
            std::scoped_lock lock(foreground_hooks_mutex_);
            foreground_hooks_[foreground_hook_] = this;
        }
        const auto cleanup_failed_activation = [this]() noexcept {
            UnregisterForegroundHook();
            if (pipe_wake_event_ != nullptr) {
                CloseHandle(pipe_wake_event_);
                pipe_wake_event_ = nullptr;
            }
            if (dispatch_window_ != nullptr) {
                DestroyWindow(dispatch_window_);
                dispatch_window_ = nullptr;
            }
            SafeRelease(thread_manager_);
            client_id_ = TF_CLIENTID_NULL;
            activation_thread_id_ = 0;
        };
        try {
            pipe_thread_ = std::thread([this] { PipeThreadMain(); });
        } catch (const std::bad_alloc& exception) {
            const HRESULT result =
                caps_writer::diagnostics::ThreadCreationFailureHresult(exception);
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.service",
                "tsf.pipe_thread.creation_failed",
                "Failed to allocate the TIP pipe thread",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "std::bad_alloc", exception.what(), result));
            cleanup_failed_activation();
            return result;
        } catch (const std::system_error& exception) {
            const HRESULT result =
                caps_writer::diagnostics::ThreadCreationFailureHresult(exception);
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.service",
                "tsf.pipe_thread.creation_failed",
                "The operating system rejected TIP pipe thread creation",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "std::system_error", exception.what(), result,
                    static_cast<DWORD>(exception.code().value()),
                    "thread_creation_system_error"));
            cleanup_failed_activation();
            return result;
        } catch (const std::exception& exception) {
            const HRESULT result =
                caps_writer::diagnostics::ThreadCreationFailureHresult(exception);
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.service",
                "tsf.pipe_thread.creation_failed",
                "TIP pipe thread creation failed",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "std::exception", exception.what(), result));
            cleanup_failed_activation();
            return result;
        } catch (...) {
            const HRESULT result =
                caps_writer::diagnostics::UnknownThreadCreationFailureHresult();
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.service",
                "tsf.pipe_thread.creation_failed",
                "TIP pipe thread creation failed with an unknown exception",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "<unknown>", "<no message>", result));
            cleanup_failed_activation();
            return result;
        }
        diagnostics.Log(
            caps_writer::diagnostics::Level::Debug,
            "capswriter.tsf.service",
            "tsf.activation.completed",
            "Native TSF speech service activated");
        InitializeDisplayAttributes();
        return S_OK;
    }

    STDMETHODIMP Deactivate() override {
        UnregisterForegroundHook();
        ResetEditSessionRecovery();
        stop_pipe_.store(true);
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
        if (pipe_thread_.joinable()) {
            pipe_thread_.join();
        }
        if (pipe_wake_event_ != nullptr) {
            CloseHandle(pipe_wake_event_);
            pipe_wake_event_ = nullptr;
        }
        if (dispatch_window_ != nullptr) {
            MSG message{};
            while (PeekMessageW(
                &message,
                dispatch_window_,
                kPipeFrameMessage,
                kPipeFrameMessage,
                PM_REMOVE)) {
                delete reinterpret_cast<Frame*>(message.lParam);
            }
            DestroyWindow(dispatch_window_);
            dispatch_window_ = nullptr;
        }
        edit_queue_.Reset();
        ClearCompositionState();
        ClearTrackedTextState();
        SafeRelease(category_manager_);
        display_attribute_atoms_.fill(TF_INVALID_GUIDATOM);
        SafeRelease(thread_manager_);
        client_id_ = TF_CLIENTID_NULL;
        activation_thread_id_ = 0;
        return S_OK;
    }

    STDMETHODIMP OnCompositionTerminated(
        TfEditCookie edit_cookie,
        ITfComposition* composition) override {
        if (composition_ == composition) {
            if (ending_composition_) {
                return S_OK;
            }
            const auto terminated_session = active_session_;
            const auto terminated_revision = last_revision_;
            Status rollback_status = Status::EditSessionFailed;
            ITfRange* range = nullptr;
            if (context_ != nullptr &&
                SUCCEEDED(composition->GetRange(&range)) &&
                range != nullptr) {
                const HRESULT text_result = range->SetText(
                    edit_cookie,
                    0,
                    original_selection_text_.data(),
                    static_cast<LONG>(original_selection_text_.size()));
                HRESULT selection_result = E_FAIL;
                if (SUCCEEDED(text_result)) {
                    TF_SELECTION selection{};
                    selection.range = range;
                    selection.style = original_selection_style_;
                    selection_result = context_->SetSelection(
                        edit_cookie, 1, &selection);
                }
                if (caps_writer::tsf::CanEndCancellation(
                        text_result, selection_result)) {
                    ClearDisplayAttribute(context_, range, edit_cookie);
                    rollback_status = Status::Applied;
                }
                range->Release();
            }
            SendCompositionTerminated(
                terminated_session, terminated_revision, rollback_status);
            ClearCompositionState();
        }
        return S_OK;
    }

    STDMETHODIMP OnEndEdit(
        ITfContext* context,
        TfEditCookie read_cookie,
        ITfEditRecord* edit_record) override {
        if (tracked_context_ != context || tracked_range_ == nullptr) {
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::NoContext,
                L"end_edit context_mismatch_or_no_range");
            return S_OK;
        }
        if (tracked_range_invalid_) {
            return S_OK;
        }
        if (tracked_started_at_ != 0 &&
            GetTickCount64() - tracked_started_at_ >=
                kTrackingMaximumLifetimeMs) {
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::InactiveSession,
                L"tracking_stopped lifetime_expired");
            ClearTrackedTextState();
            return S_OK;
        }
        ++tracking_end_edit_events_;
        const auto text_update_relevance = caps_writer::tsf::InspectTextUpdates(
            edit_record, tracked_range_, read_cookie);
        if (HasForeignCompositionIntersectingRange(
                context, tracked_range_, read_cookie)) {
            if (!tracked_foreign_composition_seen_) {
                SendTrackingDiagnostic(
                    tracked_session_,
                    tracked_revision_,
                    Status::Queued,
                    L"tracking_paused foreign_composition_active");
            }
            tracked_foreign_composition_seen_ = true;
            MaybeSendTrackingPerformanceSummary();
            return S_OK;
        }
        bool resumed_foreign_composition = false;
        if (tracked_foreign_composition_seen_) {
            tracked_foreign_composition_seen_ = false;
            resumed_foreign_composition = true;
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::Applied,
                L"tracking_resumed foreign_composition_completed");
        }
        const auto processing_started = std::chrono::steady_clock::now();
        if ((resumed_foreign_composition ||
             text_update_relevance !=
                 caps_writer::tsf::TextUpdateRelevance::None) &&
            TryRecoverTailPunctuation(context, read_cookie)) {
            RecordTrackingProcessingTime(processing_started);
            MaybeSendTrackingPerformanceSummary();
            return S_OK;
        }
        if (!resumed_foreign_composition &&
            (text_update_relevance ==
                 caps_writer::tsf::TextUpdateRelevance::None ||
             text_update_relevance ==
                 caps_writer::tsf::TextUpdateRelevance::Unrelated)) {
            if (text_update_relevance ==
                caps_writer::tsf::TextUpdateRelevance::None) {
                ++tracking_non_text_events_skipped_;
            } else {
                ++tracking_unrelated_text_events_skipped_;
            }
            MaybeSendTrackingPerformanceSummary();
            return S_OK;
        }
        std::wstring text;
        if (FAILED(ReadRangeText(tracked_range_, read_cookie, &text))) {
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::EditSessionFailed,
                L"end_edit range_read_failed");
            RecordTrackingProcessingTime(processing_started);
            MaybeSendTrackingPerformanceSummary();
            return S_OK;
        }
        bool recovered_prefix = false;
        if (tracked_text_.size() > text.size() &&
            tracked_text_.ends_with(text)) {
            const std::size_t missing = tracked_text_.size() - text.size();
            if (missing <= kTrackingMaximumPrefixRecoveryCharacters) {
                ITfRange* expanded = nullptr;
                HRESULT expand_result = tracked_range_->Clone(&expanded);
                LONG shifted = 0;
                if (SUCCEEDED(expand_result) && expanded != nullptr) {
                    expand_result = expanded->ShiftStart(
                        read_cookie,
                        -static_cast<LONG>(missing),
                        &shifted,
                        nullptr);
                }
                std::wstring candidate;
                if (SUCCEEDED(expand_result) &&
                    shifted == -static_cast<LONG>(missing)) {
                    expand_result = ReadRangeText(expanded, read_cookie, &candidate);
                }
                if (SUCCEEDED(expand_result) && candidate == tracked_text_) {
                    tracked_range_->Release();
                    tracked_range_ = expanded;
                    expanded = nullptr;
                    text = std::move(candidate);
                    recovered_prefix = true;
                }
                SafeRelease(expanded);
            }
        }
        if (text == tracked_text_) {
            SendTrackingSnapshot(
                context, tracked_range_, read_cookie, false, &text);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::Applied,
                L"end_edit unchanged chars=" + std::to_wstring(text.size()));
            RecordTrackingProcessingTime(processing_started);
            MaybeSendTrackingPerformanceSummary();
            return S_OK;
        }
        if (text.empty()) {
            const std::size_t previous_size = tracked_text_.size();
            tracked_text_.clear();
            ++tracked_revision_;
            SendTrackingSnapshot(
                context, tracked_range_, read_cookie, false, &text);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::InactiveSession,
                L"tracking_stopped range_empty old_chars=" +
                    std::to_wstring(previous_size));
            SendTrackedTextChanged();
            RecordTrackingProcessingTime(processing_started);
            ClearTrackedTextState();
            return S_OK;
        }
        const std::size_t previous_size = tracked_text_.size();
        tracked_text_ = text;
        ++tracked_revision_;
        SendTrackingSnapshot(
            context, tracked_range_, read_cookie, false, &text);
        SendTrackingDiagnostic(
            tracked_session_,
            tracked_revision_,
            Status::Applied,
            L"end_edit changed old_chars=" + std::to_wstring(previous_size) +
                L" new_chars=" + std::to_wstring(text.size()) +
                (recovered_prefix ? L" recovered_prefix=true" : L""));
        SendTrackedTextChanged();
        RecordTrackingProcessingTime(processing_started);
        MaybeSendTrackingPerformanceSummary();
        return S_OK;
    }

    HRESULT ApplyEdit(ITfContext* context, const Frame& frame, TfEditCookie edit_cookie) {
        const auto operation = static_cast<Operation>(frame.header.operation);
        Status status = Status::EditSessionFailed;
        std::wstring response_text;
        switch (operation) {
            case Operation::Begin:
                status = ApplyBegin(context, frame, edit_cookie);
                break;
            case Operation::Revise:
                status = ApplyRevision(context, frame, edit_cookie);
                break;
            case Operation::Commit:
                status = ApplyCommit(context, frame, edit_cookie);
                break;
            case Operation::Cancel:
                status = ApplyCancel(context, frame, edit_cookie);
                break;
            case Operation::QueryContext:
                status = ApplyQueryContext(context, edit_cookie, &response_text);
                break;
            case Operation::TrackingRebase:
                status = ApplyTrackingRebase(context, frame, edit_cookie);
                break;
            default:
                status = Status::InvalidFrame;
                break;
        }
        SendAck(frame, status, response_text);
        return status == Status::Applied ? S_OK : S_FALSE;
    }

    HRESULT ApplyEditIfCurrent(
        ITfContext* context,
        const Frame& frame,
        TfEditCookie edit_cookie,
        std::uint64_t request_id) {
        if (!edit_watchdog_.IsCurrent(request_id)) {
            return S_FALSE;
        }
        return ApplyEdit(context, frame, edit_cookie);
    }

    void CompleteEditSession(std::uint64_t request_id) {
        if (!edit_watchdog_.Complete(request_id)) {
            return;
        }
        DisarmEditSessionTimer();
        outstanding_frame_.reset();
        SafeRelease(outstanding_context_);
        edit_queue_.Complete();
        // Do not request the next asynchronous edit session recursively from
        // inside DoEditSession. Pump it after TSF has unwound this callback.
        if (dispatch_window_ != nullptr) {
            PostMessageW(dispatch_window_, kPumpEditQueueMessage, 0, 0);
        }
    }

private:
    ~TextService() {
        if (thread_manager_ != nullptr) {
            Deactivate();
        }
        --g_object_count;
    }

    HRESULT CreateDispatchWindow() {
        WNDCLASSEXW window_class{};
        window_class.cbSize = sizeof(window_class);
        window_class.lpfnWndProc = &TextService::WindowProc;
        window_class.hInstance = g_instance;
        window_class.lpszClassName = kWindowClassName;
        if (RegisterClassExW(&window_class) == 0 && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) {
            return HRESULT_FROM_WIN32(GetLastError());
        }
        dispatch_window_ = CreateWindowExW(
            0,
            kWindowClassName,
            L"",
            0,
            0,
            0,
            0,
            0,
            HWND_MESSAGE,
            nullptr,
            g_instance,
            this);
        return dispatch_window_ != nullptr ? S_OK : HRESULT_FROM_WIN32(GetLastError());
    }

    static LRESULT CALLBACK WindowProc(HWND window, UINT message, WPARAM wparam, LPARAM lparam) {
        TextService* service = nullptr;
        if (message == WM_NCCREATE) {
            const auto* create = reinterpret_cast<CREATESTRUCTW*>(lparam);
            service = static_cast<TextService*>(create->lpCreateParams);
            SetWindowLongPtrW(window, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(service));
        } else {
            service = reinterpret_cast<TextService*>(GetWindowLongPtrW(window, GWLP_USERDATA));
        }
        if (message == kPipeFrameMessage) {
            std::unique_ptr<Frame> frame(reinterpret_cast<Frame*>(lparam));
            if (service != nullptr && frame != nullptr) {
                service->QueueEdit(std::move(*frame));
            }
            return 0;
        }
        if (message == kPumpEditQueueMessage) {
            if (service != nullptr) {
                service->DispatchNextEdit();
            }
            return 0;
        }
        if (message == kForegroundChangedMessage) {
            if (service != nullptr) {
                service->HandleForegroundChanged();
            }
            return 0;
        }
        if (message == WM_TIMER && wparam == kEditSessionWatchdogTimer) {
            if (service != nullptr) {
                service->HandleEditSessionTimeout();
            }
            return 0;
        }
        return DefWindowProcW(window, message, wparam, lparam);
    }

    static void CALLBACK ForegroundEventProc(
        HWINEVENTHOOK hook,
        DWORD /*event*/,
        HWND /*window*/,
        LONG /*object_id*/,
        LONG /*child_id*/,
        DWORD /*event_thread*/,
        DWORD /*event_time*/) {
        std::scoped_lock lock(foreground_hooks_mutex_);
        const auto found = foreground_hooks_.find(hook);
        if (found != foreground_hooks_.end() &&
            found->second->pipe_wake_event_ != nullptr) {
            SetEvent(found->second->pipe_wake_event_);
            if (found->second->dispatch_window_ != nullptr) {
                PostMessageW(
                    found->second->dispatch_window_,
                    kForegroundChangedMessage,
                    0,
                    0);
            }
        }
    }

    void UnregisterForegroundHook() noexcept {
        if (foreground_hook_ == nullptr) {
            return;
        }
        {
            std::scoped_lock lock(foreground_hooks_mutex_);
            foreground_hooks_.erase(foreground_hook_);
        }
        UnhookWinEvent(foreground_hook_);
        foreground_hook_ = nullptr;
    }

    void InitializeDisplayAttributes() noexcept {
        display_attribute_atoms_.fill(TF_INVALID_GUIDATOM);
        HRESULT result = CoCreateInstance(
            CLSID_TF_CategoryMgr,
            nullptr,
            CLSCTX_INPROC_SERVER,
            IID_PPV_ARGS(&category_manager_));
        if (FAILED(result) || category_manager_ == nullptr) {
            SafeRelease(category_manager_);
            return;
        }
        result = category_manager_->RegisterGUID(
            caps_writer::tsf::kTranscriptionDisplayAttributeGuid,
            &display_attribute_atoms_[0]);
        if (SUCCEEDED(result)) {
            result = category_manager_->RegisterGUID(
                caps_writer::tsf::kPolishingDisplayAttributeGuid,
                &display_attribute_atoms_[1]);
        }
        if (FAILED(result)) {
            SafeRelease(category_manager_);
            display_attribute_atoms_.fill(TF_INVALID_GUIDATOM);
        }
    }

    void ApplyDisplayAttribute(
        ITfContext* context,
        ITfRange* range,
        TfEditCookie edit_cookie,
        CompositionStyle style) const noexcept {
        const std::size_t index = style == CompositionStyle::Polishing ? 1 : 0;
        const TfGuidAtom atom = display_attribute_atoms_[index];
        if (context == nullptr || range == nullptr || atom == TF_INVALID_GUIDATOM) {
            return;
        }
        ITfProperty* property = nullptr;
        if (SUCCEEDED(context->GetProperty(GUID_PROP_ATTRIBUTE, &property)) &&
            property != nullptr) {
            VARIANT value{};
            value.vt = VT_I4;
            value.lVal = atom;
            property->SetValue(edit_cookie, range, &value);
            property->Release();
        }
    }

    static void ClearDisplayAttribute(
        ITfContext* context,
        ITfRange* range,
        TfEditCookie edit_cookie) noexcept {
        if (context == nullptr || range == nullptr) {
            return;
        }
        ITfProperty* property = nullptr;
        if (SUCCEEDED(context->GetProperty(GUID_PROP_ATTRIBUTE, &property)) &&
            property != nullptr) {
            property->Clear(edit_cookie, range);
            property->Release();
        }
    }

    bool IsForegroundProcess() const noexcept {
        HWND foreground = GetForegroundWindow();
        if (foreground == nullptr) {
            return false;
        }
        DWORD foreground_process = 0;
        GetWindowThreadProcessId(foreground, &foreground_process);
        if (foreground_process == GetCurrentProcessId()) {
            return true;
        }
        // Electron and other multi-process hosts can load the TIP in one
        // process while their foreground HWND belongs to a sibling renderer.
        // Accept a same-image sibling; the focused TSF context remains the
        // final authority when the edit session is requested.
        return SameExecutableName(foreground_process, GetCurrentProcessId());
    }

    static bool SameExecutableName(DWORD left_pid, DWORD right_pid) noexcept {
        std::wstring left;
        std::wstring right;
        return ReadExecutableName(left_pid, &left) &&
            ReadExecutableName(right_pid, &right) &&
            _wcsicmp(left.c_str(), right.c_str()) == 0;
    }

    static bool ReadExecutableName(DWORD process_id, std::wstring* name) noexcept {
        if (process_id == 0 || name == nullptr) {
            return false;
        }
        HANDLE process = OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, FALSE, process_id);
        if (process == nullptr) {
            return false;
        }
        std::wstring path(32768, L'\0');
        DWORD size = static_cast<DWORD>(path.size());
        const BOOL read = QueryFullProcessImageNameW(
            process, 0, path.data(), &size);
        CloseHandle(process);
        if (!read || size == 0) {
            return false;
        }
        path.resize(size);
        const std::size_t separator = path.find_last_of(L"\\/");
        *name = separator == std::wstring::npos
            ? std::move(path)
            : path.substr(separator + 1);
        return !name->empty();
    }

    ITfContext* GetFocusedContext() const noexcept {
        if (thread_manager_ == nullptr) {
            return nullptr;
        }
        ITfDocumentMgr* document_manager = nullptr;
        ITfContext* context = nullptr;
        HRESULT result = thread_manager_->GetFocus(&document_manager);
        if (SUCCEEDED(result) && document_manager != nullptr) {
            result = document_manager->GetTop(&context);
        }
        SafeRelease(document_manager);
        if (FAILED(result)) {
            SafeRelease(context);
        }
        return context;
    }

    static bool SameComIdentity(IUnknown* left, IUnknown* right) noexcept {
        if (left == nullptr || right == nullptr) {
            return left == right;
        }
        IUnknown* left_identity = nullptr;
        IUnknown* right_identity = nullptr;
        const HRESULT left_result = left->QueryInterface(
            IID_IUnknown, reinterpret_cast<void**>(&left_identity));
        const HRESULT right_result = right->QueryInterface(
            IID_IUnknown, reinterpret_cast<void**>(&right_identity));
        const bool same = SUCCEEDED(left_result) && SUCCEEDED(right_result) &&
            left_identity == right_identity;
        SafeRelease(left_identity);
        SafeRelease(right_identity);
        return same;
    }

    void DisarmEditSessionTimer() noexcept {
        if (dispatch_window_ != nullptr) {
            KillTimer(dispatch_window_, kEditSessionWatchdogTimer);
        }
    }

    bool ArmEditSessionWatchdog(
        std::uint64_t request_id,
        const Frame& frame,
        ITfContext* context) {
        outstanding_frame_ = frame;
        SafeRelease(outstanding_context_);
        outstanding_context_ = context;
        outstanding_context_->AddRef();
        if (SetTimer(
                dispatch_window_,
                kEditSessionWatchdogTimer,
                kEditSessionWatchdogTimeoutMs,
                nullptr) != 0) {
            return true;
        }
        edit_watchdog_.Complete(request_id);
        outstanding_frame_.reset();
        SafeRelease(outstanding_context_);
        return false;
    }

    void SendEditSessionWatchdogEvent(const Frame& expired) {
        if (!connected_.load()) {
            return;
        }
        Frame event{};
        event.header.magic = caps_writer::tsf::kMagic;
        event.header.version = caps_writer::tsf::kVersion;
        event.header.operation = static_cast<std::uint16_t>(
            Operation::EditSessionWatchdog);
        event.header.session_id = expired.header.session_id;
        event.header.revision = expired.header.revision;
        event.header.status = static_cast<std::uint32_t>(
            Status::EditSessionTimeout);
        {
            std::scoped_lock lock(outgoing_mutex_);
            if (outgoing_.size() >= kMaximumOutgoingFrames) {
                outgoing_.pop_front();
            }
            outgoing_.push_back(event);
        }
    }

    void RequestPipeRestart() noexcept {
        restart_pipe_.store(true);
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
    }

    void HandleEditSessionTimeout() {
        const auto expired_id = edit_watchdog_.Expire();
        if (!expired_id.has_value() || !outstanding_frame_.has_value()) {
            return;
        }
        DisarmEditSessionTimer();
        Frame expired = std::move(*outstanding_frame_);
        outstanding_frame_.reset();
        SafeRelease(quarantined_context_);
        quarantined_context_ = outstanding_context_;
        outstanding_context_ = nullptr;
        edit_session_quarantined_ = true;
        saw_background_since_timeout_ = false;
        quarantine_retry_after_ = GetTickCount64() + kEditSessionRetryCooldownMs;

        auto abandoned = edit_queue_.AbandonAndDrain();
        SendAck(expired, Status::EditSessionTimeout);
        for (const Frame& pending : abandoned) {
            SendAck(pending, Status::EditSessionTimeout);
        }
        SendEditSessionWatchdogEvent(expired);
        RequestPipeRestart();
    }

    void EnqueueRecoveryCancel() {
        if (composition_ == nullptr || context_ == nullptr) {
            return;
        }
        Frame cancel{};
        cancel.header.magic = caps_writer::tsf::kMagic;
        cancel.header.version = caps_writer::tsf::kVersion;
        cancel.header.operation = static_cast<std::uint16_t>(Operation::Cancel);
        cancel.header.session_id = active_session_;
        cancel.header.revision = last_revision_ + 1;
        edit_queue_.Push(std::move(cancel));
    }

    void RecoverEditSessionQueue() {
        edit_session_quarantined_ = false;
        saw_background_since_timeout_ = false;
        quarantine_retry_after_ = 0;
        SafeRelease(quarantined_context_);
        EnqueueRecoveryCancel();
    }

    bool TryRecoverEditSessionQueue() {
        if (!edit_session_quarantined_) {
            return true;
        }
        ITfContext* focused = GetFocusedContext();
        const bool context_changed = focused != nullptr &&
            !SameComIdentity(focused, quarantined_context_);
        SafeRelease(focused);
        const bool cooldown_elapsed = GetTickCount64() >= quarantine_retry_after_;
        if (!context_changed && !saw_background_since_timeout_ &&
            !cooldown_elapsed) {
            return false;
        }
        RecoverEditSessionQueue();
        return true;
    }

    void HandleForegroundChanged() {
        if (!edit_session_quarantined_) {
            return;
        }
        if (!IsForegroundProcess()) {
            saw_background_since_timeout_ = true;
            return;
        }
        if (saw_background_since_timeout_) {
            RecoverEditSessionQueue();
            DispatchNextEdit();
        }
    }

    void ResetEditSessionRecovery() noexcept {
        DisarmEditSessionTimer();
        edit_watchdog_.Reset();
        outstanding_frame_.reset();
        SafeRelease(outstanding_context_);
        SafeRelease(quarantined_context_);
        edit_session_quarantined_ = false;
        saw_background_since_timeout_ = false;
        quarantine_retry_after_ = 0;
    }

    void QueueEdit(Frame frame) {
        const auto operation = static_cast<Operation>(frame.header.operation);
        if (operation == Operation::Ping) {
            SendAck(frame, Status::Applied);
            return;
        }
        if (!TryRecoverEditSessionQueue()) {
            SendAck(frame, Status::EditSessionTimeout);
            return;
        }
        if ((operation == Operation::Begin || operation == Operation::QueryContext) &&
            !IsForegroundProcess()) {
            SendAck(frame, Status::IgnoredNotForeground);
            return;
        }

        auto superseded = edit_queue_.Push(std::move(frame));
        if (superseded.has_value()) {
            SendAck(*superseded, Status::StaleRevision);
        }
        DispatchNextEdit();
    }

    void DispatchNextEdit() {
        while (auto next = edit_queue_.StartNext()) {
            Frame frame = std::move(*next);
            const auto operation = static_cast<Operation>(frame.header.operation);
            ITfContext* context = nullptr;
            if (operation == Operation::TrackingRebase) {
                if (tracked_context_ == nullptr || tracked_range_ == nullptr ||
                    !SameSession(tracked_session_, frame.header.session_id)) {
                    SendAck(frame, Status::InactiveSession);
                    edit_queue_.Complete();
                    continue;
                }
                context = tracked_context_;
                context->AddRef();
            } else if (operation == Operation::QueryContext &&
                composition_ != nullptr && context_ != nullptr) {
                context = context_;
                context->AddRef();
            } else if (operation == Operation::Begin ||
                       operation == Operation::QueryContext) {
                context = GetFocusedContext();
                if (context == nullptr) {
                    SendAck(frame, Status::NoContext);
                    edit_queue_.Complete();
                    continue;
                }
            } else {
                if (context_ == nullptr ||
                    !SameSession(active_session_, frame.header.session_id)) {
                    SendAck(frame, Status::InactiveSession);
                    edit_queue_.Complete();
                    continue;
                }
                context = context_;
                context->AddRef();
            }

            Frame request_frame = frame;
            const std::uint64_t request_id = edit_watchdog_.Begin();
            auto* edit_session = new (std::nothrow) EditSession(
                this, context, std::move(frame), request_id);
            if (edit_session == nullptr) {
                edit_watchdog_.Complete(request_id);
                context->Release();
                SendAck(request_frame, Status::EditSessionFailed);
                edit_queue_.Complete();
                continue;
            }
            if (!ArmEditSessionWatchdog(request_id, request_frame, context)) {
                context->Release();
                edit_session->Release();
                SendAck(request_frame, Status::EditSessionFailed);
                edit_queue_.Complete();
                continue;
            }
            HRESULT session_result = E_FAIL;
            const DWORD edit_flags = operation == Operation::QueryContext
                ? TF_ES_ASYNC | TF_ES_READ
                : TF_ES_ASYNC | TF_ES_READWRITE;
            const HRESULT request_result = context->RequestEditSession(
                client_id_,
                edit_session,
                edit_flags,
                &session_result);
            context->Release();
            edit_session->Release();
            if (FAILED(request_result) || FAILED(session_result)) {
                if (edit_watchdog_.Complete(request_id)) {
                    DisarmEditSessionTimer();
                    outstanding_frame_.reset();
                    SafeRelease(outstanding_context_);
                    SendAck(request_frame, Status::EditSessionFailed);
                    edit_queue_.Complete();
                }
                continue;
            }
            return;
        }
    }

    Status ApplyBegin(ITfContext* context, const Frame& frame, TfEditCookie edit_cookie) {
        if (composition_ != nullptr) {
            return SameSession(active_session_, frame.header.session_id)
                ? Status::StaleRevision
                : Status::InactiveSession;
        }

        // A committed range can have forward gravity in some hosts. Stop the
        // previous tracker before our own BEGIN text can be mistaken for a
        // user edit to the preceding history item.
        ClearTrackedTextState();

        TF_SELECTION selection{};
        ULONG fetched = 0;
        HRESULT result = context->GetSelection(
            edit_cookie, TF_DEFAULT_SELECTION, 1, &selection, &fetched);
        if (FAILED(result) || fetched != 1 || selection.range == nullptr) {
            return Status::NoContext;
        }
        std::wstring original_selection_text;
        result = ReadRangeText(selection.range, edit_cookie, &original_selection_text);
        ITfContextComposition* context_composition = nullptr;
        if (SUCCEEDED(result)) {
            result = context->QueryInterface(IID_PPV_ARGS(&context_composition));
        }
        if (SUCCEEDED(result)) {
            result = context_composition->StartComposition(
                edit_cookie,
                selection.range,
                this,
                &composition_);
            context_composition->Release();
            if (SUCCEEDED(result) && composition_ == nullptr) {
                result = E_FAIL;
            }
        }
        if (SUCCEEDED(result)) {
            result = selection.range->SetText(
                edit_cookie,
                0,
                frame.text.data(),
                static_cast<LONG>(frame.text.size()));
            if (FAILED(result) && composition_ != nullptr) {
                composition_->EndComposition(edit_cookie);
                SafeRelease(composition_);
            }
        }
        if (SUCCEEDED(result)) {
            ApplyDisplayAttribute(
                context,
                selection.range,
                edit_cookie,
                ParseCompositionStyle(frame.header.status));
            SetCaretAtEnd(context, selection.range, edit_cookie);
            context_ = context;
            context_->AddRef();
            active_session_ = frame.header.session_id;
            last_revision_ = frame.header.revision;
            original_selection_text_ = std::move(original_selection_text);
            original_selection_style_ = selection.style;
            composition_active_.store(true);
        }
        selection.range->Release();
        return SUCCEEDED(result) ? Status::Applied : Status::EditSessionFailed;
    }

    Status ApplyRevision(ITfContext* context, const Frame& frame, TfEditCookie edit_cookie) {
        if (composition_ == nullptr || !SameSession(active_session_, frame.header.session_id)) {
            return Status::InactiveSession;
        }
        if (frame.header.revision <= last_revision_) {
            return Status::StaleRevision;
        }
        ITfRange* range = nullptr;
        HRESULT result = composition_->GetRange(&range);
        if (SUCCEEDED(result) && range != nullptr) {
            result = range->SetText(
                edit_cookie,
                0,
                frame.text.data(),
                static_cast<LONG>(frame.text.size()));
            if (SUCCEEDED(result)) {
                ApplyDisplayAttribute(
                    context,
                    range,
                    edit_cookie,
                    ParseCompositionStyle(frame.header.status));
                SetCaretAtEnd(context, range, edit_cookie);
                last_revision_ = frame.header.revision;
            }
            range->Release();
        }
        return SUCCEEDED(result) ? Status::Applied : Status::EditSessionFailed;
    }

    Status ApplyCommit(ITfContext* context, const Frame& frame, TfEditCookie edit_cookie) {
        if (composition_ == nullptr || !SameSession(active_session_, frame.header.session_id)) {
            return Status::InactiveSession;
        }
        if (frame.header.revision <= last_revision_) {
            return Status::StaleRevision;
        }
        ITfComposition* composition = composition_;
        composition->AddRef();
        ITfRange* range = nullptr;
        composition->GetRange(&range);
        ITfRange* tracked_range = nullptr;
        std::wstring committed_text;
        if (range != nullptr) {
            if (SUCCEEDED(ReadRangeText(range, edit_cookie, &committed_text))) {
                range->Clone(&tracked_range);
            }
        }
        ending_composition_ = true;
        const HRESULT result = composition->EndComposition(edit_cookie);
        ending_composition_ = false;
        composition->Release();
        if (SUCCEEDED(result)) {
            ClearDisplayAttribute(context, range, edit_cookie);
            StartTrackingCommittedText(
                context,
                tracked_range,
                frame.header.session_id,
                frame.header.revision,
                committed_text,
                edit_cookie);
            ClearCompositionState();
        }
        SafeRelease(tracked_range);
        SafeRelease(range);
        return SUCCEEDED(result) ? Status::Applied : Status::EditSessionFailed;
    }

    Status ApplyTrackingRebase(
        ITfContext* context,
        const Frame& frame,
        TfEditCookie edit_cookie) {
        if (tracked_context_ == nullptr || tracked_range_ == nullptr ||
            !SameComIdentity(context, tracked_context_) ||
            !SameSession(tracked_session_, frame.header.session_id)) {
            return Status::InactiveSession;
        }
        if (frame.header.revision != tracked_revision_) {
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::StaleRevision,
                L"tracking_rebase rejected reason=stale_revision requested=" +
                    std::to_wstring(frame.header.revision));
            return Status::StaleRevision;
        }

        const auto validation = caps_writer::tsf::ValidateTrackingRebase(
            tracked_text_, frame.text);
        if (validation ==
            caps_writer::tsf::TrackingRebaseValidation::Idempotent) {
            SendTrackingSnapshot(
                context, tracked_range_, edit_cookie, false, &tracked_text_);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::Applied,
                L"tracking_rebase idempotent chars=" +
                    std::to_wstring(tracked_text_.size()));
            return Status::Applied;
        }
        if (validation != caps_writer::tsf::TrackingRebaseValidation::Extend) {
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::InvalidFrame,
                L"tracking_rebase rejected reason=boundary_validation");
            return Status::InvalidFrame;
        }

        const std::size_t extension_size =
            frame.text.size() - tracked_text_.size();
        ITfRange* expanded = nullptr;
        HRESULT result = tracked_range_->Clone(&expanded);
        LONG shifted = 0;
        if (SUCCEEDED(result) && expanded != nullptr) {
            result = expanded->ShiftEnd(
                edit_cookie,
                static_cast<LONG>(extension_size),
                &shifted,
                nullptr);
        }
        if (FAILED(result) || expanded == nullptr ||
            shifted != static_cast<LONG>(extension_size)) {
            SafeRelease(expanded);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::EditSessionFailed,
                L"tracking_rebase rejected reason=shift_failed delta=" +
                    std::to_wstring(extension_size));
            return Status::EditSessionFailed;
        }

        std::wstring observed;
        result = ReadRangeText(expanded, edit_cookie, &observed);
        if (FAILED(result) || observed != frame.text) {
            SafeRelease(expanded);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::EditSessionFailed,
                L"tracking_rebase rejected reason=payload_mismatch old_chars=" +
                    std::to_wstring(tracked_text_.size()) +
                    L" requested_chars=" + std::to_wstring(frame.text.size()));
            return Status::EditSessionFailed;
        }
        result = expanded->SetGravity(
            edit_cookie, TF_GRAVITY_FORWARD, TF_GRAVITY_BACKWARD);
        if (FAILED(result)) {
            SafeRelease(expanded);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::EditSessionFailed,
                L"tracking_rebase rejected reason=gravity_failed");
            return Status::EditSessionFailed;
        }

        const std::size_t previous_size = tracked_text_.size();
        SafeRelease(tracked_range_);
        tracked_range_ = expanded;
        tracked_text_ = frame.text;
        SendTrackingSnapshot(
            context, tracked_range_, edit_cookie, false, &tracked_text_);
        SendTrackingDiagnostic(
            tracked_session_,
            tracked_revision_,
            Status::Applied,
            L"tracking_rebase applied old_chars=" +
                std::to_wstring(previous_size) +
                L" new_chars=" + std::to_wstring(tracked_text_.size()) +
                L" delta=" + std::to_wstring(extension_size));
        return Status::Applied;
    }

    bool TryRecoverTailPunctuation(
        ITfContext* context,
        TfEditCookie edit_cookie) {
        if (tracked_range_ == nullptr) {
            return false;
        }

        std::wstring current_text;
        if (FAILED(ReadRangeText(tracked_range_, edit_cookie, &current_text)) ||
            current_text.empty()) {
            return false;
        }
        ITfRange* lookahead_range = nullptr;
        HRESULT result = tracked_range_->Clone(&lookahead_range);
        LONG shifted = 0;
        if (SUCCEEDED(result) && lookahead_range != nullptr) {
            result = lookahead_range->ShiftEnd(
                edit_cookie,
                static_cast<LONG>(
                    caps_writer::tsf::kMaximumTrackingTailPunctuationUnits),
                &shifted,
                nullptr);
        }
        std::wstring lookahead_text;
        if (SUCCEEDED(result) && shifted > 0) {
            result = ReadRangeText(
                lookahead_range, edit_cookie, &lookahead_text);
        }
        SafeRelease(lookahead_range);
        if (FAILED(result) || lookahead_text.size() <= current_text.size() ||
            !lookahead_text.starts_with(current_text)) {
            return false;
        }

        const std::wstring_view following(
            lookahead_text.data() + current_text.size(),
            lookahead_text.size() - current_text.size());
        const std::size_t extension =
            caps_writer::tsf::SelectTrackingTailPunctuationExtension(
                tracked_text_, current_text, following);
        if (extension == 0) {
            return false;
        }

        ITfRange* recovered = nullptr;
        result = tracked_range_->Clone(&recovered);
        shifted = 0;
        if (SUCCEEDED(result) && recovered != nullptr) {
            result = recovered->ShiftEnd(
                edit_cookie,
                static_cast<LONG>(extension),
                &shifted,
                nullptr);
        }
        std::wstring candidate;
        if (SUCCEEDED(result) &&
            shifted == static_cast<LONG>(extension)) {
            result = ReadRangeText(recovered, edit_cookie, &candidate);
        }
        const std::wstring expected =
            current_text + std::wstring(following.substr(0, extension));
        if (FAILED(result) || candidate != expected) {
            SafeRelease(recovered);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::EditSessionFailed,
                L"tracking_tail punctuation_rejected reason=shift_or_read");
            return false;
        }
        result = recovered->SetGravity(
            edit_cookie, TF_GRAVITY_FORWARD, TF_GRAVITY_BACKWARD);
        if (FAILED(result)) {
            SafeRelease(recovered);
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::EditSessionFailed,
                L"tracking_tail punctuation_rejected reason=gravity");
            return false;
        }

        const std::size_t previous_size = tracked_text_.size();
        SafeRelease(tracked_range_);
        tracked_range_ = recovered;
        tracked_text_ = std::move(candidate);
        ++tracked_revision_;
        SendTrackingSnapshot(
            context, tracked_range_, edit_cookie, false, &tracked_text_);
        SendTrackingDiagnostic(
            tracked_session_,
            tracked_revision_,
            Status::Applied,
            L"tracking_tail punctuation_applied old_chars=" +
                std::to_wstring(previous_size) +
                L" new_chars=" + std::to_wstring(tracked_text_.size()) +
                L" delta=" + std::to_wstring(extension));
        SendTrackedTextChanged();
        return true;
    }

    Status ApplyCancel(ITfContext* context, const Frame& frame, TfEditCookie edit_cookie) {
        if (composition_ == nullptr || !SameSession(active_session_, frame.header.session_id)) {
            return Status::InactiveSession;
        }
        ITfRange* range = nullptr;
        const HRESULT range_result = composition_->GetRange(&range);
        if (FAILED(range_result) || range == nullptr) {
            SafeRelease(range);
            return Status::EditSessionFailed;
        }
        const HRESULT text_restore_result = range->SetText(
            edit_cookie,
            0,
            original_selection_text_.data(),
            static_cast<LONG>(original_selection_text_.size()));
        const TF_SELECTIONSTYLE original_selection_style = original_selection_style_;
        HRESULT selection_restore_result = E_FAIL;
        if (SUCCEEDED(text_restore_result)) {
            TF_SELECTION selection{};
            selection.range = range;
            selection.style = original_selection_style;
            selection_restore_result = context->SetSelection(
                edit_cookie, 1, &selection);
        }
        if (!caps_writer::tsf::CanEndCancellation(
                text_restore_result, selection_restore_result)) {
            range->Release();
            return Status::EditSessionFailed;
        }

        ITfComposition* composition = composition_;
        if (composition == nullptr) {
            range->Release();
            return Status::InactiveSession;
        }
        composition->AddRef();
        ending_composition_ = true;
        const HRESULT end_result = composition->EndComposition(edit_cookie);
        ending_composition_ = false;
        composition->Release();
        if (SUCCEEDED(end_result)) {
            ClearDisplayAttribute(context, range, edit_cookie);
            ClearCompositionState();
        }
        range->Release();
        return SUCCEEDED(end_result) ? Status::Applied : Status::EditSessionFailed;
    }

    Status ApplyQueryContext(
        ITfContext* context,
        TfEditCookie edit_cookie,
        std::wstring* payload) {
        if (context == nullptr || payload == nullptr) {
            return Status::NoContext;
        }

        ITfRange* range = nullptr;
        TF_SELECTIONSTYLE selection_style{};
        std::wstring selection_text;
        HRESULT result = E_FAIL;
        if (composition_ != nullptr && context == context_) {
            result = composition_->GetRange(&range);
            selection_style = original_selection_style_;
            selection_text = original_selection_text_;
        } else {
            TF_SELECTION selection{};
            ULONG fetched = 0;
            result = context->GetSelection(
                edit_cookie, TF_DEFAULT_SELECTION, 1, &selection, &fetched);
            if (SUCCEEDED(result) && fetched == 1 && selection.range != nullptr) {
                range = selection.range;
                selection_style = selection.style;
            } else {
                SafeRelease(selection.range);
                return Status::NoContext;
            }
        }
        if (FAILED(result) || range == nullptr) {
            SafeRelease(range);
            return Status::NoContext;
        }
        if (IsSensitiveInputScope(context, range, edit_cookie)) {
            range->Release();
            *payload = caps_writer::tsf::EncodeContextSnapshot(
                L"", L"", L"", static_cast<unsigned long>(TF_AE_NONE));
            return Status::Applied;
        }
        if (composition_ == nullptr || context != context_) {
            result = ReadRangeTextLimited(
                range,
                edit_cookie,
                kContextSelectionCharacters,
                &selection_text);
            if (FAILED(result)) {
                range->Release();
                return Status::EditSessionFailed;
            }
        }

        std::wstring prefix;
        std::wstring suffix;
        result = ReadSurroundingText(
            range,
            edit_cookie,
            kContextSurroundingCharacters,
            &prefix,
            &suffix);
        range->Release();
        if (FAILED(result)) {
            return Status::EditSessionFailed;
        }

        *payload = caps_writer::tsf::EncodeContextSnapshot(
            prefix,
            selection_text,
            suffix,
            static_cast<unsigned long>(selection_style.ase));
        return Status::Applied;
    }

    static HRESULT ReadRangeText(
        ITfRange* source,
        TfEditCookie edit_cookie,
        std::wstring* text) {
        if (source == nullptr || text == nullptr) {
            return E_INVALIDARG;
        }
        ITfRange* reader = nullptr;
        HRESULT result = source->Clone(&reader);
        if (FAILED(result) || reader == nullptr) {
            return FAILED(result) ? result : E_FAIL;
        }
        constexpr ULONG kBufferCharacters = 1024;
        wchar_t buffer[kBufferCharacters];
        while (SUCCEEDED(result)) {
            ULONG fetched = 0;
            result = reader->GetText(
                edit_cookie,
                TF_TF_MOVESTART,
                buffer,
                kBufferCharacters,
                &fetched);
            if (FAILED(result) || fetched == 0) {
                break;
            }
            text->append(buffer, fetched);
        }
        reader->Release();
        return result;
    }

    static HRESULT ReadRangeTextLimited(
        ITfRange* source,
        TfEditCookie edit_cookie,
        std::size_t maximum_characters,
        std::wstring* text) {
        if (source == nullptr || text == nullptr) {
            return E_INVALIDARG;
        }
        ITfRange* reader = nullptr;
        HRESULT result = source->Clone(&reader);
        if (FAILED(result) || reader == nullptr) {
            return FAILED(result) ? result : E_FAIL;
        }
        constexpr ULONG kBufferCharacters = 1024;
        wchar_t buffer[kBufferCharacters];
        while (SUCCEEDED(result) && text->size() < maximum_characters) {
            const auto remaining = maximum_characters - text->size();
            const ULONG requested = static_cast<ULONG>(
                std::min<std::size_t>(kBufferCharacters, remaining));
            ULONG fetched = 0;
            result = reader->GetText(
                edit_cookie,
                TF_TF_MOVESTART,
                buffer,
                requested,
                &fetched);
            if (FAILED(result) || fetched == 0) {
                break;
            }
            text->append(buffer, fetched);
        }
        reader->Release();
        return result;
    }

    static HRESULT ReadSurroundingText(
        ITfRange* source,
        TfEditCookie edit_cookie,
        LONG maximum_characters,
        std::wstring* prefix,
        std::wstring* suffix) {
        if (source == nullptr || prefix == nullptr || suffix == nullptr) {
            return E_INVALIDARG;
        }

        ITfRange* before = nullptr;
        HRESULT result = source->Clone(&before);
        if (SUCCEEDED(result) && before != nullptr) {
            result = before->Collapse(edit_cookie, TF_ANCHOR_START);
        }
        LONG shifted = 0;
        if (SUCCEEDED(result)) {
            result = before->ShiftStart(
                edit_cookie, -maximum_characters, &shifted, nullptr);
        }
        if (SUCCEEDED(result)) {
            result = ReadRangeTextLimited(
                before,
                edit_cookie,
                static_cast<std::size_t>(maximum_characters),
                prefix);
        }
        SafeRelease(before);
        if (FAILED(result)) {
            return result;
        }

        ITfRange* after = nullptr;
        result = source->Clone(&after);
        if (SUCCEEDED(result) && after != nullptr) {
            result = after->Collapse(edit_cookie, TF_ANCHOR_END);
        }
        shifted = 0;
        if (SUCCEEDED(result)) {
            result = after->ShiftEnd(
                edit_cookie, maximum_characters, &shifted, nullptr);
        }
        if (SUCCEEDED(result)) {
            result = ReadRangeTextLimited(
                after,
                edit_cookie,
                static_cast<std::size_t>(maximum_characters),
                suffix);
        }
        SafeRelease(after);
        return result;
    }

    static bool IsSensitiveInputScope(
        ITfContext* context,
        ITfRange* range,
        TfEditCookie edit_cookie) {
        ITfReadOnlyProperty* property = nullptr;
        if (FAILED(context->GetAppProperty(kInputScopePropertyGuid, &property)) ||
            property == nullptr) {
            return false;
        }

        VARIANT value;
        VariantInit(&value);
        const HRESULT value_result = property->GetValue(edit_cookie, range, &value);
        property->Release();
        if (FAILED(value_result) || value.vt != VT_UNKNOWN || value.punkVal == nullptr) {
            VariantClear(&value);
            return false;
        }

        ITfInputScope* input_scope = nullptr;
        const HRESULT scope_result = value.punkVal->QueryInterface(
            IID_PPV_ARGS(&input_scope));
        VariantClear(&value);
        if (FAILED(scope_result) || input_scope == nullptr) {
            return false;
        }

        InputScope* scopes = nullptr;
        UINT count = 0;
        bool sensitive = false;
        if (SUCCEEDED(input_scope->GetInputScopes(&scopes, &count))) {
            for (UINT index = 0; index < count; ++index) {
                switch (scopes[index]) {
                    case IS_PASSWORD:
                    case IS_PRIVATE:
                    case IS_NUMERIC_PASSWORD:
                    case IS_NUMERIC_PIN:
                    case IS_ALPHANUMERIC_PIN:
                    case IS_ALPHANUMERIC_PIN_SET:
                        sensitive = true;
                        break;
                    default:
                        break;
                }
                if (sensitive) {
                    break;
                }
            }
        }
        CoTaskMemFree(scopes);
        input_scope->Release();
        return sensitive;
    }

    static void SetCaretAtEnd(ITfContext* context, ITfRange* source, TfEditCookie edit_cookie) {
        ITfRange* caret = nullptr;
        if (SUCCEEDED(source->Clone(&caret)) && caret != nullptr) {
            if (SUCCEEDED(caret->Collapse(edit_cookie, TF_ANCHOR_END))) {
                TF_SELECTION selection{};
                selection.range = caret;
                selection.style.ase = TF_AE_NONE;
                selection.style.fInterimChar = FALSE;
                context->SetSelection(edit_cookie, 1, &selection);
            }
            caret->Release();
        }
    }

    void ClearCompositionState() noexcept {
        composition_active_.store(false);
        SafeRelease(composition_);
        SafeRelease(context_);
        active_session_.fill(0);
        last_revision_ = 0;
        original_selection_text_.clear();
        original_selection_style_ = {};
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
    }

    void StartTrackingCommittedText(
        ITfContext* context,
        ITfRange* range,
        const std::array<std::uint8_t, 16>& session_id,
        std::uint64_t revision,
        const std::wstring& text,
        TfEditCookie edit_cookie) {
        ClearTrackedTextState();
        if (context == nullptr || range == nullptr) {
            SendTrackingDiagnostic(
                session_id,
                revision,
                Status::NoContext,
                L"tracking_start missing_context_or_range");
            return;
        }
        const HRESULT gravity_result = range->SetGravity(
            edit_cookie, TF_GRAVITY_FORWARD, TF_GRAVITY_BACKWARD);
        if (FAILED(gravity_result)) {
            SendTrackingDiagnostic(
                session_id,
                revision,
                Status::EditSessionFailed,
                L"tracking_start inward_gravity_failed hr=" +
                    std::to_wstring(static_cast<std::int64_t>(gravity_result)));
            return;
        }
        ITfSource* source = nullptr;
        if (FAILED(context->QueryInterface(IID_PPV_ARGS(&source))) || source == nullptr) {
            SendTrackingDiagnostic(
                session_id,
                revision,
                Status::NoContext,
                L"tracking_start context_has_no_source");
            return;
        }
        DWORD cookie = TF_INVALID_COOKIE;
        const HRESULT result = source->AdviseSink(
            IID_ITfTextEditSink,
            static_cast<ITfTextEditSink*>(this),
            &cookie);
        source->Release();
        if (FAILED(result)) {
            SendTrackingDiagnostic(
                session_id,
                revision,
                Status::EditSessionFailed,
                L"tracking_start advise_sink_failed hr=" +
                    std::to_wstring(static_cast<std::int64_t>(result)));
            return;
        }
        tracked_context_ = context;
        tracked_context_->AddRef();
        tracked_range_ = range;
        tracked_range_->AddRef();
        tracked_session_ = session_id;
        tracked_revision_ = revision;
        tracked_sink_cookie_ = cookie;
        tracked_text_ = text;
        tracked_started_at_ = GetTickCount64();
        tracked_range_invalid_ = false;
        tracked_foreign_composition_seen_ = false;
        SendTrackingSnapshot(context, tracked_range_, edit_cookie, true);
        SendTrackingDiagnostic(
            tracked_session_,
            tracked_revision_,
            Status::Applied,
            L"tracking_started chars=" + std::to_wstring(tracked_text_.size()) +
                L" inward_gravity=true");
    }

    void ClearTrackedTextState() noexcept {
        try {
            SendTrackingPerformanceSummary(false);
        } catch (...) {
            // Performance diagnostics are best-effort during COM teardown.
        }
        if (tracked_context_ != nullptr && tracked_sink_cookie_ != TF_INVALID_COOKIE) {
            ITfSource* source = nullptr;
            if (SUCCEEDED(tracked_context_->QueryInterface(IID_PPV_ARGS(&source))) &&
                source != nullptr) {
                source->UnadviseSink(tracked_sink_cookie_);
                source->Release();
            }
        }
        tracked_sink_cookie_ = TF_INVALID_COOKIE;
        SafeRelease(tracked_range_);
        SafeRelease(tracked_context_);
        tracked_session_.fill(0);
        tracked_revision_ = 0;
        tracked_text_.clear();
        tracked_started_at_ = 0;
        tracked_range_invalid_ = false;
        tracked_foreign_composition_seen_ = false;
        ResetTrackingPerformanceMetrics();
    }

    void SendTrackedTextChanged() {
        if (!connected_.load()) {
            return;
        }
        Frame event{};
        event.header.magic = caps_writer::tsf::kMagic;
        event.header.version = caps_writer::tsf::kVersion;
        event.header.operation = static_cast<std::uint16_t>(
            Operation::TrackedTextChanged);
        event.header.revision = tracked_revision_;
        event.header.session_id = tracked_session_;
        event.text = tracked_text_;
        event.header.text_bytes = static_cast<std::uint32_t>(
            event.text.size() * sizeof(wchar_t));
        event.header.status = static_cast<std::uint32_t>(Status::Applied);
        {
            std::scoped_lock lock(outgoing_mutex_);
            if (outgoing_.size() >= kMaximumOutgoingFrames) {
                outgoing_.pop_front();
            }
            outgoing_.push_back(event);
        }
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
    }

    static bool HasForeignCompositionIntersectingRange(
        ITfContext* context,
        ITfRange* tracked_range,
        TfEditCookie edit_cookie) {
        if (context == nullptr || tracked_range == nullptr) {
            return false;
        }
        ITfContextComposition* context_composition = nullptr;
        if (FAILED(context->QueryInterface(IID_PPV_ARGS(&context_composition))) ||
            context_composition == nullptr) {
            return false;
        }
        IEnumITfCompositionView* enumeration = nullptr;
        const HRESULT enum_result = context_composition->FindComposition(
            edit_cookie, tracked_range, &enumeration);
        context_composition->Release();
        if (FAILED(enum_result) || enumeration == nullptr) {
            return false;
        }
        bool found_foreign_intersection = false;
        while (true) {
            ITfCompositionView* view = nullptr;
            ULONG fetched = 0;
            const HRESULT next_result = enumeration->Next(1, &view, &fetched);
            if (next_result == S_FALSE || fetched == 0) {
                SafeRelease(view);
                break;
            }
            if (FAILED(next_result) || view == nullptr) {
                SafeRelease(view);
                found_foreign_intersection = true;
                break;
            }

            ITfRange* composition_range = nullptr;
            const HRESULT range_result = view->GetRange(&composition_range);
            CLSID owner{};
            const HRESULT owner_result = view->GetOwnerClsid(&owner);
            view->Release();
            if (FAILED(range_result) || composition_range == nullptr) {
                SafeRelease(composition_range);
                found_foreign_intersection = true;
                break;
            }
            const auto relation = caps_writer::tsf::CompareRangeToTracked(
                composition_range, tracked_range, edit_cookie);
            composition_range->Release();
            if (!caps_writer::tsf::IntersectsTrackedInterior(relation)) {
                continue;
            }
            if (FAILED(owner_result) || !IsEqualCLSID(owner, kTextServiceClsid)) {
                found_foreign_intersection = true;
                break;
            }
        }
        enumeration->Release();
        return found_foreign_intersection;
    }

    void SendTrackingDiagnostic(
        const std::array<std::uint8_t, 16>& session_id,
        std::uint64_t revision,
        Status status,
        const std::wstring& detail) {
        if (!connected_.load()) {
            return;
        }
        Frame event{};
        event.header.magic = caps_writer::tsf::kMagic;
        event.header.version = caps_writer::tsf::kVersion;
        event.header.operation = static_cast<std::uint16_t>(
            Operation::TrackingDiagnostic);
        event.header.revision = revision;
        event.header.session_id = session_id;
        event.text = detail;
        event.header.text_bytes = static_cast<std::uint32_t>(
            event.text.size() * sizeof(wchar_t));
        event.header.status = static_cast<std::uint32_t>(status);
        {
            std::scoped_lock lock(outgoing_mutex_);
            if (outgoing_.size() >= kMaximumOutgoingFrames) {
                outgoing_.pop_front();
            }
            outgoing_.push_back(event);
        }
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
    }

    void RecordTrackingProcessingTime(
        std::chrono::steady_clock::time_point started) noexcept {
        const auto elapsed = std::chrono::duration_cast<std::chrono::microseconds>(
            std::chrono::steady_clock::now() - started);
        const auto microseconds = static_cast<std::uint64_t>(
            std::max<std::int64_t>(0, elapsed.count()));
        ++tracking_text_events_processed_;
        tracking_processing_microseconds_ += microseconds;
        tracking_max_processing_microseconds_ = std::max(
            tracking_max_processing_microseconds_, microseconds);
    }

    void MaybeSendTrackingPerformanceSummary() {
        constexpr std::uint64_t kReportingInterval = 256;
        if (tracking_end_edit_events_ - tracking_last_reported_events_ >=
            kReportingInterval) {
            SendTrackingPerformanceSummary(true);
        }
    }

    void SendTrackingPerformanceSummary(bool periodic) {
        if (tracking_end_edit_events_ == 0 ||
            tracking_end_edit_events_ == tracking_last_reported_events_) {
            return;
        }
        const std::uint64_t average_microseconds =
            tracking_text_events_processed_ == 0
            ? 0
            : tracking_processing_microseconds_ /
                tracking_text_events_processed_;
        SendTrackingDiagnostic(
            tracked_session_,
            tracked_revision_,
            Status::Applied,
            L"tracking_perf phase=" +
                std::wstring(periodic ? L"periodic" : L"final") +
                L" end_edits=" + std::to_wstring(tracking_end_edit_events_) +
                L" non_text_skipped=" +
                std::to_wstring(tracking_non_text_events_skipped_) +
                L" unrelated_text_skipped=" +
                std::to_wstring(tracking_unrelated_text_events_skipped_) +
                L" text_processed=" +
                std::to_wstring(tracking_text_events_processed_) +
                L" snapshots=" +
                std::to_wstring(tracking_snapshots_generated_) +
                L" snapshots_coalesced=" +
                std::to_wstring(tracking_snapshots_coalesced_) +
                L" processing_us_total=" +
                std::to_wstring(tracking_processing_microseconds_) +
                L" processing_us_avg=" +
                std::to_wstring(average_microseconds) +
                L" processing_us_max=" +
                std::to_wstring(tracking_max_processing_microseconds_));
        tracking_last_reported_events_ = tracking_end_edit_events_;
    }

    void ResetTrackingPerformanceMetrics() noexcept {
        tracking_end_edit_events_ = 0;
        tracking_non_text_events_skipped_ = 0;
        tracking_unrelated_text_events_skipped_ = 0;
        tracking_text_events_processed_ = 0;
        tracking_snapshots_generated_ = 0;
        tracking_snapshots_coalesced_ = 0;
        tracking_processing_microseconds_ = 0;
        tracking_max_processing_microseconds_ = 0;
        tracking_last_reported_events_ = 0;
    }

    void SendTrackingSnapshot(
        ITfContext* context,
        ITfRange* range,
        TfEditCookie edit_cookie,
        bool baseline,
        const std::wstring* known_selection = nullptr) {
        if (!connected_.load() || context == nullptr || range == nullptr) {
            return;
        }
        std::wstring read_selection;
        const std::wstring* selection = known_selection;
        std::wstring prefix;
        std::wstring suffix;
        if ((selection == nullptr &&
             FAILED(ReadRangeText(range, edit_cookie, &read_selection))) ||
            FAILED(ReadSurroundingText(
                range,
                edit_cookie,
                kTrackingSnapshotSurroundingCharacters,
                &prefix,
                &suffix))) {
            SendTrackingDiagnostic(
                tracked_session_,
                tracked_revision_,
                Status::EditSessionFailed,
                L"tracking_snapshot read_failed");
            return;
        }
        if (selection == nullptr) {
            selection = &read_selection;
        }
        Frame event{};
        event.header.magic = caps_writer::tsf::kMagic;
        event.header.version = caps_writer::tsf::kVersion;
        event.header.operation = static_cast<std::uint16_t>(
            Operation::TrackingSnapshot);
        event.header.revision = tracked_revision_;
        event.header.session_id = tracked_session_;
        event.text = caps_writer::tsf::EncodeContextSnapshot(
            prefix,
            *selection,
            suffix,
            static_cast<unsigned long>(TF_AE_END));
        event.header.text_bytes = static_cast<std::uint32_t>(
            event.text.size() * sizeof(wchar_t));
        event.header.status = baseline
            ? 0U
            : caps_writer::tsf::kCurrentTrackingSnapshotStatus;
        {
            std::scoped_lock lock(outgoing_mutex_);
            const bool coalesced = caps_writer::tsf::EnqueueTrackingSnapshot(
                outgoing_, std::move(event), kMaximumOutgoingFrames);
            if (!baseline) {
                ++tracking_snapshots_generated_;
                if (coalesced) {
                    ++tracking_snapshots_coalesced_;
                }
            }
        }
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
    }

    bool ShouldDisconnectPipe() const noexcept {
        return !IsForegroundProcess() && !composition_active_.load();
    }

    bool ReadExactWithWake(
        HANDLE pipe,
        HANDLE read_event,
        void* target,
        DWORD byte_count) {
        auto* cursor = static_cast<std::uint8_t*>(target);
        DWORD total = 0;
        while (total < byte_count) {
            ResetEvent(read_event);
            OVERLAPPED overlapped{};
            overlapped.hEvent = read_event;
            DWORD read = 0;
            if (ReadFile(
                    pipe,
                    cursor + total,
                    byte_count - total,
                    &read,
                    &overlapped)) {
                if (read == 0) {
                    return false;
                }
                total += read;
                continue;
            }
            if (GetLastError() != ERROR_IO_PENDING) {
                return false;
            }

            HANDLE waits[] = {pipe_wake_event_, read_event};
            while (true) {
                const DWORD wait_result = WaitForMultipleObjects(
                    static_cast<DWORD>(std::size(waits)), waits, FALSE, INFINITE);
                if (wait_result == WAIT_OBJECT_0) {
                    if (stop_pipe_.load()) {
                        CancelIoEx(pipe, &overlapped);
                        WaitForSingleObject(read_event, INFINITE);
                        GetOverlappedResult(pipe, &overlapped, &read, FALSE);
                        return false;
                    }
                    if (!FlushOutgoing(pipe)) {
                        CancelIoEx(pipe, &overlapped);
                        WaitForSingleObject(read_event, INFINITE);
                        GetOverlappedResult(pipe, &overlapped, &read, FALSE);
                        return false;
                    }
                    if (restart_pipe_.exchange(false) || ShouldDisconnectPipe()) {
                        CancelIoEx(pipe, &overlapped);
                        WaitForSingleObject(read_event, INFINITE);
                        GetOverlappedResult(pipe, &overlapped, &read, FALSE);
                        return false;
                    }
                    continue;
                }
                if (wait_result != WAIT_OBJECT_0 + 1 ||
                    !GetOverlappedResult(pipe, &overlapped, &read, FALSE) ||
                    read == 0) {
                    return false;
                }
                total += read;
                break;
            }
        }
        return true;
    }

    void PipeLoop() {
        DWORD retry_delay_ms = kDisconnectedRetryInitialMs;
        while (!stop_pipe_.load()) {
            if (!IsForegroundProcess()) {
                WaitForPipeWake(kBackgroundRecoveryPollMs);
                continue;
            }
            HANDLE connected_pipe = CreateFileW(
                caps_writer::tsf::kPipeName,
                GENERIC_READ | GENERIC_WRITE,
                0,
                nullptr,
                OPEN_EXISTING,
                FILE_FLAG_OVERLAPPED |
                    SECURITY_SQOS_PRESENT |
                    SECURITY_IDENTIFICATION,
                nullptr);
            if (connected_pipe == INVALID_HANDLE_VALUE) {
                WaitForPipeWake(retry_delay_ms);
                retry_delay_ms = std::min(
                    retry_delay_ms * 2, kDisconnectedRetryMaximumMs);
                continue;
            }
            retry_delay_ms = kDisconnectedRetryInitialMs;
            connected_.store(true);
            HANDLE read_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
            if (read_event == nullptr || !SendHello(connected_pipe)) {
                connected_.store(false);
                if (read_event != nullptr) {
                    CloseHandle(read_event);
                }
                CloseHandle(connected_pipe);
                WaitForPipeWake(retry_delay_ms);
                continue;
            }
            auto& diagnostics = caps_writer::diagnostics::NativeDiagnosticSink();
            const std::string connected_event_id = diagnostics.Log(
                caps_writer::diagnostics::Level::Trace,
                "capswriter.tsf.pipe",
                "tsf.pipe.connected",
                "Native TIP connected to the core TSF pipe");
            SendNativeDiagnostic(
                connected_pipe,
                caps_writer::diagnostics::Level::Trace,
                diagnostics.run_id(),
                connected_event_id,
                "tsf.pipe.connected",
                "Native TIP connected to the core TSF pipe");
            while (!stop_pipe_.load()) {
                if (!FlushOutgoing(connected_pipe)) {
                    break;
                }
                if (restart_pipe_.exchange(false) || ShouldDisconnectPipe()) {
                    break;
                }
                auto frame = std::make_unique<Frame>();
                if (!ReadExactWithWake(
                        connected_pipe,
                        read_event,
                        &frame->header,
                        sizeof(FrameHeader))) {
                    break;
                }
                if (frame->header.magic != caps_writer::tsf::kMagic ||
                    frame->header.version != caps_writer::tsf::kVersion ||
                    frame->header.text_bytes > caps_writer::tsf::kMaxTextBytes ||
                    (frame->header.text_bytes % sizeof(wchar_t)) != 0) {
                    break;
                }
                if (frame->header.text_bytes > 0) {
                    frame->text.resize(frame->header.text_bytes / sizeof(wchar_t));
                    if (!ReadExactWithWake(
                        connected_pipe,
                        read_event,
                        frame->text.data(),
                        frame->header.text_bytes)) {
                        break;
                    }
                }
                Frame* posted = frame.release();
                if (!PostMessageW(dispatch_window_, kPipeFrameMessage, 0, reinterpret_cast<LPARAM>(posted))) {
                    delete posted;
                    break;
                }
            }
            connected_.store(false);
            CancelIoEx(connected_pipe, nullptr);
            CloseHandle(read_event);
            CloseHandle(connected_pipe);
            ClearOutgoing();
            WaitForPipeWake(retry_delay_ms);
        }
        connected_.store(false);
        ClearOutgoing();
    }

    void PipeThreadMain() noexcept {
        auto& diagnostics = caps_writer::diagnostics::NativeDiagnosticSink();
        try {
            PipeLoop();
            if (!stop_pipe_.load()) {
                diagnostics.Log(
                    caps_writer::diagnostics::Level::Critical,
                    "capswriter.tsf.pipe",
                    "tsf.pipe_thread.unexpected_return",
                    "TIP pipe thread returned while the service was still active");
            }
        } catch (const std::bad_alloc& exception) {
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.pipe",
                "tsf.pipe_thread.failed",
                "TIP pipe thread ran out of memory",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "std::bad_alloc", exception.what(), E_OUTOFMEMORY));
        } catch (const std::system_error& exception) {
            const HRESULT result =
                caps_writer::diagnostics::ThreadCreationFailureHresult(exception);
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.pipe",
                "tsf.pipe_thread.failed",
                "TIP pipe thread failed in an operating-system operation",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "std::system_error", exception.what(), result,
                    static_cast<DWORD>(exception.code().value()),
                    "pipe_thread_system_error"));
        } catch (const std::exception& exception) {
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.pipe",
                "tsf.pipe_thread.failed",
                "TIP pipe thread failed",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "std::exception", exception.what(), E_FAIL));
        } catch (...) {
            diagnostics.LogException(
                caps_writer::diagnostics::Level::Critical,
                "capswriter.tsf.pipe",
                "tsf.pipe_thread.failed",
                "TIP pipe thread failed with an unknown exception",
                caps_writer::diagnostics::MakeExceptionInfo(
                    "<unknown>", "<no message>", E_FAIL));
        }
        connected_.store(false);
        ClearOutgoing();
    }

    static bool SendHello(HANDLE pipe) {
        FrameHeader hello{};
        hello.magic = caps_writer::tsf::kMagic;
        hello.version = caps_writer::tsf::kVersion;
        hello.operation = static_cast<std::uint16_t>(Operation::Hello);
        hello.status = GetCurrentProcessId();
        return WriteExact(pipe, &hello, sizeof(hello));
    }

    static void SendNativeDiagnostic(
        HANDLE pipe,
        caps_writer::diagnostics::Level level,
        std::string_view run_id,
        std::string_view event_id,
        std::string_view event,
        std::string_view message) noexcept {
        try {
            const std::string json =
                caps_writer::diagnostics::SerializeNativeDiagnosticPayload(
                    level, run_id, event_id, event, message);
            Frame frame{};
            frame.header.magic = caps_writer::tsf::kMagic;
            frame.header.version = caps_writer::tsf::kVersion;
            frame.header.operation = static_cast<std::uint16_t>(
                Operation::NativeDiagnostic);
            frame.header.status = static_cast<std::uint32_t>(Status::Applied);
            frame.text.assign(json.begin(), json.end());
            frame.header.text_bytes = static_cast<std::uint32_t>(
                frame.text.size() * sizeof(wchar_t));
            if (!WriteExact(pipe, &frame.header, sizeof(frame.header))) {
                return;
            }
            if (frame.header.text_bytes > 0) {
                WriteExact(pipe, frame.text.data(), frame.header.text_bytes);
            }
        } catch (...) {
            // Local JSONL/text remains canonical; IPC diagnostics are best effort.
        }
    }

    void SendAck(
        const Frame& request,
        Status status,
        const std::wstring& response_text = {}) {
        if (!connected_.load()) {
            return;
        }
        Frame response{};
        response.header = request.header;
        response.header.operation = static_cast<std::uint16_t>(
            request.header.operation | static_cast<std::uint16_t>(Operation::AckFlag));
        response.text = response_text;
        response.header.text_bytes = static_cast<std::uint32_t>(
            response.text.size() * sizeof(wchar_t));
        response.header.status = static_cast<std::uint32_t>(status);
        {
            std::scoped_lock lock(outgoing_mutex_);
            if (outgoing_.size() >= kMaximumOutgoingFrames) {
                outgoing_.pop_front();
            }
            outgoing_.push_back(response);
        }
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
    }

    void SendCompositionTerminated(
        const std::array<std::uint8_t, 16>& session_id,
        std::uint64_t revision,
        Status rollback_status) {
        if (!connected_.load()) {
            return;
        }
        Frame event{};
        event.header.magic = caps_writer::tsf::kMagic;
        event.header.version = caps_writer::tsf::kVersion;
        event.header.operation = static_cast<std::uint16_t>(
            Operation::CompositionTerminated);
        event.header.revision = revision;
        event.header.session_id = session_id;
        event.header.status = static_cast<std::uint32_t>(rollback_status);
        {
            std::scoped_lock lock(outgoing_mutex_);
            if (outgoing_.size() >= kMaximumOutgoingFrames) {
                outgoing_.pop_front();
            }
            outgoing_.push_back(event);
        }
        if (pipe_wake_event_ != nullptr) {
            SetEvent(pipe_wake_event_);
        }
    }

    bool FlushOutgoing(HANDLE pipe) {
        while (!stop_pipe_.load()) {
            Frame response{};
            {
                std::scoped_lock lock(outgoing_mutex_);
                if (outgoing_.empty()) {
                    return true;
                }
                response = outgoing_.front();
                outgoing_.pop_front();
            }
            if (!WriteExact(pipe, &response.header, sizeof(response.header))) {
                return false;
            }
            if (!response.text.empty() &&
                !WriteExact(
                    pipe,
                    response.text.data(),
                    static_cast<DWORD>(response.header.text_bytes))) {
                return false;
            }
        }
        return false;
    }

    void ClearOutgoing() noexcept {
        std::scoped_lock lock(outgoing_mutex_);
        outgoing_.clear();
    }

    void WaitForPipeWake(DWORD timeout_ms) const noexcept {
        if (pipe_wake_event_ != nullptr && !stop_pipe_.load()) {
            WaitForSingleObject(pipe_wake_event_, timeout_ms);
        }
    }

    std::atomic<ULONG> ref_count_{1};
    inline static std::mutex foreground_hooks_mutex_;
    inline static std::unordered_map<HWINEVENTHOOK, TextService*> foreground_hooks_;
    ITfThreadMgr* thread_manager_ = nullptr;
    TfClientId client_id_ = TF_CLIENTID_NULL;
    ITfCategoryMgr* category_manager_ = nullptr;
    std::array<TfGuidAtom, 2> display_attribute_atoms_{
        TF_INVALID_GUIDATOM,
        TF_INVALID_GUIDATOM,
    };
    DWORD activation_thread_id_ = 0;
    HWND dispatch_window_ = nullptr;
    std::thread pipe_thread_;
    std::atomic<bool> stop_pipe_{false};
    std::atomic<bool> connected_{false};
    std::atomic<bool> restart_pipe_{false};
    HANDLE pipe_wake_event_ = nullptr;
    HWINEVENTHOOK foreground_hook_ = nullptr;
    std::mutex outgoing_mutex_;
    std::deque<Frame> outgoing_;

    ITfContext* context_ = nullptr;
    ITfComposition* composition_ = nullptr;
    std::atomic<bool> composition_active_{false};
    bool ending_composition_ = false;
    std::array<std::uint8_t, 16> active_session_{};
    std::uint64_t last_revision_ = 0;
    caps_writer::tsf::EditSessionQueue edit_queue_;
    caps_writer::tsf::EditSessionWatchdogState edit_watchdog_;
    std::optional<Frame> outstanding_frame_;
    ITfContext* outstanding_context_ = nullptr;
    ITfContext* quarantined_context_ = nullptr;
    bool edit_session_quarantined_ = false;
    bool saw_background_since_timeout_ = false;
    ULONGLONG quarantine_retry_after_ = 0;
    std::wstring original_selection_text_;
    TF_SELECTIONSTYLE original_selection_style_{};
    ITfContext* tracked_context_ = nullptr;
    ITfRange* tracked_range_ = nullptr;
    DWORD tracked_sink_cookie_ = TF_INVALID_COOKIE;
    std::array<std::uint8_t, 16> tracked_session_{};
    std::uint64_t tracked_revision_ = 0;
    std::wstring tracked_text_;
    ULONGLONG tracked_started_at_ = 0;
    bool tracked_range_invalid_ = false;
    bool tracked_foreign_composition_seen_ = false;
    std::uint64_t tracking_end_edit_events_ = 0;
    std::uint64_t tracking_non_text_events_skipped_ = 0;
    std::uint64_t tracking_unrelated_text_events_skipped_ = 0;
    std::uint64_t tracking_text_events_processed_ = 0;
    std::uint64_t tracking_snapshots_generated_ = 0;
    std::uint64_t tracking_snapshots_coalesced_ = 0;
    std::uint64_t tracking_processing_microseconds_ = 0;
    std::uint64_t tracking_max_processing_microseconds_ = 0;
    std::uint64_t tracking_last_reported_events_ = 0;

};

EditSession::EditSession(
    TextService* service,
    ITfContext* context,
    Frame frame,
    std::uint64_t request_id) noexcept
    : service_(service),
      context_(context),
      frame_(std::move(frame)),
      request_id_(request_id) {
    service_->AddRef();
    context_->AddRef();
}

EditSession::~EditSession() {
    context_->Release();
    service_->Release();
}

STDMETHODIMP EditSession::QueryInterface(REFIID iid, void** object) {
    if (object == nullptr) {
        return E_INVALIDARG;
    }
    *object = nullptr;
    if (iid != IID_IUnknown && iid != IID_ITfEditSession) {
        return E_NOINTERFACE;
    }
    *object = static_cast<ITfEditSession*>(this);
    AddRef();
    return S_OK;
}

STDMETHODIMP_(ULONG) EditSession::AddRef() { return ++ref_count_; }

STDMETHODIMP_(ULONG) EditSession::Release() {
    const ULONG remaining = --ref_count_;
    if (remaining == 0) {
        delete this;
    }
    return remaining;
}

STDMETHODIMP EditSession::DoEditSession(TfEditCookie edit_cookie) {
    const HRESULT result = service_->ApplyEditIfCurrent(
        context_, frame_, edit_cookie, request_id_);
    service_->CompleteEditSession(request_id_);
    return result;
}

class ClassFactory final : public IClassFactory {
public:
    ClassFactory() noexcept { ++g_object_count; }

    STDMETHODIMP QueryInterface(REFIID iid, void** object) override {
        if (object == nullptr) {
            return E_INVALIDARG;
        }
        *object = nullptr;
        if (iid != IID_IUnknown && iid != IID_IClassFactory) {
            return E_NOINTERFACE;
        }
        *object = static_cast<IClassFactory*>(this);
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++ref_count_; }
    STDMETHODIMP_(ULONG) Release() override {
        const ULONG remaining = --ref_count_;
        if (remaining == 0) {
            delete this;
        }
        return remaining;
    }
    STDMETHODIMP CreateInstance(IUnknown* outer, REFIID iid, void** object) override {
        if (outer != nullptr) {
            return CLASS_E_NOAGGREGATION;
        }
        auto* service = new (std::nothrow) TextService();
        if (service == nullptr) {
            return E_OUTOFMEMORY;
        }
        const HRESULT result = service->QueryInterface(iid, object);
        service->Release();
        return result;
    }
    STDMETHODIMP LockServer(BOOL lock) override {
        if (lock) {
            ++g_lock_count;
        } else {
            --g_lock_count;
        }
        return S_OK;
    }

private:
    ~ClassFactory() { --g_object_count; }
    std::atomic<ULONG> ref_count_{1};
};

HRESULT SetComRegistration(bool install) {
    wchar_t clsid_text[64]{};
    if (StringFromGUID2(kTextServiceClsid, clsid_text, ARRAYSIZE(clsid_text)) == 0) {
        return E_FAIL;
    }
    const std::wstring key_path =
        std::wstring(L"Software\\Classes\\CLSID\\") + clsid_text;
    if (!install) {
        const LSTATUS status = RegDeleteTreeW(HKEY_CURRENT_USER, key_path.c_str());
        return status == ERROR_SUCCESS || status == ERROR_FILE_NOT_FOUND
            ? S_OK
            : HRESULT_FROM_WIN32(status);
    }

    wchar_t module_path[MAX_PATH]{};
    const DWORD length = GetModuleFileNameW(g_instance, module_path, ARRAYSIZE(module_path));
    if (length == 0 || length == ARRAYSIZE(module_path)) {
        return HRESULT_FROM_WIN32(GetLastError());
    }
    HKEY key = nullptr;
    LSTATUS status = RegCreateKeyExW(
        HKEY_CURRENT_USER,
        (key_path + L"\\InprocServer32").c_str(),
        0,
        nullptr,
        0,
        KEY_SET_VALUE,
        nullptr,
        &key,
        nullptr);
    if (status != ERROR_SUCCESS) {
        return HRESULT_FROM_WIN32(status);
    }
    status = RegSetValueExW(
        key,
        nullptr,
        0,
        REG_SZ,
        reinterpret_cast<const BYTE*>(module_path),
        static_cast<DWORD>((length + 1) * sizeof(wchar_t)));
    if (status == ERROR_SUCCESS) {
        constexpr wchar_t threading_model[] = L"Apartment";
        status = RegSetValueExW(
            key,
            L"ThreadingModel",
            0,
            REG_SZ,
            reinterpret_cast<const BYTE*>(threading_model),
            sizeof(threading_model));
    }
    RegCloseKey(key);
    return status == ERROR_SUCCESS ? S_OK : HRESULT_FROM_WIN32(status);
}

HRESULT SetTsfRegistration(bool install) {
    ITfInputProcessorProfiles* profiles = nullptr;
    HRESULT result = CoCreateInstance(
        CLSID_TF_InputProcessorProfiles,
        nullptr,
        CLSCTX_INPROC_SERVER,
        IID_PPV_ARGS(&profiles));
    if (FAILED(result)) {
        return result;
    }
    constexpr LANGID language = MAKELANGID(LANG_CHINESE, SUBLANG_CHINESE_SIMPLIFIED);
    if (install) {
        result = profiles->Register(kTextServiceClsid);
        if (SUCCEEDED(result)) {
            result = profiles->AddLanguageProfile(
                kTextServiceClsid,
                language,
                kLanguageProfileGuid,
                kProfileDescription,
                static_cast<ULONG>(std::size(kProfileDescription) - 1),
                nullptr,
                0,
                0);
        }
        if (SUCCEEDED(result)) {
            result = profiles->EnableLanguageProfile(
                kTextServiceClsid, language, kLanguageProfileGuid, TRUE);
        }
        profiles->Release();
        if (FAILED(result)) {
            return result;
        }
    } else {
        // TSF cleanup APIs commonly return E_FAIL when registration is already
        // absent or only partially present. Unregistration must remain
        // repeatable, so attempt every cleanup operation and treat missing
        // state as success. The COM class removal remains the authoritative
        // activation barrier.
        profiles->EnableLanguageProfile(
            kTextServiceClsid, language, kLanguageProfileGuid, FALSE);
        profiles->RemoveLanguageProfile(
            kTextServiceClsid, language, kLanguageProfileGuid);
        profiles->Unregister(kTextServiceClsid);
        profiles->Release();
    }

    ITfCategoryMgr* category_manager = nullptr;
    result = CoCreateInstance(
        CLSID_TF_CategoryMgr,
        nullptr,
        CLSCTX_INPROC_SERVER,
        IID_PPV_ARGS(&category_manager));
    if (FAILED(result)) {
        return result;
    }
    if (install) {
        result = category_manager->RegisterCategory(
            kTextServiceClsid, GUID_TFCAT_TIP_SPEECH, kTextServiceClsid);
        if (SUCCEEDED(result)) {
            result = category_manager->RegisterCategory(
                kTextServiceClsid,
                GUID_TFCAT_DISPLAYATTRIBUTEPROVIDER,
                kTextServiceClsid);
        }
        if (FAILED(result)) {
            category_manager->UnregisterCategory(
                kTextServiceClsid, GUID_TFCAT_TIP_SPEECH, kTextServiceClsid);
        }
    } else {
        category_manager->UnregisterCategory(
            kTextServiceClsid,
            GUID_TFCAT_DISPLAYATTRIBUTEPROVIDER,
            kTextServiceClsid);
        category_manager->UnregisterCategory(
            kTextServiceClsid, GUID_TFCAT_TIP_SPEECH, kTextServiceClsid);
        result = S_OK;
    }
    category_manager->Release();
    return result;
}

}  // namespace

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, void*) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_instance = instance;
        DisableThreadLibraryCalls(instance);
    }
    return TRUE;
}

STDAPI DllCanUnloadNow() {
    const bool unloadable =
        g_object_count.load() == 0 && g_lock_count.load() == 0;
    if (unloadable) {
        // DllCanUnloadNow is invoked outside loader lock and is the last safe
        // opportunity to close the lazy session. DllMain remains side-effect free.
        caps_writer::diagnostics::NativeDiagnosticSink().Close();
    }
    return unloadable ? S_OK : S_FALSE;
}

STDAPI DllGetClassObject(
    REFCLSID clsid,
    REFIID iid,
    void** object) {
    if (clsid != kTextServiceClsid) {
        return CLASS_E_CLASSNOTAVAILABLE;
    }
    auto* factory = new (std::nothrow) ClassFactory();
    if (factory == nullptr) {
        return E_OUTOFMEMORY;
    }
    const HRESULT result = factory->QueryInterface(iid, object);
    factory->Release();
    return result;
}

STDAPI DllRegisterServer() {
    const HRESULT init_result = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    const bool uninitialize = SUCCEEDED(init_result);
    HRESULT result = SetComRegistration(true);
    if (SUCCEEDED(result)) {
        result = SetTsfRegistration(true);
    }
    if (FAILED(result)) {
        SetTsfRegistration(false);
        SetComRegistration(false);
    }
    if (uninitialize) {
        CoUninitialize();
    }
    return result;
}

STDAPI DllUnregisterServer() {
    const HRESULT init_result = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    const bool uninitialize = SUCCEEDED(init_result);
    const HRESULT tsf_result = SetTsfRegistration(false);
    const HRESULT com_result = SetComRegistration(false);
    if (uninitialize) {
        CoUninitialize();
    }
    return FAILED(tsf_result) ? tsf_result : com_result;
}
