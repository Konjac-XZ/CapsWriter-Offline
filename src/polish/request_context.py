from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from src.polish import config_cache, foreground
from src.polish.active_textbox_state import (
    ActiveTextBoxState,
    get_active_textbox_state,
)
from src.polish.context_rules import _should_strip_trailing_sentence_punctuation
from src.polish.history import (
    asr_context_policy,
    get_asr_finalized_history,
    get_finalized_history,
)
from src.polish.markdown_context import MarkdownContext, analyze_markdown_context
from src.polish.providers import provider_name_from_model
from src.polish.session_constraint import read_session_constraint
from src.polish.textbox_context import (
    TextBoxContext,
    has_meaningful_textbox_text,
)
from src.polish.textbox_formatting import (
    _format_textbox_context,
    _has_usable_caret_offset,
)
from src.polish.vision_context import get_recent_vision_context_summary
from src.provider.domain import ResolvedModel

_LOGGER = logging.getLogger("capswriter.polish.llm")


@dataclass(slots=True)
class PolishRequestContext:
    cfg: dict[str, Any]
    provider_name: str
    provider_options: dict[str, Any]
    base_url: str | None
    api_key: str | None
    model: str | None
    timeout_s: float
    temperature: Any
    max_output_tokens: Any
    prompt: str
    session_constraint: str
    captured_textbox_context: TextBoxContext | None
    textbox_context: str | None
    textbox_context_has_position: bool
    active_textbox_state: ActiveTextBoxState | None
    vision_context: str | None
    history: list[str]
    asr_history: list[str]
    lexicon_message: str | None
    prepared_at: float
    timing: dict[str, float]
    markdown_context: MarkdownContext | None = None
    strip_trailing_sentence_punctuation: bool = False


def _cfg() -> dict[str, Any]:
    return config_cache.get_polish_config()


def _qwen_asr_context_enabled() -> bool:
    return asr_context_policy() is not None


def _qwen_asr_textbox_enabled() -> bool:
    policy = asr_context_policy()
    return policy.textbox_enabled if policy else False


def is_llm_polish_enabled() -> bool:
    return bool(_cfg().get("enabled", False))


def _get_excluded_process_names(value: object) -> list[str]:
    if not isinstance(value, list):
        return []

    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _coerce_optional_positive_int(
    value: object, default: int | None = None
) -> int | None:
    if value is None:
        return default
    if not isinstance(value, (str, bytes, bytearray, int, float)):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else None


def _capture_textbox_context_sync(
    *,
    debug: bool,
    excluded_process_names: tuple[str, ...],
) -> TextBoxContext | None:
    """Use the shared TSF-first registry from synchronous preparation paths."""
    from src.polish.context_providers import (
        DEFAULT_CONTEXT_PROVIDER_REGISTRY,
        ContextCaptureOptions,
    )

    return asyncio.run(
        DEFAULT_CONTEXT_PROVIDER_REGISTRY.capture(
            ContextCaptureOptions(
                debug=debug,
                excluded_process_names=excluded_process_names,
            )
        )
    )


def _prepare_polish_request_context(
    *,
    captured_textbox_context: TextBoxContext | None = None,
    textbox_context_prepared: bool = False,
    textbox_capture_ms: float | None = None,
    active_textbox_state: ActiveTextBoxState | None = None,
    active_textbox_state_prepared: bool = False,
    active_textbox_state_capture_ms: float | None = None,
    asr_model: ResolvedModel | None = None,
) -> PolishRequestContext:
    prepared_textbox_context = captured_textbox_context
    captured_textbox_context = None
    cfg = _cfg()
    tc_cfg = cfg.get("textbox_context", {})
    timings: dict[str, float] = {}

    t0 = time.perf_counter()
    model: str | None = cfg.get("model") or None
    provider_name = provider_name_from_model(model)
    base_url, provider_options = foreground.provider_options(cfg)
    api_key = foreground._get_env("LLM_POLISH_API_KEY")
    timeout_s: float = float(cfg.get("timeout", 30.0))
    temperature = cfg.get("temperature")
    max_output_tokens = cfg.get("max_output_tokens")
    prompt: str = cfg.get("prompt", "")
    session_constraint = read_session_constraint()
    timings["config_env_ms"] = (time.perf_counter() - t0) * 1000.0

    textbox_context_enabled: bool = bool(tc_cfg.get("enabled", False))
    active_state_cfg = cfg.get("active_textbox_state", {})
    active_textbox_state_enabled = bool(active_state_cfg.get("enabled", False))
    asr_policy = asr_context_policy(asr_model) if asr_model else None
    asr_textbox_enabled = (
        asr_policy.textbox_enabled
        if asr_policy is not None
        else _qwen_asr_textbox_enabled()
        if asr_model is None
        else False
    )
    capture_textbox_context = textbox_context_enabled or asr_textbox_enabled
    textbox_context_max_chars: int = max(1, int(tc_cfg.get("max_chars", 4096)))
    textbox_context_max_tokens: int | None = _coerce_optional_positive_int(
        tc_cfg.get("max_tokens"),
        default=600,
    )
    textbox_context_debug: bool = bool(tc_cfg.get("debug", False))
    textbox_context_excluded_process_names = _get_excluded_process_names(
        tc_cfg.get("excluded_process_names")
    )

    textbox_context: str | None = None
    textbox_context_has_position = False
    captured: TextBoxContext | None = None
    if capture_textbox_context:
        if textbox_context_prepared:
            captured = prepared_textbox_context
            if textbox_capture_ms is not None:
                timings["textbox_capture_ms"] = textbox_capture_ms
        else:
            t0 = time.perf_counter()
            captured = _capture_textbox_context_sync(
                debug=textbox_context_debug,
                excluded_process_names=tuple(textbox_context_excluded_process_names),
            )
            timings["textbox_capture_ms"] = (time.perf_counter() - t0) * 1000.0

        if captured and has_meaningful_textbox_text(captured.text):
            captured_textbox_context = captured
            textbox_context_has_position = _has_usable_caret_offset(captured)
            if textbox_context_enabled:
                t0 = time.perf_counter()
                textbox_context, _was_truncated = _format_textbox_context(
                    captured,
                    textbox_context_max_chars,
                    textbox_context_max_tokens,
                    tc_cfg=tc_cfg,
                )
                timings["textbox_format_ms"] = (time.perf_counter() - t0) * 1000.0

    if active_textbox_state_enabled:
        if active_textbox_state_prepared:
            if active_textbox_state_capture_ms is not None:
                timings["active_textbox_state_capture_ms"] = (
                    active_textbox_state_capture_ms
                )
        else:
            t0 = time.perf_counter()
            active_textbox_state = get_active_textbox_state(
                debug=bool(active_state_cfg.get("debug", False)),
                excluded_process_names=textbox_context_excluded_process_names,
            )
            timings["active_textbox_state_capture_ms"] = (
                time.perf_counter() - t0
            ) * 1000.0
    else:
        active_textbox_state = None

    t0 = time.perf_counter()
    markdown_context = analyze_markdown_context(
        window_title=(
            active_textbox_state.window_title
            if active_textbox_state is not None
            else None
        ),
        process_name=(
            active_textbox_state.process_name
            if active_textbox_state is not None
            else captured.process_name
            if captured is not None
            else None
        ),
        text=captured.text if captured is not None else None,
        caret_offset=captured.caret_offset if captured is not None else None,
        selection_start=captured.selection_start if captured is not None else None,
        selection_end=captured.selection_end if captured is not None else None,
    )
    timings["markdown_context_ms"] = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    vision_context = get_recent_vision_context_summary()
    timings["vision_context_ms"] = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    history = get_finalized_history()
    timings["history_ms"] = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    asr_history = (
        get_asr_finalized_history(asr_model)
        if asr_model is not None
        else get_asr_finalized_history()
    )
    timings["asr_history_ms"] = (time.perf_counter() - t0) * 1000.0

    t0 = time.perf_counter()
    from src.infra.user_lexicon import get_lexicon_user_message  # local import

    lexicon_message = get_lexicon_user_message()
    timings["lexicon_ms"] = (time.perf_counter() - t0) * 1000.0

    return PolishRequestContext(
        cfg=cfg,
        provider_name=provider_name,
        provider_options=provider_options,
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_s=timeout_s,
        temperature=temperature,
        max_output_tokens=max_output_tokens,
        prompt=prompt,
        session_constraint=session_constraint,
        captured_textbox_context=captured_textbox_context,
        textbox_context=textbox_context,
        textbox_context_has_position=textbox_context_has_position,
        active_textbox_state=active_textbox_state,
        vision_context=vision_context,
        history=history,
        asr_history=asr_history,
        lexicon_message=lexicon_message,
        prepared_at=time.time(),
        timing=timings,
        markdown_context=markdown_context,
        strip_trailing_sentence_punctuation=(
            _should_strip_trailing_sentence_punctuation(
                cfg.get("context_rules"), active_textbox_state
            )
        ),
    )


async def prefetch_request_context(
    asr_model: ResolvedModel | None = None,
) -> PolishRequestContext | None:
    asr_policy = asr_context_policy(asr_model) if asr_model else None
    asr_context_enabled = (
        asr_policy is not None if asr_model is not None else _qwen_asr_context_enabled()
    )
    if not is_llm_polish_enabled() and not asr_context_enabled:
        return None
    try:
        cfg = _cfg()
        tc_cfg = cfg.get("textbox_context", {})
        active_state_cfg = cfg.get("active_textbox_state", {})
        active_textbox_state_enabled = is_llm_polish_enabled() and bool(
            active_state_cfg.get("enabled", False)
        )
        asr_textbox_enabled = (
            asr_policy.textbox_enabled
            if asr_model is not None and asr_policy is not None
            else _qwen_asr_textbox_enabled()
            if asr_model is None
            else False
        )
        capture_textbox_context = bool(tc_cfg.get("enabled", False)) or (
            asr_textbox_enabled
        )
        captured_textbox_context = None
        textbox_capture_ms = None
        if capture_textbox_context:
            from src.polish.context_providers import (
                DEFAULT_CONTEXT_PROVIDER_REGISTRY,
                ContextCaptureOptions,
            )

            started = time.perf_counter()
            captured_textbox_context = await DEFAULT_CONTEXT_PROVIDER_REGISTRY.capture(
                ContextCaptureOptions(
                    debug=bool(tc_cfg.get("debug", False)),
                    excluded_process_names=tuple(
                        _get_excluded_process_names(
                            tc_cfg.get("excluded_process_names")
                        )
                    ),
                )
            )
            textbox_capture_ms = (time.perf_counter() - started) * 1000.0

        active_textbox_state = None
        active_textbox_state_capture_ms = None
        if active_textbox_state_enabled:
            started = time.perf_counter()
            active_textbox_state = await asyncio.to_thread(
                get_active_textbox_state,
                debug=bool(active_state_cfg.get("debug", False)),
                excluded_process_names=tuple(
                    _get_excluded_process_names(tc_cfg.get("excluded_process_names"))
                ),
            )
            active_textbox_state_capture_ms = (time.perf_counter() - started) * 1000.0
        return await asyncio.to_thread(
            _prepare_polish_request_context,
            captured_textbox_context=captured_textbox_context,
            textbox_context_prepared=True,
            textbox_capture_ms=textbox_capture_ms,
            active_textbox_state=active_textbox_state,
            active_textbox_state_prepared=True,
            active_textbox_state_capture_ms=active_textbox_state_capture_ms,
            asr_model=asr_model,
        )
    except Exception as exc:
        _LOGGER.warning(
            "润色请求的上下文预取失败 error_type=%s",
            type(exc).__name__,
        )
        return None


async def prefetch_polish_request_context() -> PolishRequestContext | None:
    """Backward-compatible name for the shared polish/ASR context capture."""
    return await prefetch_request_context()
