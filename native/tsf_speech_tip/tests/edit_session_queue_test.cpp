#include <array>
#include <cstdint>
#include <stdexcept>
#include <string_view>
#include <utility>

#include "edit_session_queue.h"
#include "edit_session_policy.h"
#include "edit_session_watchdog.h"
#include "pipe_recovery_state.h"

using caps_writer::tsf::EditSessionQueue;
using caps_writer::tsf::EditSessionWatchdogState;
using caps_writer::tsf::Frame;
using caps_writer::tsf::Operation;

namespace {

void Check(bool condition, std::string_view message) {
    if (!condition) {
        throw std::runtime_error(message.data());
    }
}

Frame MakeFrame(
    Operation operation,
    const std::array<std::uint8_t, 16>& session,
    std::uint64_t revision) {
    Frame frame{};
    frame.header.magic = caps_writer::tsf::kMagic;
    frame.header.version = caps_writer::tsf::kVersion;
    frame.header.operation = static_cast<std::uint16_t>(operation);
    frame.header.session_id = session;
    frame.header.revision = revision;
    return frame;
}

void TestAllowsOnlyOneOutstandingEdit() {
    constexpr std::array<std::uint8_t, 16> session{1};
    EditSessionQueue queue;
    queue.Push(MakeFrame(Operation::Begin, session, 1));
    queue.Push(MakeFrame(Operation::Revise, session, 2));

    auto begin = queue.StartNext();
    Check(begin.has_value(), "BEGIN should start");
    Check(
        begin->header.operation == static_cast<std::uint16_t>(Operation::Begin),
        "BEGIN must be first");
    Check(queue.outstanding(), "queue must report an outstanding edit");
    Check(!queue.StartNext().has_value(), "a second edit must not start");

    queue.Complete();
    auto revision = queue.StartNext();
    Check(revision.has_value(), "revision should start after completion");
    Check(revision->header.revision == 2, "revision order changed");
}

void TestCoalescesOnlyConsecutiveSameSessionRevisions() {
    constexpr std::array<std::uint8_t, 16> first_session{1};
    constexpr std::array<std::uint8_t, 16> second_session{2};
    EditSessionQueue queue;

    queue.Push(MakeFrame(Operation::Begin, first_session, 1));
    auto begin = queue.StartNext();
    Check(begin.has_value(), "BEGIN should start");

    queue.Push(MakeFrame(Operation::Revise, first_session, 2));
    auto superseded = queue.Push(MakeFrame(Operation::Revise, first_session, 3));
    Check(superseded.has_value(), "older pending revision should be superseded");
    Check(superseded->header.revision == 2, "wrong revision was superseded");
    Check(queue.pending_size() == 1, "same-session revisions were not coalesced");

    Check(
        !queue.Push(MakeFrame(Operation::Revise, second_session, 4)).has_value(),
        "different-session revision must not be coalesced");
    Check(queue.pending_size() == 2, "different-session revision was lost");

    auto stale = queue.Push(MakeFrame(Operation::Revise, second_session, 3));
    Check(stale.has_value(), "out-of-order revision should be rejected");
    Check(stale->header.revision == 3, "newer pending revision was replaced by stale data");
    Check(queue.pending_size() == 2, "stale revision changed queue size");
}

void TestCommitIsAFenceForPendingRevision() {
    constexpr std::array<std::uint8_t, 16> session{1};
    EditSessionQueue queue;
    queue.Push(MakeFrame(Operation::Begin, session, 1));
    auto begin = queue.StartNext();
    Check(begin.has_value(), "BEGIN should start");

    queue.Push(MakeFrame(Operation::Revise, session, 2));
    auto superseded = queue.Push(MakeFrame(Operation::Revise, session, 3));
    Check(superseded.has_value(), "pending revision should coalesce");
    queue.Push(MakeFrame(Operation::Commit, session, 4));
    queue.Push(MakeFrame(Operation::Revise, session, 5));

    queue.Complete();
    auto latest_before_commit = queue.StartNext();
    Check(latest_before_commit.has_value(), "pre-commit revision is missing");
    Check(latest_before_commit->header.revision == 3, "commit crossed latest revision");

    queue.Complete();
    auto commit = queue.StartNext();
    Check(commit.has_value(), "commit is missing");
    Check(
        commit->header.operation == static_cast<std::uint16_t>(Operation::Commit),
        "commit did not follow its target revision");

    queue.Complete();
    auto after_commit = queue.StartNext();
    Check(after_commit.has_value(), "post-commit frame is missing");
    Check(after_commit->header.revision == 5, "revision crossed commit boundary");
}

void TestCancelAndBeginRemainOrderingBoundaries() {
    constexpr std::array<std::uint8_t, 16> session{1};
    constexpr std::array<std::uint8_t, 16> next_session{2};
    EditSessionQueue queue;
    queue.Push(MakeFrame(Operation::Revise, session, 2));
    queue.Push(MakeFrame(Operation::Cancel, session, 3));
    queue.Push(MakeFrame(Operation::Begin, next_session, 1));
    queue.Push(MakeFrame(Operation::Revise, next_session, 2));

    const std::array<Operation, 4> expected{
        Operation::Revise,
        Operation::Cancel,
        Operation::Begin,
        Operation::Revise,
    };
    for (const Operation operation : expected) {
        auto frame = queue.StartNext();
        Check(frame.has_value(), "control-boundary frame is missing");
        Check(
            frame->header.operation == static_cast<std::uint16_t>(operation),
            "control operation ordering changed");
        queue.Complete();
    }
}

void TestTrackingRebaseRemainsAControlBoundary() {
    constexpr std::array<std::uint8_t, 16> session{1};
    EditSessionQueue queue;
    queue.Push(MakeFrame(Operation::TrackingRebase, session, 8));
    queue.Push(MakeFrame(Operation::TrackingRebase, session, 9));

    auto first = queue.StartNext();
    Check(first.has_value(), "first tracking rebase should start");
    Check(first->header.revision == 8, "tracking rebase order changed");
    queue.Complete();
    auto second = queue.StartNext();
    Check(second.has_value(), "second tracking rebase was coalesced");
    Check(second->header.revision == 9, "wrong tracking rebase followed");
}

void TestWatchdogMakesLateCallbacksStale() {
    EditSessionWatchdogState watchdog;
    const std::uint64_t first = watchdog.Begin();
    Check(watchdog.IsCurrent(first), "new edit request should be current");

    const auto expired = watchdog.Expire();
    Check(expired.has_value() && *expired == first, "wrong edit request expired");
    Check(!watchdog.IsCurrent(first), "expired edit request remained current");
    Check(!watchdog.Complete(first), "late callback completed a recovered request");

    const std::uint64_t second = watchdog.Begin();
    Check(second != first, "recovery reused an edit request generation");
    Check(!watchdog.Complete(first), "late callback completed the next generation");
    Check(watchdog.Complete(second), "current edit callback did not complete");
}

void TestAbandonDrainsPendingFrames() {
    constexpr std::array<std::uint8_t, 16> session{1};
    EditSessionQueue queue;
    queue.Push(MakeFrame(Operation::Begin, session, 1));
    queue.Push(MakeFrame(Operation::Cancel, session, 2));
    Check(queue.StartNext().has_value(), "BEGIN should become outstanding");

    auto abandoned = queue.AbandonAndDrain();
    Check(!queue.outstanding(), "abandoned edit remained outstanding");
    Check(abandoned.size() == 1, "pending recovery boundary was not drained");
    Check(
        abandoned.front().header.operation ==
            static_cast<std::uint16_t>(Operation::Cancel),
        "wrong pending frame was drained");
}

void TestCancellationEndsOnlyAfterTextAndSelectionRestore() {
    using caps_writer::tsf::CanEndCancellation;

    Check(CanEndCancellation(S_OK, S_OK),
          "successful restoration should permit EndComposition");
    Check(!CanEndCancellation(E_FAIL, S_OK),
          "text restoration failure must preserve the composition");
    Check(!CanEndCancellation(S_OK, E_FAIL),
          "selection restoration failure must preserve the composition");
    Check(!CanEndCancellation(E_FAIL, E_FAIL),
          "failed restoration must never cross the cancellation boundary");
}

void TestReconnectRecoveryPrecedesNewWorkWithoutAbandoningOutstandingEdit() {
    constexpr std::array<std::uint8_t, 16> old_session{1};
    constexpr std::array<std::uint8_t, 16> new_session{2};
    EditSessionQueue queue;
    queue.Push(MakeFrame(Operation::Begin, old_session, 1));
    Check(queue.StartNext().has_value(), "old BEGIN must become outstanding");
    queue.Push(MakeFrame(Operation::Commit, old_session, 2));
    queue.DiscardPending();
    Check(queue.outstanding(), "disconnect must preserve outstanding ownership");
    Check(queue.pending_size() == 0, "old pipe work must be discarded");
    queue.Push(MakeFrame(Operation::Begin, new_session, 1));
    Check(!queue.StartNext().has_value(), "reconnect must wait for late old BEGIN");
    queue.Complete();
    queue.PushRecovery(MakeFrame(Operation::Cancel, old_session, 2));
    auto recovery = queue.StartNext();
    Check(recovery.has_value() && recovery->header.session_id == old_session,
          "recovery must cancel the old composition before new BEGIN");
    queue.Complete();
    auto next = queue.StartNext();
    Check(next.has_value() && next->header.session_id == new_session,
          "new work must resume after recovery");
}

void TestRecoveryRetriesActualCompositionWithoutBusyLoop() {
    using caps_writer::tsf::PipeRecoveryAction;
    caps_writer::tsf::PipeRecoveryState recovery;
    recovery.Request();
    Check(recovery.Poll(100, true, false, 1000) == PipeRecoveryAction::Wait,
          "a late outstanding BEGIN must finish before recovery decides it is empty");
    Check(recovery.Poll(101, false, true, 1000) == PipeRecoveryAction::Cancel,
          "late BEGIN composition must be cancelled");
    // Ordinary cancellation failure leaves the composition present.
    Check(recovery.Poll(102, false, true, 1000) == PipeRecoveryAction::Wait,
          "failed cancellation must not spin the edit queue");
    Check(recovery.Poll(1100, false, true, 1000) == PipeRecoveryAction::Wait,
          "new writes must remain blocked during cooldown");
    Check(recovery.Poll(1101, false, true, 1000) == PipeRecoveryAction::Cancel,
          "ordinary failure must retry the real composition after cooldown");
    Check(recovery.Poll(1102, false, false, 1000) == PipeRecoveryAction::Ready,
          "successful restoration must immediately release new work");
    Check(!recovery.pending(), "recovery responsibility must end after restoration");
}

}  // namespace

int main() {
    TestAllowsOnlyOneOutstandingEdit();
    TestCoalescesOnlyConsecutiveSameSessionRevisions();
    TestCommitIsAFenceForPendingRevision();
    TestCancelAndBeginRemainOrderingBoundaries();
    TestTrackingRebaseRemainsAControlBoundary();
    TestWatchdogMakesLateCallbacksStale();
    TestAbandonDrainsPendingFrames();
    TestCancellationEndsOnlyAfterTextAndSelectionRestore();
    TestReconnectRecoveryPrecedesNewWorkWithoutAbandoningOutstandingEdit();
    TestRecoveryRetriesActualCompositionWithoutBusyLoop();
    return 0;
}
