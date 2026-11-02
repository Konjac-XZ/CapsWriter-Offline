from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any

from src.infra.runtime_logging import log_event, trace
from src.polish.postprocessors.contracts import (
    PolishPostprocessContext,
    PolishPostprocessor,
)
from src.polish.postprocessors.duplicate_current_line_prefix import (
    DUPLICATE_CURRENT_LINE_PREFIX_POSTPROCESSOR,
)
from src.polish.postprocessors.duplicate_sentence_end_punctuation import (
    DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR,
)
from src.polish.postprocessors.smart_quotes import SMART_QUOTES_POSTPROCESSOR


_LOGGER = logging.getLogger("capswriter.polish.postprocessors")

DEFAULT_POLISH_POSTPROCESSORS: tuple[PolishPostprocessor, ...] = (
    DUPLICATE_CURRENT_LINE_PREFIX_POSTPROCESSOR,
    SMART_QUOTES_POSTPROCESSOR,
    DUPLICATE_SENTENCE_END_PUNCTUATION_POSTPROCESSOR,
)


def run_polish_postprocessors(
    text: str,
    context: PolishPostprocessContext,
    config: Mapping[str, Any],
    *,
    processors: Sequence[PolishPostprocessor] | None = None,
) -> str:
    """Run enabled postprocessors in order, isolating each processor failure."""

    current = text
    selected_processors = (
        DEFAULT_POLISH_POSTPROCESSORS if processors is None else processors
    )
    for processor in selected_processors:
        started = time.perf_counter()
        try:
            raw_processor_config = config.get(processor.name, {})
            processor_config = (
                raw_processor_config
                if isinstance(raw_processor_config, Mapping)
                else {}
            )
            if not processor.is_enabled(processor_config):
                continue
            candidate = processor.process(current, context)
        except Exception as exc:  # noqa: BLE001 - plugins must fail open
            log_event(
                _LOGGER,
                "WARNING",
                "polish.postprocessor_failed",
                "润色后处理器执行失败，保留原输入",
                processor=processor.name,
                error_type=type(exc).__name__,
            )
            continue

        if not isinstance(candidate, str):
            log_event(
                _LOGGER,
                "WARNING",
                "polish.postprocessor_invalid_result",
                "润色后处理器返回了非字符串结果，保留原输入",
                processor=processor.name,
                result_type=type(candidate).__name__,
            )
            continue
        if not candidate.strip():
            log_event(
                _LOGGER,
                "WARNING",
                "polish.postprocessor_empty_result",
                "润色后处理器返回了空文本，保留原输入",
                processor=processor.name,
            )
            continue

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        trace(
            _LOGGER,
            "Polish postprocessor completed processor=%s elapsed_ms=%.1f "
            "input_chars=%d output_chars=%d changed=%s",
            processor.name,
            elapsed_ms,
            len(current),
            len(candidate),
            candidate != current,
        )
        current = candidate

    return current
