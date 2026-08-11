from types import MappingProxyType

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.provider import provider_settings
from src.transcribe.context_builder import (
    build_recognition_context,
    build_recognition_options,
)
from src.transcribe.contracts import (
    TextContextItem,
    TextContextKind,
    TimestampGranularity,
)


def _resolved(settings: dict) -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("custom", "asr"),
        provider_name="Custom",
        adapter_type="custom",
        model_name="ASR",
        upstream_model="asr-model",
        input_mode=InputMode.FILE_UPLOAD,
        input_modes=frozenset({InputMode.FILE_UPLOAD}),
        incremental_output=False,
        settings=MappingProxyType({"model": "asr-model", **settings}),
    )


def test_builder_keeps_background_hotwords_and_languages_semantically_separate(
    monkeypatch,
):
    monkeypatch.setattr(
        "src.transcribe.context_builder.load_words",
        lambda: ["CapsWriter", "OpenRouter"],
    )
    context = build_recognition_context(
        _resolved({"prompt": "coding meeting", "language_hints": ["ZH", "en"]}),
        foreground_text="current editor text",
        prior_user_transcripts=["earlier dictation"],
        captured_at=123.0,
    )

    assert context.background == "coding meeting"
    assert [hint.text for hint in context.hotwords] == ["CapsWriter", "OpenRouter"]
    assert context.language_hints == ("zh", "en")
    assert [(item.kind, item.text) for item in context.text_items] == [
        (TextContextKind.PRIOR_USER_TRANSCRIPT, "earlier dictation"),
        (TextContextKind.FOREGROUND_TEXT, "current editor text"),
    ]
    assert context.captured_at == 123.0


def test_builder_accepts_comma_separated_language_setting(monkeypatch):
    monkeypatch.setattr("src.transcribe.context_builder.load_words", lambda: [])

    context = build_recognition_context(_resolved({"language": "zh-CN, en"}))

    assert context.language_hints == ("zh-cn", "en")


def test_options_builder_reads_only_canonical_cross_provider_controls():
    options = build_recognition_options(
        _resolved(
            {
                "punctuation": "false",
                "text_normalization": True,
                "timestamps": "word",
                "diarization": "yes",
                "endpointing": {
                    "enabled": True,
                    "silence_ms": "450",
                    "sensitivity": "0.25",
                    "semantic": False,
                },
            }
        )
    )

    assert options.punctuation is False
    assert options.text_normalization is True
    assert options.timestamps is TimestampGranularity.WORD
    assert options.diarization is True
    assert options.endpointing is not None
    assert options.endpointing.silence_ms == 450
    assert options.endpointing.sensitivity == 0.25


def test_builder_preserves_explicit_cross_role_context_order(monkeypatch):
    monkeypatch.setattr("src.transcribe.context_builder.load_words", lambda: [])
    ordered = (
        TextContextItem(TextContextKind.PRIOR_USER_TRANSCRIPT, "older input"),
        TextContextItem(TextContextKind.PRIOR_ASSISTANT_REPLY, "new reply"),
    )

    context = build_recognition_context(_resolved({}), text_items=ordered)

    assert context.text_items == ordered


def test_legacy_prompt_reader_does_not_append_user_lexicon(monkeypatch):
    monkeypatch.setattr(provider_settings, "get_context_prompt", lambda: "meeting")

    assert provider_settings.get_prompt() == "meeting"
