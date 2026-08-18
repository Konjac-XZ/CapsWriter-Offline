import asyncio
import contextlib
import hashlib
import json
import logging
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.infra import state_db
from src.personalization import reflection
from src.personalization.reflection import (
    ReflectionSettings,
    _build_reflection_messages,
    _process_reflection_batch,
    parse_reflection_response,
)
from src.personalization.store import (
    CorrectionEvent,
    lease_due_corrections,
    record_correction,
)
from src.polish.providers.base import PolishCompletionResult


@pytest.fixture(autouse=True)
def isolate_state_database(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")
    monkeypatch.setattr(reflection, "_REFLECTION_WAKE_EVENT", None)
    monkeypatch.setattr(reflection, "_MANUAL_REFLECTION_REQUESTED", False)


def _event() -> CorrectionEvent:
    return CorrectionEvent(
        id=1,
        session_id="session-1",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        event_revision=2,
        processed_revision=0,
        first_observed_at=1,
        last_observed_at=2,
        attempt_count=0,
    )


def _response(event_id: int, revision: int) -> str:
    return json.dumps(
        {
            "results": [
                {
                    "event_id": event_id,
                    "event_revision": revision,
                    "classification": "preference",
                    "preference": {
                        "kind": "spelling",
                        "preferred_value": "TypeScript",
                        "avoid_values": ["Type Script"],
                        "keywords": [],
                    },
                }
            ]
        },
        ensure_ascii=False,
    )


def test_parse_reflection_response_requires_exact_event_coverage():
    event = _event()

    outcomes = parse_reflection_response(
        f"```json\n{_response(event.id, event.event_revision)}\n```",
        [event],
    )

    assert len(outcomes) == 1
    assert outcomes[0].proposal is not None
    assert outcomes[0].proposal.preferred_value == "TypeScript"
    with pytest.raises(ValueError, match="unexpected event"):
        parse_reflection_response(_response(999, event.event_revision), [event])


def test_parse_reflection_response_accepts_complete_singleton_object():
    event = _event()
    singleton = json.loads(_response(event.id, event.event_revision))["results"][0]

    outcomes = parse_reflection_response(json.dumps(singleton), [event])

    assert len(outcomes) == 1
    assert outcomes[0].event_id == event.id
    assert outcomes[0].event_revision == event.event_revision
    assert outcomes[0].classification == "preference"


def test_parse_reflection_response_rejects_incomplete_singleton_object():
    event = _event()

    with pytest.raises(ValueError, match="results array"):
        parse_reflection_response('{"classification":"discard"}', [event])


def test_non_preference_result_must_not_smuggle_preference_payload():
    event = _event()
    payload = json.loads(_response(event.id, event.event_revision))
    payload["results"][0]["classification"] = "discard"

    with pytest.raises(ValueError, match="must use null"):
        parse_reflection_response(json.dumps(payload), [event])


def test_reflection_payload_includes_asr_only_for_source_diagnosis():
    event = replace(
        _event(),
        asr_text="Type Strip",
        polish_textbox_context="已有段落<|caret|>",
    )

    messages = _build_reflection_messages([event], 1000)
    payload = json.loads(messages[1]["content"].split("\n", 1)[1])

    assert payload[0]["asr_text"] == "Type Strip"
    assert payload[0]["polish_textbox_context"] == "已有段落<|caret|>"
    assert payload[0]["committed_text"] == "Type Script"
    assert payload[0]["corrected_text"] == "TypeScript"
    assert "asr_text 仅用于诊断" in messages[0]["content"]
    assert "它本身不是用户偏好证据" in messages[0]["content"]
    assert "不得根据 asr_text 到 committed_text" in messages[0]["content"]
    assert "不得从上下文本身提取偏好" in messages[0]["content"]
    assert "必须返回 content_revision" in messages[0]["content"]
    assert "不要输出confidence" in messages[0]["content"].replace(" ", "")
    assert "单纯的标点变化不应形成学习偏好" in messages[0]["content"]
    assert "casing|punctuation" not in messages[0]["content"]


def test_reflection_retry_includes_safe_previous_failure():
    event = replace(
        _event(),
        attempt_count=1,
        last_error="ValueError: reflection response must contain a results array",
    )

    messages = _build_reflection_messages([event], 1000)
    payload = json.loads(messages[1]["content"].split("\n", 1)[1])

    assert payload[0]["previous_failure"] == (
        "ValueError: reflection response must contain a results array"
    )
    assert "只能用于修正本次输出格式" in messages[0]["content"]


def test_reflection_request_rejects_multiple_correction_events():
    events = [_event(), replace(_event(), id=2, session_id="session-2")]

    with pytest.raises(ValueError, match="exactly one correction event"):
        _build_reflection_messages(events, 1000)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("mimo-v2.5", {"thinking": {"type": "enabled"}}),
        ("Mimo-V2.5-Pro", {"thinking": {"type": "enabled"}}),
        ("xiaomi/Mimo-V2.5", {"thinking": {"type": "enabled"}}),
        ("mimo-v2.6", None),
        ("not-mimo-v2.5", None),
    ],
)
def test_reflection_enables_thinking_only_for_supported_mimo_models(
    model: str, expected: dict[str, object] | None
) -> None:
    assert reflection._reflection_request_extra_body(model) == expected


def test_reflection_response_discards_punctuation_preference():
    event = _event()
    payload = json.loads(_response(event.id, event.event_revision))
    payload["results"][0]["preference"]["kind"] = "punctuation"

    outcomes = parse_reflection_response(json.dumps(payload), [event])

    assert outcomes[0].classification == "discard"
    assert outcomes[0].proposal is None


def test_reflection_response_format_defaults_off_and_reads_config(monkeypatch):
    monkeypatch.setattr(
        "src.polish.llm_polish._cfg",
        lambda: {"personalization": {"enabled": True, "reflection": {}}},
    )
    assert reflection.get_reflection_settings().response_format_enabled is False

    monkeypatch.setattr(
        "src.polish.llm_polish._cfg",
        lambda: {
            "personalization": {
                "enabled": True,
                "reflection": {"response_format_enabled": True},
            }
        },
    )
    assert reflection.get_reflection_settings().response_format_enabled is True


def test_reflection_settle_seconds_defaults_to_30(monkeypatch):
    monkeypatch.setattr(
        "src.polish.llm_polish._cfg",
        lambda: {"personalization": {"enabled": True, "reflection": {}}},
    )

    assert reflection.get_reflection_settings().settle_seconds == 30.0


def test_manual_reflection_wakes_worker_and_bypasses_settle_delay(monkeypatch):
    lease_options: list[tuple[float, int, bool]] = []
    monkeypatch.setattr(
        reflection,
        "get_reflection_settings",
        lambda: ReflectionSettings(enabled=True, poll_seconds=60),
    )
    monkeypatch.setattr(reflection, "_is_foreground_idle", lambda: True)

    def fake_lease_due_corrections(**kwargs):
        lease_options.append(
            (
                kwargs["settle_seconds"],
                kwargs["batch_size"],
                kwargs["ignore_retry_delay"],
            )
        )
        return []

    monkeypatch.setattr(reflection, "lease_due_corrections", fake_lease_due_corrections)

    async def exercise() -> dict[str, object]:
        worker = asyncio.create_task(reflection.run_reflection_worker())
        while len(lease_options) < 1:
            await asyncio.sleep(0)
        result = reflection.request_manual_reflection()
        while len(lease_options) < 2:
            await asyncio.sleep(0)
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        return result

    assert asyncio.run(exercise()) == {"accepted": True, "queued": False}
    assert lease_options == [(30.0, 1, False), (0.0, 1, True)]


def test_process_batch_persists_valid_provider_response(monkeypatch):
    record_correction(
        session_id="session-1",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=1,
    )
    events = lease_due_corrections(now=2, settle_seconds=0)

    requests = []

    class FakeProvider:
        async def complete(self, request):
            requests.append(request)
            return PolishCompletionResult(
                _response(events[0].id, events[0].event_revision),
                200,
            )

    async def fake_get_provider(config):
        return FakeProvider()

    context = SimpleNamespace(
        provider_name="openai_compatible",
        api_key="test-key",
        base_url="https://example.test",
        model="Mimo-V2.5-Pro",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)

    asyncio.run(
        _process_reflection_batch(
            events,
            ReflectionSettings(
                settle_seconds=0,
                retry_base_seconds=1,
                response_format_enabled=True,
            ),
        )
    )

    with state_db.connection() as database:
        correction = database.execute(
            "SELECT event_revision, processed_revision FROM correction_events"
        ).fetchone()
        preference = database.execute(
            "SELECT preferred_value, status FROM learned_preferences"
        ).fetchone()
        run = database.execute("SELECT outcome FROM reflection_runs").fetchone()
    assert tuple(correction) == (1, 1)
    assert tuple(preference) == ("TypeScript", "active")
    assert run["outcome"] == "success"
    assert len(requests) == 1
    assert requests[0].stream is True
    assert requests[0].response_format == {"type": "json_object"}
    assert requests[0].temperature == ReflectionSettings().temperature
    assert requests[0].extra_body == {"thinking": {"type": "enabled"}}


def test_process_batch_omits_response_format_when_disabled(monkeypatch):
    record_correction(
        session_id="session-1",
        asr_text="Type Script",
        committed_text="Type Script",
        corrected_text="TypeScript",
        observed_at=1,
    )
    events = lease_due_corrections(now=2, settle_seconds=0)
    requests = []

    class FakeProvider:
        async def complete(self, request):
            requests.append(request)
            return PolishCompletionResult(
                _response(events[0].id, events[0].event_revision),
                200,
            )

    async def fake_get_provider(config):
        return FakeProvider()

    context = SimpleNamespace(
        provider_name="openai_compatible",
        api_key="test-key",
        base_url="https://example.test",
        model="test-model",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)

    asyncio.run(
        _process_reflection_batch(
            events,
            ReflectionSettings(settle_seconds=0, retry_base_seconds=1),
        )
    )

    assert len(requests) == 1
    assert requests[0].response_format is None
    assert requests[0].extra_body is None


def test_process_batch_keeps_invalid_response_retryable(monkeypatch, caplog):
    record_correction(
        session_id="session-1",
        asr_text="原文",
        committed_text="原文",
        corrected_text="修改",
        observed_at=1,
    )
    events = lease_due_corrections(now=2, settle_seconds=0)

    class FakeProvider:
        async def complete(self, request):
            return PolishCompletionResult("not json", 200)

    async def fake_get_provider(config):
        return FakeProvider()

    context = SimpleNamespace(
        provider_name="openai_compatible",
        api_key="test-key",
        base_url="https://example.test",
        model="test-model",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            _process_reflection_batch(
                events,
                ReflectionSettings(
                    settle_seconds=0,
                    retry_base_seconds=1,
                    retry_max_seconds=10,
                ),
            )
        )

    with state_db.connection() as database:
        correction = database.execute(
            "SELECT processed_revision, attempt_count, next_attempt_at, lease_until "
            "FROM correction_events"
        ).fetchone()
        run = database.execute(
            "SELECT outcome, error_type FROM reflection_runs"
        ).fetchone()
    assert correction["processed_revision"] == 0
    assert correction["attempt_count"] == 1
    assert correction["next_attempt_at"] > 0
    assert correction["lease_until"] == 0
    assert tuple(run) == ("failure", "JSONDecodeError")
    failure = next(
        record
        for record in caplog.records
        if getattr(record, "diagnostic_event", None)
        == "personalization.reflection.failed"
    )
    assert failure.getMessage() == "个性化反思处理失败"
    assert failure.diagnostic_fields == {
        "provider": "openai_compatible",
        "model": "test-model",
        "event_count": 1,
        "error_type": "JSONDecodeError",
        "error_detail": "Expecting value at line 1 column 1",
        "response_status_code": 200,
        "response_chars": 8,
        "response_hash": hashlib.sha256(b"not json").hexdigest()[:16],
        "termination_reason": "provider_done",
    }
    assert "not json" not in caplog.text


def test_foreground_cancellation_of_request_does_not_stop_worker(monkeypatch):
    event = _event()
    monkeypatch.setattr(
        reflection,
        "get_reflection_settings",
        lambda: ReflectionSettings(enabled=True, poll_seconds=60),
    )
    monkeypatch.setattr(reflection, "_is_foreground_idle", lambda: True)
    monkeypatch.setattr(reflection, "lease_due_corrections", lambda **_kwargs: [event])

    async def cancelled_batch(events, settings):
        raise asyncio.CancelledError

    monkeypatch.setattr(reflection, "_process_reflection_batch", cancelled_batch)

    async def exercise() -> bool:
        worker = asyncio.create_task(reflection.run_reflection_worker())
        await asyncio.sleep(0.05)
        still_running = not worker.done()
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        return still_running

    assert asyncio.run(exercise()) is True
