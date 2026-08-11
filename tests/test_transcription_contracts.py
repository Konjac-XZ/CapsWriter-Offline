from __future__ import annotations

from types import MappingProxyType

import pytest

from src.provider.domain import InputMode, ModelRef, ResolvedModel
from src.transcribe.backend_profiles import get_backend_profile
from src.transcribe.contracts import (
    BackendTarget,
    ExecutionPlan,
    HotwordHint,
    RecognitionContext,
    RecognitionOptions,
    RouteDeterminism,
    TextContextItem,
    TextContextKind,
)


def _resolved_model() -> ResolvedModel:
    return ResolvedModel(
        ref=ModelRef("test", "model"),
        provider_name="Test",
        adapter_type="test",
        model_name="Test model",
        upstream_model="test-model",
        input_mode=InputMode.FILE_UPLOAD,
        input_modes=frozenset({InputMode.FILE_UPLOAD}),
        incremental_output=False,
        settings=MappingProxyType({"model": "test-model"}),
    )


def test_recognition_context_normalizes_immutable_values():
    context = RecognitionContext(
        background="  coding meeting  ",
        text_items=(
            TextContextItem(TextContextKind.FOREGROUND_TEXT, "  current buffer  "),
        ),
        hotwords=(HotwordHint("  CapsWriter  "),),
        language_hints=("ZH-CN", " en ", "zh-cn", ""),
        captured_at=123.0,
    )

    assert context.background == "coding meeting"
    assert context.text_items[0].text == "current buffer"
    assert context.hotwords[0].text == "CapsWriter"
    assert context.language_hints == ("zh-cn", "en")
    assert context.captured_at == 123.0


def test_execution_plan_requires_a_backend_target():
    with pytest.raises(ValueError, match="at least one"):
        ExecutionPlan(
            adapter_type="openrouter",
            endpoint="audio/transcriptions",
            targets=(),
            determinism=RouteDeterminism.UNPINNED,
        )


def test_unknown_backend_profile_fails_closed():
    target = BackendTarget(
        gateway="openrouter",
        endpoint="audio/transcriptions",
        provider_slug="future-provider",
        profile_id="future-provider-unknown",
    )
    profile = get_backend_profile(target.profile_id)
    context = RecognitionContext(
        background="topic",
        hotwords=(HotwordHint("CapsWriter"),),
    )

    projection = profile.project(
        target,
        _resolved_model(),
        context,
        RecognitionOptions(),
    )

    assert isinstance(projection.payload, MappingProxyType)
    assert projection.payload == {}
    assert projection.report.unsupported == ("background", "hotwords")
    assert projection.report.target_slug == "future-provider"
