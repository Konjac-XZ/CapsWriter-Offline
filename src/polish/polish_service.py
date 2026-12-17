from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from src.infra.runtime_logging import log_exception, trace
from src.pipeline.regex_replace import apply_regex_replacements
from src.polish import config_cache
from src.polish.context_rules import _match_context_rules
from src.polish.foreground import build_foreground_request, foreground_provider
from src.polish.postprocessors import (
    PolishPostprocessContext,
    run_polish_postprocessors,
)
from src.polish.prompt_builder import _build_messages
from src.polish.providers import PolishProviderConfig
from src.polish.providers.base import PolishStreamCallback, invoke_callback
from src.polish.request_context import PolishRequestContext
from src.polish.textbox_formatting import _format_active_textbox_state_message
from src.polish.ttft_monitor import (
    PolishTtftKey,
    TtftMonitorSettings,
    get_ttft_monitor,
)

_LOGGER = logging.getLogger("capswriter.polish.llm")


async def _retrieve_rules(
    context: PolishRequestContext, text: str
) -> tuple[str | None, tuple[int, ...]]:
    learned_rule_message: str | None = None
    learned_rule_ids: tuple[int, ...] = ()
    try:
        from src.personalization.retrieval import retrieve_rule_message

        retrieved_rules = await retrieve_rule_message(
            cfg=context.cfg,
            asr_text=text,
            textbox_context=context.textbox_context,
        )
        if retrieved_rules is not None:
            learned_rule_message = retrieved_rules.text
            learned_rule_ids = retrieved_rules.rule_ids
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log_exception(
            _LOGGER,
            "WARNING",
            "personalization.retrieval.failed",
            "个性化规则检索失败，本次校对继续",
            exc,
        )
        learned_rule_message = None
    return learned_rule_message, learned_rule_ids


async def _retrieve_symbols(
    context: PolishRequestContext,
    text: str,
    on_symbol_retrieval_start: Callable[[], None] | None,
) -> str | None:
    workspace_symbol_message: str | None = None
    try:
        from src.polish.workspace_symbols import (
            WORKSPACE_SYMBOL_CACHE,
            format_workspace_symbol_message,
            has_latin_identifier_fragment,
            workspace_symbol_recall_phrases,
        )
        from src.tsf_ipc import get_tsf_speech_tip_bridge

        symbol_started = time.perf_counter()
        symbol_contexts = (
            await get_tsf_speech_tip_bridge().query_workspace_symbol_contexts()
            if bool(
                context.cfg.get("vscode_workspace_context", {}).get("enabled", True)
            )
            and has_latin_identifier_fragment(text)
            else ()
        )
        if symbol_contexts and on_symbol_retrieval_start is not None:
            on_symbol_retrieval_start()
        symbol_matches = (
            await asyncio.to_thread(
                WORKSPACE_SYMBOL_CACHE.retrieve_many,
                text,
                symbol_contexts,
                include_fuzzy=False,
            )
            if symbol_contexts
            else []
        )
        recall_phrases = (
            await asyncio.to_thread(
                workspace_symbol_recall_phrases, text, symbol_matches
            )
            if symbol_contexts
            else ()
        )
        if recall_phrases:
            targeted_contexts = (
                await get_tsf_speech_tip_bridge().query_workspace_symbol_contexts(
                    "\n".join(recall_phrases)
                )
            )
            contexts_by_companion = {
                item.companion_handle or item.snapshot_id: item
                for item in (*symbol_contexts, *targeted_contexts)
            }
            symbol_contexts = tuple(contexts_by_companion.values())
            symbol_matches = await asyncio.to_thread(
                WORKSPACE_SYMBOL_CACHE.retrieve_many, text, symbol_contexts
            )
        workspace_symbol_message = format_workspace_symbol_message(
            symbol_matches,
            symbol_contexts,
        )
        symbol_log_args = (
            len(symbol_matches),
            workspace_symbol_message is not None,
            bool(recall_phrases),
            len(symbol_contexts),
            (time.perf_counter() - symbol_started) * 1000.0,
        )
        if workspace_symbol_message:
            _LOGGER.debug(
                "Workspace symbol retrieval matched_phrases=%d attached=%s "
                "targeted=%s companions=%d elapsed_ms=%.1f recall_phrases=%r "
                "provider_queries=%r matches=%r",
                *symbol_log_args,
                recall_phrases,
                [
                    item.recall_queries
                    for item in symbol_contexts
                    if item.recall_queries
                ],
                [
                    (match.kind, match.start, match.end, match.phrase, match.symbols)
                    for match in symbol_matches
                ],
            )
        else:
            trace(
                _LOGGER,
                "Workspace symbol retrieval matched_phrases=%d attached=%s "
                "targeted=%s companions=%d elapsed_ms=%.1f",
                *symbol_log_args,
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        trace(
            _LOGGER,
            "Workspace symbol retrieval unavailable error=%s",
            type(exc).__name__,
        )
    return workspace_symbol_message


async def execute_polish(
    text: str,
    context: PolishRequestContext,
    *,
    raise_on_failure: bool,
    task_id: str | None,
    on_delta: PolishStreamCallback | None,
    on_text: PolishStreamCallback | None,
    on_symbol_retrieval_start: Callable[[], None] | None,
    on_request_ready: Callable[[], None] | None,
) -> str:
    assert context.model is not None
    learned_rule_message, learned_rule_ids = await _retrieve_rules(context, text)
    workspace_symbol_message = await _retrieve_symbols(
        context, text, on_symbol_retrieval_start
    )
    messages = _build_messages(
        prompt=context.prompt,
        asr_text=text,
        textbox_context=context.textbox_context,
        vision_context=context.vision_context,
        history=context.history,
        textbox_context_has_position=context.textbox_context_has_position,
        lexicon_message=context.lexicon_message,
        session_constraint=context.session_constraint,
        learned_rule_message=learned_rule_message,
        active_textbox_state=context.active_textbox_state,
        markdown_context=context.markdown_context,
        context_rule_instructions=_match_context_rules(
            context.cfg.get("context_rules"),
            context.active_textbox_state,
        ),
        workspace_symbol_message=workspace_symbol_message,
        captured_textbox_context=context.captured_textbox_context,
    )
    state_cfg = context.cfg.get("active_textbox_state", {})
    state_enabled = bool(state_cfg.get("enabled", False))
    state_attached = (
        _format_active_textbox_state_message(context.active_textbox_state) is not None
    )
    trace(
        _LOGGER,
        "Polish request active textbox state enabled=%s captured=%s attached=%s source=%s process=%s",
        state_enabled,
        context.active_textbox_state is not None,
        state_attached,
        (
            context.active_textbox_state.source
            if context.active_textbox_state is not None
            else "none"
        ),
        (
            context.active_textbox_state.process_name or "unknown"
            if context.active_textbox_state is not None
            else "none"
        ),
    )
    request = build_foreground_request(
        model=context.model,
        messages=messages,
        temperature=context.temperature,
        max_output_tokens=context.max_output_tokens,
        source_text=text,
        options=context.provider_options,
    )
    monitor_settings = TtftMonitorSettings.from_config(config_cache.get_polish_config())
    ttft_monitor = (
        get_ttft_monitor(monitor_settings) if monitor_settings.enabled else None
    )
    ttft_key = PolishTtftKey(
        provider=context.provider_name,
        model=context.model,
        endpoint=(context.base_url or "").rstrip("/"),
    )
    request_started_at: float | None = None
    first_text_at: float | None = None
    hard_warning_sent = False
    hard_warning_timer: asyncio.TimerHandle | None = None

    def warn_hard_limit() -> None:
        nonlocal hard_warning_sent
        if (
            ttft_monitor is None
            or hard_warning_sent
            or first_text_at is not None
            or request_started_at is None
        ):
            return
        hard_warning_sent = True
        ttft_monitor.hard_limit_reached(
            ttft_key,
            elapsed_ms=(time.monotonic() - request_started_at) * 1000,
            task_id=task_id,
        )

    async def monitored_on_text(revised_text: str) -> None:
        nonlocal first_text_at
        if (
            ttft_monitor is not None
            and first_text_at is None
            and request_started_at is not None
            and revised_text.strip()
        ):
            observed_at = time.monotonic()
            if hard_warning_timer is not None:
                hard_warning_timer.cancel()
            ttft_ms = (observed_at - request_started_at) * 1000
            if ttft_ms >= monitor_settings.hard_limit_ms:
                warn_hard_limit()
            first_text_at = observed_at
            ttft_monitor.record(ttft_key, ttft_ms, task_id=task_id)
        await invoke_callback(on_text, revised_text)

    try:
        if on_request_ready is not None:
            on_request_ready()
        if ttft_monitor is not None:
            request_started_at = time.monotonic()
            hard_warning_timer = asyncio.get_running_loop().call_later(
                monitor_settings.hard_limit_ms / 1000,
                warn_hard_limit,
            )
        async with foreground_provider(
            PolishProviderConfig(
                name=context.provider_name,
                api_key=context.api_key,
                base_url=context.base_url,
                timeout_s=context.timeout_s,
                options=context.provider_options,
            )
        ) as provider:
            result = await provider.complete(
                request,
                on_delta=on_delta,
                on_text=monitored_on_text if ttft_monitor is not None else on_text,
            )
        if not isinstance(result.text, str) or not result.text.strip():
            raise ValueError("Polish provider returned no usable text")
        if learned_rule_ids:
            try:
                from src.personalization.store import record_rule_usage

                await asyncio.to_thread(record_rule_usage, learned_rule_ids)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_exception(
                    _LOGGER,
                    "WARNING",
                    "personalization.usage_record_failed",
                    "个性化规则使用次数保存失败",
                    exc,
                )
        if result.usage is not None:
            prompt_tokens = result.usage.prompt_tokens
            cached_tokens = result.usage.cached_tokens
            cache_hit_ratio = (
                cached_tokens / prompt_tokens
                if cached_tokens is not None
                and prompt_tokens is not None
                and prompt_tokens > 0
                else None
            )
            trace(
                _LOGGER,
                "Polish token usage provider=%s model=%s prompt_tokens=%s "
                "cached_tokens=%s cache_write_tokens=%s completion_tokens=%s "
                "cache_hit_ratio=%s usage_is_final=%s termination_reason=%s",
                context.provider_name,
                context.model,
                prompt_tokens,
                cached_tokens,
                result.usage.cache_write_tokens,
                result.usage.completion_tokens,
                f"{cache_hit_ratio:.4f}" if cache_hit_ratio is not None else "unknown",
                result.usage_is_final,
                result.termination_reason,
            )
        polished_text = run_polish_postprocessors(
            result.text.strip(),
            PolishPostprocessContext(
                source_text=text,
                textbox_context=context.captured_textbox_context,
                active_textbox_state=context.active_textbox_state,
            ),
            context.cfg,
        )
        return apply_regex_replacements(polished_text, stage="polish")
    except Exception:
        if raise_on_failure:
            raise
        return text
    finally:
        if hard_warning_timer is not None:
            hard_warning_timer.cancel()
