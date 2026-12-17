import asyncio
import contextlib
import hashlib
import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from src.infra import state_db
from src.transcribe.events import RecordingMode
from src.personalization import reflection
from src.personalization.reflection import (
    ReflectionSettings,
    _build_reflection_messages,
    parse_reflection_response,
)
from src.personalization.store import (
    CorrectionEvent,
    create_learned_rule,
    delete_learned_rule,
    lease_due_corrections,
    record_correction,
)
from src.polish.providers.base import PolishCompletionResult


@pytest.fixture(autouse=True)
def isolate_state_database(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(state_db, "database_path", lambda: tmp_path / "state.db")
    monkeypatch.setattr(reflection, "_default_service", reflection.ReflectionService())


def test_reflection_service_owns_worker_wakeup_and_queue(monkeypatch):
    running = reflection.ReflectionService()
    stopped = reflection.ReflectionService()
    monkeypatch.setattr(
        reflection, "get_reflection_settings", lambda: ReflectionSettings(enabled=True)
    )
    monkeypatch.setattr(
        reflection, "lease_due_corrections", lambda **kwargs: [_event()]
    )

    async def exercise():
        started = asyncio.Event()

        async def process(events, settings):
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(running, "process_batch", process)
        worker = asyncio.create_task(running.run())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert running.request_manual() == {"accepted": True, "queued": True}
            assert stopped.request_manual() == {
                "accepted": False,
                "reason": "worker_unavailable",
            }
            assert running.snapshot()["phase"] == "processing"
            assert stopped.snapshot()["phase"] == "starting"
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        assert running.request_manual()["reason"] == "worker_unavailable"

    asyncio.run(exercise())


def _event() -> CorrectionEvent:
    return CorrectionEvent(
        id=1,
        session_id="session-1",
        asr_text="Type Skript",
        committed_text="Type Skript",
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
                    "classification": "rule",
                    "rule": {
                        "preferred_value": "TypeScript",
                        "avoid_values": ["Type Skript"],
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


def test_rule_response_rejects_category_field():
    event = _event()
    payload = json.loads(_response(event.id, event.event_revision))
    payload["results"][0]["rule"]["kind"] = "spelling"
    with pytest.raises(ValueError, match="must not contain kind"):
        parse_reflection_response(json.dumps(payload), [event])


def test_parse_reflection_response_accepts_multiple_preferences_for_one_event():
    event = _event()
    payload = json.loads(_response(event.id, event.event_revision))
    second = json.loads(json.dumps(payload["results"][0]))
    second["rule"]["preferred_value"] = "TS"
    second["rule"]["avoid_values"] = ["T S"]
    payload["results"].append(second)

    outcomes = parse_reflection_response(json.dumps(payload), [event])

    assert [
        outcome.proposal.preferred_value for outcome in outcomes if outcome.proposal
    ] == [
        "TypeScript",
        "TS",
    ]


def test_parse_reflection_response_rejects_mixed_results_for_one_event():
    event = _event()
    payload = json.loads(_response(event.id, event.event_revision))
    payload["results"].append(
        {
            "event_id": event.id,
            "event_revision": event.event_revision,
            "classification": "discard",
            "rule": None,
        }
    )

    with pytest.raises(ValueError, match="conflicting or duplicate"):
        parse_reflection_response(json.dumps(payload), [event])


def test_parse_reflection_response_accepts_complete_singleton_object():
    event = _event()
    singleton = json.loads(_response(event.id, event.event_revision))["results"][0]

    outcomes = parse_reflection_response(json.dumps(singleton), [event])

    assert len(outcomes) == 1
    assert outcomes[0].event_id == event.id
    assert outcomes[0].event_revision == event.event_revision
    assert outcomes[0].classification == "rule"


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
        polish_history_context=("更早的上屏", "最近的上屏"),
    )

    messages = _build_reflection_messages([event], 1000)
    payload = json.loads(messages[1]["content"])

    assert payload[0]["asr_text"] == "Type Strip"
    assert payload[0]["polish_textbox_context"] == "已有段落<|caret|>"
    assert payload[0]["polish_history_context"] == ["更早的上屏", "最近的上屏"]
    assert payload[0]["committed_text"] == "Type Skript"
    assert payload[0]["corrected_text"] == "TypeScript"
    prompt = messages[0]["content"]
    assert "`committed_text` 与 `corrected_text`（核心证据）" in prompt
    assert "严禁**从中单独提取规则" in prompt
    assert "content_revision" in prompt
    assert "单纯的标点变化" in prompt
    assert '"classification": "rule|content_revision|discard|ambiguous"' in prompt
    assert '"rule": null' in prompt
    assert "输出 `kind`、`confidence`" in prompt


def test_reflection_retry_includes_safe_previous_failure():
    event = replace(
        _event(),
        attempt_count=1,
        last_error="ValueError: reflection response must contain a results array",
    )

    messages = _build_reflection_messages([event], 1000)
    payload = json.loads(messages[1]["content"])

    assert payload[0]["previous_failure"] == (
        "ValueError: reflection response must contain a results array"
    )
    assert "仅用于帮助你修正本次响应格式" in messages[0]["content"]


def test_reflection_request_rejects_multiple_correction_events():
    events = [_event(), replace(_event(), id=2, session_id="session-2")]

    with pytest.raises(ValueError, match="exactly one correction event"):
        _build_reflection_messages(events, 1000)


def test_reflection_reasoning_settings_support_both_litellm_forms() -> None:
    assert reflection._reflection_reasoning_settings({"reasoning_effort": "HIGH"}) == (
        "high",
        None,
        None,
    )
    assert reflection._reflection_reasoning_settings(
        {"thinking": {"type": "enabled"}}
    ) == (None, {"type": "enabled"}, None)
    assert reflection._reflection_reasoning_settings(
        {"reasoning_effort": "high", "thinking": {"type": "enabled"}}
    ) == (None, None, "reasoning_effort_and_thinking_are_mutually_exclusive")
    assert reflection._reflection_reasoning_settings(
        {"reasoning_effort": "extreme"}
    ) == (None, None, "invalid_reasoning_effort")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("你好，世界", "你好。世界"),
        ("你好世界", "你好 世界"),
        ("hello world", "helloworld"),
        ("你好世界", "你好\t世界"),
        ("你好世界", "你好\r\n世界"),
        ("你好，世界", "你好\n\t世界。"),
    ],
)
def test_reflection_response_discards_punctuation_only_edit(before, after):
    event = replace(_event(), committed_text=before, corrected_text=after)
    payload = json.loads(_response(event.id, event.event_revision))

    outcomes = parse_reflection_response(json.dumps(payload), [event])

    assert outcomes[0].classification == "discard"
    assert outcomes[0].proposal is None


@pytest.mark.parametrize(
    ("committed_text", "corrected_text", "expected"),
    [
        (
            "在本轮任务当中，涉及到数学关系的表示应当自觉使用 LaTeX 分隔符。",
            "在本轮任务当中，涉及到数学关系的表示应当自觉使用 LaTeX",
            True,
        ),
        ("Type Skript", "TypeScript", False),
        ("完整文本", "完整文本", False),
        ("完整文本", "", True),
    ],
)
def test_tip_prefix_truncation_detection(
    committed_text: str, corrected_text: str, expected: bool
) -> None:
    event = replace(
        _event(),
        committed_text=committed_text,
        corrected_text=corrected_text,
    )

    assert reflection._is_tip_prefix_truncation(event) is expected


def test_process_batch_discards_tip_prefix_truncation_without_provider(monkeypatch):
    committed_text = "在本轮任务当中，涉及到数学关系的表示应当自觉使用 LaTeX 分隔符。"
    corrected_text = "在本轮任务当中，涉及到数学关系的表示应当自觉使用 LaTeX"
    record_correction(
        session_id="session-tip-prefix-truncation",
        asr_text=committed_text,
        committed_text=committed_text,
        corrected_text=corrected_text,
        observed_at=1,
    )
    events = lease_due_corrections(now=2, settle_seconds=0)

    def fail_if_provider_is_prepared():
        pytest.fail("TIP prefix truncation must be discarded before provider setup")

    monkeypatch.setattr(
        reflection,
        "_prepare_background_context",
        fail_if_provider_is_prepared,
    )

    asyncio.run(reflection._default_service.process_batch(events, ReflectionSettings()))

    with state_db.connection() as database:
        correction = database.execute(
            "SELECT event_revision, processed_revision, attempt_count, last_error "
            "FROM correction_events"
        ).fetchone()
        preference_count = database.execute(
            "SELECT COUNT(*) AS count FROM learned_rules"
        ).fetchone()["count"]
        run = database.execute(
            "SELECT provider, model, event_count, outcome FROM reflection_runs"
        ).fetchone()
    assert tuple(correction) == (1, 1, 0, None)
    assert preference_count == 0
    assert tuple(run) == (
        "local",
        "tip-prefix-truncation-filter",
        1,
        "success",
    )


def test_process_batch_sends_only_non_truncated_events_to_provider(monkeypatch):
    truncated = replace(
        _event(),
        id=1,
        session_id="session-truncated",
        committed_text="应当自觉使用 LaTeX 分隔符。",
        corrected_text="应当自觉使用 LaTeX",
    )
    regular = replace(
        _event(),
        id=2,
        session_id="session-regular",
    )
    requested_event_ids: list[int] = []
    applied_event_ids: list[list[int]] = []

    class FakeProvider:
        async def complete(self, request):
            payload = json.loads(request.messages[1]["content"])
            requested_event_ids.append(payload[0]["event_id"])
            return PolishCompletionResult(
                _response(payload[0]["event_id"], payload[0]["event_revision"]),
                200,
            )

    async def fake_get_provider(config):
        return FakeProvider()

    def fake_apply(events, outcomes):
        applied_event_ids.append([event.id for event in events])
        return len(outcomes), 0, len(outcomes)

    context = SimpleNamespace(
        provider_name="openai",
        api_key="test-key",
        base_url="https://example.test",
        model="openai/test-model",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(reflection, "apply_reflection_outcomes", fake_apply)
    monkeypatch.setattr(reflection, "record_reflection_run", lambda **_kwargs: None)

    asyncio.run(
        reflection._default_service.process_batch(
            [truncated, regular], ReflectionSettings()
        )
    )

    assert applied_event_ids == [[truncated.id], [regular.id]]
    assert requested_event_ids == [regular.id]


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


def test_status_due_count_respects_configured_settle_delay(monkeypatch):
    monkeypatch.setattr(
        reflection,
        "get_reflection_settings",
        lambda: ReflectionSettings(enabled=True, settle_seconds=30),
    )
    assert record_correction(
        session_id="session-still-settling",
        asr_text="Type Skript",
        committed_text="Type Skript",
        corrected_text="TypeScript",
        observed_at=time.time(),
    )

    snapshot = reflection.get_reflection_status_snapshot()

    storage = cast(dict[str, object], snapshot["storage"])
    counts = cast(dict[str, int], storage["corrections"])
    assert counts["pending"] == 1
    assert counts["due"] == 0


def test_reflection_max_concurrency_defaults_to_eight_and_is_capped(monkeypatch):
    monkeypatch.setattr(
        "src.polish.llm_polish._cfg",
        lambda: {
            "personalization": {
                "enabled": True,
                "reflection": {"max_concurrency": 99},
            }
        },
    )

    settings = reflection.get_reflection_settings()

    assert settings.max_concurrency == 8
    assert reflection.get_reflection_status_snapshot()["max_concurrency"] == 8


def test_reflection_timeout_defaults_to_600_and_is_independent(monkeypatch):
    monkeypatch.setattr(
        "src.polish.llm_polish._cfg",
        lambda: {
            "timeout": 90,
            "personalization": {
                "enabled": True,
                "reflection": {},
            },
        },
    )

    settings = reflection.get_reflection_settings()

    assert settings.timeout_seconds == 600.0
    assert settings.lease_seconds == 900.0
    assert settings.lease_seconds > settings.timeout_seconds
    assert reflection.get_reflection_status_snapshot()["timeout_seconds"] == 600.0


def test_manual_reflection_wakes_worker_and_bypasses_settle_delay(
    channels, monkeypatch
):
    lease_options: list[tuple[float, int, bool]] = []
    assert channels.dictation.claim(RecordingMode.POLISH)
    monkeypatch.setattr(
        reflection,
        "get_reflection_settings",
        lambda: ReflectionSettings(enabled=True, poll_seconds=60),
    )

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
    assert lease_options == [(30.0, 8, False), (0.0, 8, True)]


def test_process_batch_persists_valid_provider_response(channels, monkeypatch, caplog):
    assert channels.dictation.claim(RecordingMode.POLISH)
    record_correction(
        session_id="session-1",
        asr_text="Type Skript",
        committed_text="Type Skript",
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

    provider_configs = []

    async def fake_get_provider(config):
        provider_configs.append(config)
        return FakeProvider()

    context = SimpleNamespace(
        provider_name="openai_compatible",
        api_key="test-key",
        base_url="https://example.test",
        model="openai/mimo-v2.5-pro",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)

    with caplog.at_level(logging.INFO):
        asyncio.run(
            reflection._default_service.process_batch(
                events,
                ReflectionSettings(
                    settle_seconds=0,
                    retry_base_seconds=1,
                    response_format_enabled=True,
                    thinking={"type": "enabled"},
                ),
            )
        )

    with state_db.connection() as database:
        correction = database.execute(
            "SELECT event_revision, processed_revision FROM correction_events"
        ).fetchone()
        preference = database.execute(
            "SELECT preferred_value, status FROM learned_rules"
        ).fetchone()
        run = database.execute("SELECT outcome FROM reflection_runs").fetchone()
    assert tuple(correction) == (1, 1)
    assert tuple(preference) == ("TypeScript", "active")
    assert run["outcome"] == "success"
    assert len(requests) == 1
    assert requests[0].stream is True
    assert requests[0].response_format == {"type": "json_object"}
    assert requests[0].temperature == ReflectionSettings().temperature
    assert requests[0].max_output_tokens is None
    assert requests[0].thinking == {"type": "enabled"}
    assert provider_configs[0].timeout_s == 600.0
    learned = next(
        record
        for record in caplog.records
        if getattr(record, "diagnostic_event", None)
        == "personalization.reflection.rule_learned"
    )
    assert learned.levelno == logging.INFO
    assert learned.getMessage() == "个性化反思学习到新规则：TypeScript"
    assert learned.diagnostic_fields == {
        "correction_event_id": events[0].id,
        "preferred_value": "TypeScript",
        "avoid_value_count": 1,
        "keyword_count": 0,
    }


def test_suppressed_proposal_is_not_logged_as_learned(monkeypatch, caplog):
    rule_id = create_learned_rule(
        preferred_value="TypeScript",
        avoid_values=("Type Skript",),
        keywords=(),
        status="active",
    )
    assert delete_learned_rule(rule_id)
    assert record_correction(
        session_id="session-suppressed",
        asr_text="Type Skript",
        committed_text="Type Skript",
        corrected_text="TypeScript",
        observed_at=1,
    )
    event = lease_due_corrections(now=2, settle_seconds=0)[0]

    class FakeProvider:
        async def complete(self, _request):
            return PolishCompletionResult(
                _response(event.id, event.event_revision), 200
            )

    async def fake_get_provider(_config):
        return FakeProvider()

    context = SimpleNamespace(
        provider_name="openai",
        api_key="test-key",
        base_url="https://example.test",
        model="openai/test-model",
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)

    with caplog.at_level(logging.INFO):
        asyncio.run(
            reflection._default_service.process_batch([event], ReflectionSettings())
        )

    with state_db.connection() as database:
        correction = database.execute(
            "SELECT processed_revision FROM correction_events WHERE id = ?", (event.id,)
        ).fetchone()
        preference_count = database.execute(
            "SELECT COUNT(*) FROM learned_rules"
        ).fetchone()[0]
    assert correction["processed_revision"] == event.event_revision
    assert preference_count == 0
    assert not any(
        getattr(record, "diagnostic_event", None)
        == "personalization.reflection.rule_learned"
        for record in caplog.records
    )


def test_process_batch_runs_eight_single_event_requests_concurrently(monkeypatch):
    events = [
        replace(_event(), id=index, session_id=f"session-{index}")
        for index in range(1, 9)
    ]
    requests = []
    provider_factory_calls = 0
    active_requests = 0
    max_active_requests = 0
    all_started = asyncio.Event()
    release_requests = asyncio.Event()

    class FakeProvider:
        async def complete(self, request):
            nonlocal active_requests, max_active_requests
            requests.append(request)
            active_requests += 1
            max_active_requests = max(max_active_requests, active_requests)
            if active_requests == 8:
                all_started.set()
            try:
                await release_requests.wait()
                payload = json.loads(request.messages[1]["content"])
                event = payload[0]
                return PolishCompletionResult(
                    json.dumps(
                        {
                            "event_id": event["event_id"],
                            "event_revision": event["event_revision"],
                            "classification": "discard",
                            "rule": None,
                        }
                    ),
                    200,
                )
            finally:
                active_requests -= 1

    async def fake_get_provider(config):
        nonlocal provider_factory_calls
        provider_factory_calls += 1
        return FakeProvider()

    context = SimpleNamespace(
        provider_name="openai_compatible",
        api_key="test-key",
        base_url="https://example.test",
        model="openai/test-model",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(
        reflection, "apply_reflection_outcomes", lambda *_args: (1, 0, 0)
    )
    monkeypatch.setattr(reflection, "record_reflection_run", lambda **_kwargs: None)

    async def exercise() -> None:
        batch = asyncio.create_task(
            reflection._default_service.process_batch(events, ReflectionSettings())
        )
        await asyncio.wait_for(all_started.wait(), timeout=1)
        release_requests.set()
        await batch

    asyncio.run(exercise())

    assert provider_factory_calls == 1
    assert len(requests) == 8
    assert max_active_requests == 8
    assert all(
        len(json.loads(request.messages[1]["content"])) == 1 for request in requests
    )


def test_process_batch_rejects_more_than_eight_events():
    events = [
        replace(_event(), id=index, session_id=f"session-{index}")
        for index in range(1, 10)
    ]

    with pytest.raises(ValueError, match="exceeds max_concurrency"):
        asyncio.run(
            reflection._default_service.process_batch(events, ReflectionSettings())
        )


def test_cancelling_concurrent_batch_releases_every_event(monkeypatch):
    events = [
        replace(_event(), id=index, session_id=f"session-{index}")
        for index in range(1, 9)
    ]
    started_count = 0
    all_started = asyncio.Event()
    released_event_ids: set[int] = set()

    class BlockingProvider:
        async def complete(self, request):
            nonlocal started_count
            started_count += 1
            if started_count == 8:
                all_started.set()
            await asyncio.Future()

    async def fake_get_provider(config):
        return BlockingProvider()

    def fake_release(leased_events):
        released_event_ids.update(event.id for event in leased_events)

    context = SimpleNamespace(
        provider_name="openai_compatible",
        api_key="test-key",
        base_url="https://example.test",
        model="openai/test-model",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(reflection, "release_correction_leases", fake_release)

    async def exercise() -> None:
        batch = asyncio.create_task(
            reflection._default_service.process_batch(events, ReflectionSettings())
        )
        await asyncio.wait_for(all_started.wait(), timeout=1)
        batch.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await batch

    asyncio.run(exercise())

    assert released_event_ids == {event.id for event in events}


@pytest.mark.parametrize(
    ("model", "expected_extra_body"),
    [
        ("openai/test-model", None),
        ("openai/qwen3.6-flash", {"enable_thinking": True}),
        ("openai/qwen3.8-flash", {"enable_thinking": True}),
        ("openai/future-flash", {"enable_thinking": True}),
    ],
)
def test_process_batch_builds_reflection_request_by_model(
    monkeypatch, model, expected_extra_body
):
    record_correction(
        session_id="session-1",
        asr_text="Type Skript",
        committed_text="Type Skript",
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
        model=model,
        timeout_s=5.0,
        provider_options={
            "reuse_client": True,
            "model_profiles": (
                {
                    model: {
                        "reflection": {
                            "thinking": None,
                            "extra_body": expected_extra_body,
                        }
                    }
                }
                if expected_extra_body is not None
                else {}
            ),
        },
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)

    asyncio.run(
        reflection._default_service.process_batch(
            events,
            ReflectionSettings(
                settle_seconds=0,
                retry_base_seconds=1,
                thinking={"type": "enabled"},
            ),
        )
    )

    assert len(requests) == 1
    assert requests[0].response_format is None
    assert requests[0].extra_body == expected_extra_body
    assert requests[0].thinking == (
        {"type": "enabled"} if expected_extra_body is None else None
    )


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
        model="openai/test-model",
        timeout_s=5.0,
        provider_options={"reuse_client": True},
    )
    monkeypatch.setattr(reflection, "_prepare_background_context", lambda: context)
    monkeypatch.setattr(reflection, "get_polish_provider", fake_get_provider)

    with caplog.at_level(logging.WARNING):
        asyncio.run(
            reflection._default_service.process_batch(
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
        "model": "openai/test-model",
        "event_count": 1,
        "error_type": "JSONDecodeError",
        "error_detail": "Expecting value at line 1 column 1",
        "response_status_code": 200,
        "response_chars": 8,
        "response_hash": hashlib.sha256(b"not json").hexdigest()[:16],
        "termination_reason": "provider_done",
    }
    assert "not json" not in caplog.text


def test_request_cancellation_does_not_stop_worker(monkeypatch):
    event = _event()
    monkeypatch.setattr(
        reflection,
        "get_reflection_settings",
        lambda: ReflectionSettings(enabled=True, poll_seconds=60),
    )
    monkeypatch.setattr(reflection, "lease_due_corrections", lambda **_kwargs: [event])

    async def cancelled_batch(events, settings):
        raise asyncio.CancelledError

    monkeypatch.setattr(reflection._default_service, "process_batch", cancelled_batch)

    async def exercise() -> bool:
        worker = asyncio.create_task(reflection.run_reflection_worker())
        await asyncio.sleep(0.05)
        still_running = not worker.done()
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        return still_running

    assert asyncio.run(exercise()) is True
