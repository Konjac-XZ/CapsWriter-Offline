"""Alibaba Cloud ASR capability profiles and semantic projections."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from src.provider.domain import InputMode, ResolvedModel
from src.transcribe.backend_profiles import BackendProfile
from src.transcribe.contracts import (
    BackendProjection,
    BackendTarget,
    FeatureSupport,
    HintStrength,
    MappingKind,
    ProjectionReport,
    RecognitionContext,
    RecognitionOptions,
    SupportStatus,
    TextContextKind,
    TimestampGranularity,
    TranscriptionCapabilities,
)


_MAX_CONTEXT_MESSAGES_PER_ROLE = 5
_MAX_CONTEXT_CHARS_PER_ROUND = 400
_MAX_VOCABULARY = 2000
_MAX_SUPER_HOTWORDS = 50
_LEGACY_CONTEXT_MAX_CHARS = 12000


def _support(
    status: SupportStatus,
    mapping: MappingKind,
    **constraints: Any,
) -> FeatureSupport:
    return FeatureSupport(status=status, mapping=mapping, constraints=constraints)


def _unsupported_requested_options(
    options: RecognitionOptions,
    *,
    diarization_supported: bool = False,
    disfluency_supported: bool = False,
) -> list[str]:
    unsupported: list[str] = []
    if options.punctuation is False:
        unsupported.append("options.punctuation")
    if options.disfluency_removal and not disfluency_supported:
        unsupported.append("options.disfluency_removal")
    if options.diarization and not diarization_supported:
        unsupported.append("options.diarization")
    if options.audio_events:
        unsupported.append("options.audio_events")
    return unsupported


def _text_message(role: str, text: str) -> dict[str, Any]:
    content_type = "text" if role == "assistant" else "input_text"
    return {
        "role": role,
        "content": [{"type": content_type, "text": text}],
    }


def _context_role(kind: TextContextKind) -> str:
    if kind is TextContextKind.PRIOR_ASSISTANT_REPLY:
        return "assistant"
    return "user"


def _project_qwen3_context(
    context: RecognitionContext,
) -> tuple[list[dict[str, Any]], bool, bool, bool]:
    """Project neutral context to Qwen Audio 3's ordered message format."""
    entries: list[tuple[str, str]] = []
    if context.background:
        entries.append(("user", context.background))
    entries.extend((_context_role(item.kind), item.text) for item in context.text_items)

    selected_indices: set[int] = set()
    truncated = False
    for role in ("user", "assistant"):
        role_indices = [
            index
            for index, (entry_role, _text) in enumerate(entries)
            if entry_role == role
        ]
        if len(role_indices) > _MAX_CONTEXT_MESSAGES_PER_ROLE:
            truncated = True
        if role == "user" and context.background and role_indices:
            selected_indices.add(role_indices[0])
            remaining = _MAX_CONTEXT_MESSAGES_PER_ROLE - 1
            selected_indices.update(role_indices[1:][-remaining:])
        else:
            selected_indices.update(role_indices[-_MAX_CONTEXT_MESSAGES_PER_ROLE:])

    messages: list[dict[str, Any]] = []
    background_encoded = False
    text_context_encoded = False
    latest_user_chars = 0
    have_user = False
    for index, (role, raw_text) in enumerate(entries):
        if index not in selected_indices:
            continue
        text = raw_text.replace("\x00", "").strip()
        if not text:
            continue
        if role == "assistant" and not have_user:
            truncated = True
            continue
        if role == "user":
            have_user = True
            limit = _MAX_CONTEXT_CHARS_PER_ROUND
            latest_user_chars = min(len(text), limit)
        else:
            limit = max(0, _MAX_CONTEXT_CHARS_PER_ROUND - latest_user_chars)
        if limit <= 0:
            truncated = True
            continue
        if len(text) > limit:
            text = text[:limit].rstrip()
            truncated = True
        if text:
            messages.append(_text_message(role, text))
            if context.background and index == 0:
                background_encoded = True
            else:
                text_context_encoded = True
    return messages, truncated, background_encoded, text_context_encoded


def _normalize_hotword(text: str) -> str:
    value = str(text or "").strip()
    if (
        len(value) >= 4
        and value.startswith("\\`")
        and (value.endswith("`\\") or value.endswith("\\`"))
    ):
        return value[2:-2].strip()
    if len(value) >= 2 and value.startswith("`") and value.endswith("`"):
        return value[1:-1].strip()
    return value


def _valid_hotword(text: str) -> bool:
    if not text:
        return False
    if any(ord(char) > 127 for char in text):
        return len(text) <= 15
    return len(text.split()) <= 7


def _setting_vocabulary(settings: Mapping[str, Any]) -> dict[str, int]:
    value = settings.get("vocabulary")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            return {}
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, int] = {}
    for raw_word, raw_weight in value.items():
        word = _normalize_hotword(str(raw_word))
        try:
            weight = int(raw_weight)
        except (TypeError, ValueError):
            continue
        if _valid_hotword(word) and (1 <= weight <= 5 or weight == 50):
            result[word] = weight
    return result


def _project_vocabulary(
    context: RecognitionContext,
    settings: Mapping[str, Any],
) -> tuple[dict[str, int], bool]:
    vocabulary: dict[str, int] = {}
    truncated = False
    super_count = 0
    weights = {
        HintStrength.NORMAL: 3,
        HintStrength.HIGH: 5,
        HintStrength.CRITICAL: 50,
    }
    for hint in context.hotwords:
        word = _normalize_hotword(hint.text)
        if not _valid_hotword(word):
            truncated = True
            continue
        weight = weights[hint.strength]
        if weight == 50:
            if super_count >= _MAX_SUPER_HOTWORDS:
                weight = 5
                truncated = True
            else:
                super_count += 1
        vocabulary[word] = weight

    # Explicit provider values keep their historical precedence over the live lexicon.
    for word, weight in _setting_vocabulary(settings).items():
        vocabulary[word] = weight

    if len(vocabulary) > _MAX_VOCABULARY:
        vocabulary = dict(list(vocabulary.items())[:_MAX_VOCABULARY])
        truncated = True
    return vocabulary, truncated


def _parse_language_hints(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return ()
        try:
            value = json.loads(stripped)
        except Exception:
            value = [part.strip() for part in stripped.split(",")]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(
        dict.fromkeys(str(item).strip().lower() for item in value if str(item).strip())
    )


def _configured_languages(model: ResolvedModel) -> tuple[str, ...]:
    languages = _parse_language_hints(model.settings.get("language_hints"))
    if languages:
        return languages
    language = str(model.settings.get("language") or "").strip().lower()
    return (language,) if language else ()


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True, slots=True)
class QwenAudio3Profile:
    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del target
        is_message = (
            model.upstream_model.strip().casefold()
            == "qwen-audio-3.1-asr-flash-message"
        )
        is_3_1_file = (
            model.input_mode is InputMode.FILE_UPLOAD
            and model.upstream_model.strip().casefold() == "qwen-audio-3.1-asr-flash"
        )
        common_constraints = {
            "max_messages_per_role": _MAX_CONTEXT_MESSAGES_PER_ROLE,
            "max_chars_per_round": _MAX_CONTEXT_CHARS_PER_ROUND,
        }
        output_options: dict[str, FeatureSupport] = {
            "punctuation": _support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                fixed=True,
            ),
            "timestamps": _support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                granularity="word",
                fixed=True,
            ),
            "text_normalization": FeatureSupport(),
            "disfluency_removal": (
                _support(SupportStatus.GUARANTEED, MappingKind.NATIVE)
                if is_message
                else FeatureSupport()
            ),
            "diarization": (
                _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    upstream_field="speaker_diarization_enabled",
                )
                if is_3_1_file
                else FeatureSupport()
            ),
            "audio_events": FeatureSupport(),
        }
        if model.input_mode is InputMode.LIVE_AUDIO:
            output_options["endpointing"] = _support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                silence_ms=(200, 6000),
                sensitivity=(-1.0, 1.0),
                semantic=not is_message,
            )
        return TranscriptionCapabilities(
            background=_support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                **common_constraints,
            ),
            text_context=_support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                **common_constraints,
            ),
            hotwords=_support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                max_items=_MAX_VOCABULARY,
                max_super_hotwords=_MAX_SUPER_HOTWORDS,
                weights=(1, 2, 3, 4, 5, 50),
            ),
            language_hints=(
                FeatureSupport()
                if is_message
                else _support(
                    SupportStatus.GUARANTEED,
                    MappingKind.NATIVE,
                    max_items=4,
                )
            ),
            output_options=output_options,
            dynamic_context_update=model.input_mode is InputMode.LIVE_AUDIO,
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        is_3_1 = (
            model.upstream_model.strip()
            .casefold()
            .startswith("qwen-audio-3.1-asr-flash")
        )
        is_3_1_file = is_3_1 and model.input_mode is InputMode.FILE_UPLOAD
        is_message = (
            model.upstream_model.strip().casefold()
            == "qwen-audio-3.1-asr-flash-message"
        )
        encoded: list[str] = []
        truncated: list[str] = []
        omitted: list[str] = []
        unsupported = _unsupported_requested_options(
            options,
            diarization_supported=is_3_1_file,
            disfluency_supported=is_message,
        )
        parameters: dict[str, Any] = {}
        input_payload: dict[str, Any] = {}

        diarization_enabled = is_3_1_file and (
            options.diarization
            or _as_bool(model.settings.get("speaker_diarization_enabled"), False)
        )
        if diarization_enabled:
            parameters["speaker_diarization_enabled"] = True
            if options.diarization:
                encoded.append("options.diarization")
        if is_message and options.disfluency_removal:
            parameters["disfluency_removal_enabled"] = True
            encoded.append("options.disfluency_removal")
        elif is_message and "disfluency_removal_enabled" in model.settings:
            parameters["disfluency_removal_enabled"] = _as_bool(
                model.settings.get("disfluency_removal_enabled"), False
            )
        if is_message and "intermediate_result_enabled" in model.settings:
            parameters["intermediate_result_enabled"] = _as_bool(
                model.settings.get("intermediate_result_enabled"), False
            )
        if is_3_1 and not diarization_enabled and "keep_dialect" in model.settings:
            parameters["keep_dialect"] = _as_bool(
                model.settings.get("keep_dialect"), False
            )
        elif diarization_enabled and _as_bool(
            model.settings.get("keep_dialect"), False
        ):
            omitted.append("settings.keep_dialect")

        (
            messages,
            context_truncated,
            background_encoded,
            text_context_encoded,
        ) = _project_qwen3_context(context)
        if messages:
            input_payload["context"] = messages
            if background_encoded:
                encoded.append("background")
            if text_context_encoded:
                encoded.append("text_context")
        if context_truncated:
            truncated.append("text_context")

        vocabulary, vocabulary_truncated = _project_vocabulary(context, model.settings)
        if vocabulary:
            parameters["vocabulary"] = vocabulary
            if context.hotwords:
                encoded.append("hotwords")
        else:
            vocabulary_id = str(model.settings.get("vocabulary_id") or "").strip()
            if vocabulary_id:
                parameters["vocabulary_id"] = vocabulary_id
        if vocabulary_truncated:
            truncated.append("hotwords")

        languages = context.language_hints or _configured_languages(model)
        if languages and not diarization_enabled and not is_message:
            parameters["language_hints"] = list(languages[:4])
            if context.language_hints:
                encoded.append("language_hints")
            if len(languages) > 4:
                truncated.append("language_hints")
        elif languages and context.language_hints:
            omitted.append("language_hints")
        elif languages and is_message:
            omitted.append("settings.language_hints")

        if model.input_mode is InputMode.LIVE_AUDIO:
            if is_3_1:
                vad_model = str(model.settings.get("vad_model") or "").strip()
                if vad_model in {"near_meeting_16k", "far_field_meeting_16k"}:
                    parameters["vad_model"] = vad_model
            parameters.update(
                {
                    "max_sentence_silence": max(
                        200,
                        min(
                            6000,
                            _as_int(model.settings.get("max_sentence_silence"), 1300),
                        ),
                    ),
                    "heartbeat": _as_bool(model.settings.get("heartbeat"), False),
                }
            )
            if not is_message:
                parameters["semantic_punctuation_enabled"] = _as_bool(
                    model.settings.get("semantic_punctuation_enabled"), False
                )
                parameters["multi_threshold_mode_enabled"] = _as_bool(
                    model.settings.get("multi_threshold_mode_enabled"), False
                )
            endpointing = options.endpointing
            if endpointing is not None:
                if endpointing.enabled is False:
                    unsupported.append("options.endpointing.enabled")
                if endpointing.semantic is not None:
                    if is_message:
                        unsupported.append("options.endpointing.semantic")
                    else:
                        parameters["semantic_punctuation_enabled"] = (
                            endpointing.semantic
                        )
                        encoded.append("options.endpointing.semantic")
                if endpointing.silence_ms is not None:
                    silence_ms = max(200, min(6000, endpointing.silence_ms))
                    parameters["max_sentence_silence"] = silence_ms
                    encoded.append("options.endpointing.silence_ms")
                    if silence_ms != endpointing.silence_ms:
                        truncated.append("options.endpointing.silence_ms")
                if endpointing.sensitivity is not None:
                    sensitivity = max(-1.0, min(1.0, endpointing.sensitivity))
                    parameters["speech_noise_threshold"] = sensitivity
                    encoded.append("options.endpointing.sensitivity")
                    if sensitivity != endpointing.sensitivity:
                        truncated.append("options.endpointing.sensitivity")
        elif options.endpointing is not None:
            unsupported.append("options.endpointing")

        if options.text_normalization:
            unsupported.append("options.text_normalization")
        if options.timestamps not in {
            TimestampGranularity.NONE,
            TimestampGranularity.WORD,
        }:
            unsupported.append("options.timestamps")

        payload: dict[str, Any] = {"parameters": parameters}
        if input_payload:
            payload["input"] = input_payload
        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(dict.fromkeys(encoded)),
                omitted=tuple(dict.fromkeys(omitted)),
                truncated=tuple(dict.fromkeys(truncated)),
                unsupported=tuple(dict.fromkeys(unsupported)),
                target_slug=target.provider_slug,
            ),
        )


def _legacy_hotword_block(
    context: RecognitionContext,
) -> tuple[str, bool]:
    words = tuple(
        dict.fromkeys(
            hint.text.replace("\x00", "").replace("\r", " ").replace("\n", " ").strip()
            for hint in context.hotwords
            if hint.text.replace("\x00", "").strip()
        )
    )
    if not words:
        return "", bool(context.hotwords)

    prefix = "<hot-word>\n\n"
    suffix = "\n\n</hot-word>"
    available = _LEGACY_CONTEXT_MAX_CHARS - len(prefix) - len(suffix)
    lines: list[str] = []
    used = 0
    truncated = False
    for word in words:
        line = f"- {word}"
        separator = 1 if lines else 0
        if used + separator + len(line) > available:
            truncated = True
            continue
        lines.append(line)
        used += separator + len(line)

    if not lines:
        # Preserve at least one literal hint even if a malformed local lexicon
        # contains a term larger than the entire compatibility prompt budget.
        literal_budget = max(1, available - 2)
        lines.append(f"- {words[0][:literal_budget]}")
        truncated = True
    joined_lines = "\n".join(lines)
    return f"{prefix}{joined_lines}{suffix}", truncated


def _legacy_context_text(
    context: RecognitionContext,
) -> tuple[str, tuple[str, ...], bool, bool, bool, bool]:
    """Build the lossy Legacy prompt while reserving space for hotwords."""

    hotword_block, hotwords_truncated = _legacy_hotword_block(context)
    separator_length = 2 if hotword_block else 0
    context_budget = max(
        0,
        _LEGACY_CONTEXT_MAX_CHARS - len(hotword_block) - separator_length,
    )

    sections: list[tuple[str, str]] = []
    if context.background:
        sections.append(("background", context.background))
    for item in context.text_items:
        label = (
            "assistant"
            if item.kind is TextContextKind.PRIOR_ASSISTANT_REPLY
            else "user"
        )
        sections.append(("text_context", f"{label}: {item.text}"))

    selected: list[str] = []
    encoded_features: set[str] = set()
    truncated_features: set[str] = set()
    used = 0
    for index, (feature, raw_text) in enumerate(sections):
        text = raw_text.replace("\x00", "").strip()
        if not text:
            continue
        separator = 1 if selected else 0
        available = context_budget - used - separator
        if available <= 0:
            truncated_features.update(
                remaining_feature
                for remaining_feature, _remaining_text in sections[index:]
            )
            break
        if len(text) > available:
            text = text[:available].rstrip()
            truncated_features.add(feature)
            truncated_features.update(
                remaining_feature
                for remaining_feature, _remaining_text in sections[index + 1 :]
            )
        if text:
            selected.append(text)
            encoded_features.add(feature)
            used += separator + len(text)
        if truncated_features:
            break

    context_text = "\n".join(selected)
    if context_text and hotword_block:
        text = f"{context_text}\n\n{hotword_block}"
    else:
        text = context_text or hotword_block
    return (
        text,
        tuple(
            feature
            for feature in ("background", "text_context")
            if feature in truncated_features
        ),
        "background" in encoded_features,
        "text_context" in encoded_features,
        bool(hotword_block),
        hotwords_truncated,
    )


@dataclass(frozen=True, slots=True)
class QwenAsrLegacyProfile:
    def capabilities(
        self,
        target: BackendTarget,
        model: ResolvedModel,
    ) -> TranscriptionCapabilities:
        del target
        output_options: dict[str, FeatureSupport] = {
            "punctuation": _support(
                SupportStatus.CONDITIONAL,
                MappingKind.NATIVE,
                fixed=True,
            ),
            "timestamps": FeatureSupport(),
            "disfluency_removal": FeatureSupport(),
            "diarization": FeatureSupport(),
            "audio_events": FeatureSupport(),
        }
        if model.input_mode is InputMode.FILE_UPLOAD:
            output_options["text_normalization"] = _support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                languages=("zh", "en"),
            )
        else:
            output_options["text_normalization"] = FeatureSupport()
            output_options["endpointing"] = _support(
                SupportStatus.GUARANTEED,
                MappingKind.NATIVE,
                silence_ms=(200, 6000),
                sensitivity=(-1.0, 1.0),
                semantic=False,
            )
        return TranscriptionCapabilities(
            background=_support(
                SupportStatus.CONDITIONAL,
                MappingKind.LOSSY,
                transport=(
                    "system_message"
                    if model.input_mode is InputMode.FILE_UPLOAD
                    else "sdk_corpus_text"
                ),
                documented=False,
                max_chars=_LEGACY_CONTEXT_MAX_CHARS,
            ),
            text_context=_support(
                SupportStatus.CONDITIONAL,
                MappingKind.LOSSY,
                transport=(
                    "system_message"
                    if model.input_mode is InputMode.FILE_UPLOAD
                    else "sdk_corpus_text"
                ),
                documented=False,
                max_chars=_LEGACY_CONTEXT_MAX_CHARS,
            ),
            hotwords=_support(
                SupportStatus.CONDITIONAL,
                MappingKind.LOSSY,
                transport=(
                    "system_message"
                    if model.input_mode is InputMode.FILE_UPLOAD
                    else "sdk_corpus_text"
                ),
                documented=False,
                format="hot-word prompt block",
                shared_max_chars=_LEGACY_CONTEXT_MAX_CHARS,
            ),
            language_hints=_support(
                SupportStatus.GUARANTEED,
                MappingKind.LOSSY,
                max_items=1,
            ),
            output_options=output_options,
        )

    def project(
        self,
        target: BackendTarget,
        model: ResolvedModel,
        context: RecognitionContext,
        options: RecognitionOptions,
    ) -> BackendProjection:
        encoded: list[str] = []
        truncated: list[str] = []
        conditional: list[str] = []
        unsupported = _unsupported_requested_options(options)
        payload: dict[str, Any] = {}

        (
            context_text,
            context_truncated_features,
            background_encoded,
            text_context_encoded,
            hotwords_encoded,
            hotwords_truncated,
        ) = _legacy_context_text(context)
        if context_text:
            if model.input_mode is InputMode.FILE_UPLOAD:
                payload["messages"] = [
                    {"role": "system", "content": [{"text": context_text}]}
                ]
            else:
                payload["transcription_params"] = {"corpus_text": context_text}
            if background_encoded:
                encoded.append("background")
                conditional.append("background")
            if text_context_encoded:
                encoded.append("text_context")
                conditional.append("text_context")
            if hotwords_encoded:
                encoded.append("hotwords")
                conditional.append("hotwords")
        truncated.extend(context_truncated_features)
        if hotwords_truncated:
            truncated.append("hotwords")

        languages = context.language_hints or _configured_languages(model)
        if languages:
            key = (
                "asr_options"
                if model.input_mode is InputMode.FILE_UPLOAD
                else "transcription_params"
            )
            values = dict(payload.get(key, {}))
            values["language"] = languages[0]
            payload[key] = values
            if context.language_hints:
                encoded.append("language_hints")
            if len(languages) > 1:
                truncated.append("language_hints")

        if model.input_mode is InputMode.FILE_UPLOAD:
            asr_options = dict(payload.get("asr_options", {}))
            configured_itn = _as_bool(model.settings.get("enable_itn"), True)
            asr_options["enable_itn"] = (
                options.text_normalization
                if options.text_normalization is not None
                else configured_itn
            )
            payload["asr_options"] = asr_options
            if options.text_normalization is not None:
                encoded.append("options.text_normalization")
            if options.endpointing is not None:
                unsupported.append("options.endpointing")
        else:
            if options.text_normalization:
                unsupported.append("options.text_normalization")
            endpointing = options.endpointing
            if endpointing is not None:
                endpoint_payload: dict[str, Any] = {}
                if endpointing.enabled is not None:
                    endpoint_payload["enabled"] = endpointing.enabled
                    encoded.append("options.endpointing.enabled")
                if endpointing.silence_ms is not None:
                    silence_ms = max(200, min(6000, endpointing.silence_ms))
                    endpoint_payload["silence_ms"] = silence_ms
                    encoded.append("options.endpointing.silence_ms")
                    if silence_ms != endpointing.silence_ms:
                        truncated.append("options.endpointing.silence_ms")
                if endpointing.sensitivity is not None:
                    sensitivity = max(-1.0, min(1.0, endpointing.sensitivity))
                    endpoint_payload["sensitivity"] = sensitivity
                    encoded.append("options.endpointing.sensitivity")
                    if sensitivity != endpointing.sensitivity:
                        truncated.append("options.endpointing.sensitivity")
                if endpointing.semantic:
                    unsupported.append("options.endpointing.semantic")
                if endpoint_payload:
                    payload["endpointing"] = endpoint_payload

        if options.timestamps is not TimestampGranularity.NONE:
            unsupported.append("options.timestamps")

        return BackendProjection(
            target=target,
            payload=payload,
            report=ProjectionReport(
                encoded=tuple(dict.fromkeys(encoded)),
                truncated=tuple(dict.fromkeys(truncated)),
                conditional=tuple(dict.fromkeys(conditional)),
                unsupported=tuple(dict.fromkeys(unsupported)),
                target_slug=target.provider_slug,
            ),
        )


ALIBABA_PROFILES: dict[str, BackendProfile] = {
    "qwen-audio": QwenAudio3Profile(),
    "qwen-audio-legacy": QwenAsrLegacyProfile(),
}
