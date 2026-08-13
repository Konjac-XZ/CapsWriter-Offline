from src.audio.send_audio import _format_realtime_failure


def test_realtime_failure_log_includes_transport_diagnostics() -> None:
    message = _format_realtime_failure(
        502,
        {
            "error": ("OpenAIRealtimeProtocolError: 上游渠道暂时不可用，请稍后再试"),
            "reconnect_attempted": True,
            "audio_bytes_sent": 124_800,
            "event_types": [
                "session.created",
                "error",
                "session.created",
                "error",
            ],
        },
    )

    assert "status=502" in message
    assert "上游渠道暂时不可用，请稍后再试" in message
    assert "reconnect_attempted=True" in message
    assert "audio_bytes_sent=124800" in message
    assert "events=['session.created', 'error', 'session.created', 'error']" in message


def test_realtime_failure_log_handles_missing_metadata() -> None:
    assert _format_realtime_failure(204, None) == (
        "实时转写返回为空，回退到录完上传。"
        " status=204 error=None reconnect_attempted=False"
        " audio_bytes_sent=0 events=None"
    )
