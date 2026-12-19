#include <array>
#include <cstdlib>
#include <deque>
#include <iostream>
#include <utility>

#include "outgoing_frame_queue.h"

namespace {

caps_writer::tsf::Frame MakeSnapshot(
    const std::array<std::uint8_t, 16>& session,
    std::uint64_t revision,
    bool baseline = false) {
    caps_writer::tsf::Frame frame{};
    frame.header.operation = static_cast<std::uint16_t>(
        caps_writer::tsf::Operation::TrackingSnapshot);
    frame.header.session_id = session;
    frame.header.revision = revision;
    frame.header.status = baseline ? 0U : 1U;
    return frame;
}

void Check(bool condition, const char* message) {
    if (!condition) {
        std::cerr << message << '\n';
        std::exit(1);
    }
}

}  // namespace

int main() {
    constexpr std::array<std::uint8_t, 16> first_session{1};
    constexpr std::array<std::uint8_t, 16> second_session{2};
    std::deque<caps_writer::tsf::Frame> queue;

    caps_writer::tsf::EnqueueOutgoing(
        queue, MakeSnapshot(first_session, 1, true), 4);
    caps_writer::tsf::EnqueueOutgoing(
        queue, MakeSnapshot(first_session, 2), 4);
    const bool replaced = caps_writer::tsf::EnqueueOutgoing(
        queue, MakeSnapshot(first_session, 3), 4) == caps_writer::tsf::EnqueueResult::Replaced;
    Check(replaced, "replacement should be reported");
    Check(queue.size() == 2, "current snapshots should be coalesced");
    Check(queue.front().header.status == 0, "baseline snapshot was replaced");
    Check(queue.back().header.revision == 3, "latest snapshot was not retained");

    caps_writer::tsf::EnqueueOutgoing(
        queue, MakeSnapshot(second_session, 1), 4);
    Check(queue.size() == 3, "a different session snapshot was lost");

    caps_writer::tsf::EnqueueOutgoing(
        queue, MakeSnapshot(first_session, 4), 4);
    Check(queue.size() == 3, "replaced snapshot changed queue size");
    Check(queue.back().header.revision == 4, "replacement should remain newest");

    caps_writer::tsf::EnqueueOutgoing(
        queue, MakeSnapshot(second_session, 2, true), 3);
    Check(queue.size() == 3, "bounded queue size was exceeded");
    Check(queue.back().header.revision == 2, "new frame was not queued");
    using namespace caps_writer::tsf;
    Check(queue.front().header.status == 0, "baseline must survive eviction");
    queue.clear();
    Frame ack{};
    ack.header.operation = static_cast<std::uint16_t>(Operation::AckFlag);
    Frame diagnostic{};
    diagnostic.header.operation = static_cast<std::uint16_t>(Operation::TrackingDiagnostic);
    EnqueueOutgoing(queue, ack, 2);
    EnqueueOutgoing(queue, diagnostic, 2);
    EnqueueOutgoing(queue, MakeSnapshot(first_session, 5), 2);
    Check(queue.front().header.operation == ack.header.operation, "ACK was evicted");
    Check(EnqueueOutgoing(queue, diagnostic, 2) == EnqueueResult::Dropped,
          "diagnostic displaced a current snapshot");
    EnqueueOutgoing(queue, ack, 2);
    Check(EnqueueOutgoing(queue, ack, 2) == EnqueueResult::Restart,
          "control overflow must trigger recovery");
    Check(queue.size() == 2, "control overflow grew the queue");
    queue.clear();
    diagnostic.text.assign(kMaxTextBytes / sizeof(wchar_t), L'\\');
    diagnostic.header.text_bytes = kMaxTextBytes;
    Check(FitsWire(diagnostic), "maximum valid text rejected");
    EnqueueOutgoing(queue, diagnostic, 256);
    EnqueueOutgoing(queue, diagnostic, 256);
    EnqueueOutgoing(queue, diagnostic, 256);
    Check(queue.size() == 2, "byte budget exceeded");
    diagnostic.text.push_back(L'x');
    diagnostic.header.text_bytes += sizeof(wchar_t);
    Check(EnqueueOutgoing(queue, diagnostic, 256) == EnqueueResult::Dropped,
          "oversize diagnostic broke the stream");
    Check(EnqueueOutgoing(queue, ack, 256) == EnqueueResult::Added, "ACK blocked by byte budget");
    return 0;
}
