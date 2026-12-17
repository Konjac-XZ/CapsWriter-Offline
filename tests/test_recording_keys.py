"""Pure key decisions cover the native worker and fallback Python hook."""

import pytest

from src.keyboard.interaction import EscapeAction, RecordingAction, ShortcutInteraction
from src.transcribe.events import RecordingMode


@pytest.mark.parametrize("capturing", [False, True])
@pytest.mark.parametrize("mode", list(RecordingMode))
def test_native_toggle_and_fallback_key_down_choose_the_same_action(capturing, mode):
    keys = ShortcutInteraction()
    expected = RecordingAction.FINISH if capturing else RecordingAction.START
    assert keys.toggle(capturing=capturing) is expected
    assert keys.record(mode, "down", capturing=capturing) is expected
    assert keys.record(mode, "down", capturing=not capturing) is RecordingAction.IGNORE
    assert keys.record(mode, "up", capturing=not capturing) is RecordingAction.IGNORE
    assert keys.record(mode, "down", capturing=not capturing) is keys.toggle(
        capturing=not capturing
    )


def test_abandon_keeps_all_held_keys_latched_until_their_own_key_up():
    keys = ShortcutInteraction()
    assert keys.toggle_context("down")
    assert not keys.toggle_context("down")
    assert keys.escape("down", busy=False) is EscapeAction.PASS
    assert keys.escape("up", busy=False) is EscapeAction.PASS
    assert (
        keys.record(RecordingMode.POLISH, "down", capturing=False)
        is RecordingAction.START
    )
    assert (
        keys.record(RecordingMode.TRANSLATE, "down", capturing=True)
        is RecordingAction.FINISH
    )
    assert keys.escape("down", busy=True) is EscapeAction.CANCEL
    assert keys.escape("down", busy=False) is EscapeAction.SUPPRESS
    for mode in RecordingMode:
        assert keys.record(mode, "down", capturing=False) is RecordingAction.IGNORE
        assert keys.record(mode, "up", capturing=False) is RecordingAction.IGNORE
        assert keys.record(mode, "down", capturing=False) is RecordingAction.START
    assert not keys.toggle_context("down")
    assert not keys.toggle_context("up")
    assert keys.toggle_context("down")
    assert keys.escape("up", busy=False) is EscapeAction.SUPPRESS
    assert keys.escape("down", busy=False) is EscapeAction.PASS


def test_unknown_events_never_latch_or_clear_a_key():
    keys = ShortcutInteraction()
    assert keys.escape("repeat", busy=True) is EscapeAction.PASS
    assert keys.escape("down", busy=True) is EscapeAction.CANCEL
    assert keys.escape("unknown", busy=True) is EscapeAction.PASS
    assert keys.escape("down", busy=True) is EscapeAction.SUPPRESS
    assert (
        keys.record(RecordingMode.TRANSLATE, "unknown", capturing=False)
        is RecordingAction.IGNORE
    )
    assert (
        keys.record(RecordingMode.TRANSLATE, "down", capturing=False)
        is RecordingAction.START
    )
    assert (
        keys.record(RecordingMode.TRANSLATE, "unknown", capturing=True)
        is RecordingAction.IGNORE
    )
    assert (
        keys.record(RecordingMode.TRANSLATE, "down", capturing=True)
        is RecordingAction.IGNORE
    )
    assert not keys.toggle_context("unknown")
