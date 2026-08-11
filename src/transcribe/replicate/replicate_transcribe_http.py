import base64
import io
import os
import time
import random
from typing import Tuple

from src.infra.cosmic import console
from src.transcribe.contracts import PreparedRequestExtensions
from src.transcribe.openai.openai_transcribe_http import emit_transcript_delta
from src.provider.provider_settings import (
    get_bool as ps_get_bool,
    get_str as ps_get_str,
)


def _get_model() -> str:
    """Replicate model identifier sourced from provider settings."""
    model = (
        ps_get_str("model", default="gpt-4o-mini-transcribe")
        or "gpt-4o-mini-transcribe"
    )
    return "openai/" + model.strip()


def _get_input_key() -> str:
    """The input field name for audio on Replicate; default to 'audio_file' for wide compatibility."""
    key = ps_get_str("input_key", default="audio_file")
    return key if key else "audio_file"


def _ensure_token():
    token = ps_get_str("api_token", env="REPLICATE_API_TOKEN", default=None)
    if not token:
        raise RuntimeError(
            "REPLICATE_API_TOKEN environment variable is required for provider=replicate"
        )
    # Replicate SDK expects REPLICATE_API_TOKEN in the process environment.
    os.environ["REPLICATE_API_TOKEN"] = token


def _replicate_debug() -> bool:
    return ps_get_bool("debug", default=True)


def _get_audio_transport_mode() -> str:
    """Return preferred audio payload transport: 'file' or 'data_uri'."""
    mode = ps_get_str("audio_transport", default="file") or "file"
    mode = mode.strip().lower()
    if mode not in {"file", "data_uri"}:
        mode = "file"
    return mode


def _log_send_info(
    model: str, input_key: str, audio_input, payload_mime: str | None = None
):
    try:
        if not _replicate_debug():
            return
        info = {
            "model": model,
            "input_key": input_key,
            "input_type": type(audio_input).__name__,
            "mime": payload_mime,
        }
        # If it's a file object or has a name, try to show name and size
        try:
            name = getattr(audio_input, "name", None)
            if name and os.path.exists(name):
                info["path"] = name
                info["size_bytes"] = os.path.getsize(name)
        except Exception:
            pass
        # If it's a path string, show existence and size
        try:
            if isinstance(audio_input, str):
                if audio_input.startswith("data:"):
                    info["path"] = "data-uri"
                    info["data_uri_chars"] = len(audio_input)
                else:
                    info["path"] = audio_input
                    if os.path.exists(audio_input):
                        info["size_bytes"] = os.path.getsize(audio_input)
        except Exception:
            pass
        console.print("[Replicate Debug] Sending:", info, style="dim")
    except Exception:
        pass


def _mime_to_suffix(payload_mime: str) -> str:
    """Map common audio MIME types to safe file extensions."""
    if not payload_mime:
        return ".wav"
    m = payload_mime.lower()
    if "mpeg" in m or "mp3" in m:
        return ".mp3"
    if "wav" in m or "wave" in m:
        return ".wav"
    if "ogg" in m:
        return ".ogg"
    if "mpeg" in m:
        return ".mp3"
    # Default to .wav
    return ".wav"


def _payload_bytes(payload_buf: io.BytesIO) -> bytes:
    """Extract raw bytes from the provided buffer, rewinding if possible."""
    try:
        payload_buf.seek(0)
    except Exception:
        pass
    try:
        data = payload_buf.getvalue()
    except Exception:
        data = payload_buf.read()
    if not data:
        raise ValueError("Audio buffer is empty (0 bytes)")
    return data


def _make_audio_input_file(payload_bytes: bytes, payload_mime: str) -> io.BytesIO:
    """Create a BytesIO file-like object suited for Replicate uploads."""
    suffix = _mime_to_suffix(payload_mime)
    bio = io.BytesIO(payload_bytes)
    bio.name = f"audio_file{suffix}"
    return bio


def _make_audio_input_data_uri(payload_bytes: bytes, payload_mime: str) -> str:
    """Create a data URI string for Replicate uploads; best for small files."""
    mime = payload_mime or "application/octet-stream"
    encoded = base64.b64encode(payload_bytes).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def build_transcription_inputs(
    audio_input: object,
    language: str,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
) -> dict[str, object]:
    """Build model inputs and consume a schema-specific projection."""
    inputs: dict[str, object] = {
        "language": language,
        _get_input_key(): audio_input,
    }
    projected: dict[str, object] = {}
    if extensions is not None:
        for projection in extensions.backend_projections:
            if projection.target.profile_id.strip().lower() == "replicate":
                projected.update(projection.payload)
    if prompt and not ({"prompt", "initial_prompt"} & projected.keys()):
        inputs["prompt"] = prompt
    if temperature is not None:
        inputs["temperature"] = float(temperature)
    inputs.update(projected)
    return inputs


async def _incremental_results_run(
    audio_input,
    language: str,
    task_id: str,
    time_start: float,
    record_stop: float,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
) -> Tuple[str, int, float, float]:
    import replicate

    model = _get_model()
    input_key = _get_input_key()
    try:
        audio_input.seek(0)
    except Exception:
        pass
    _log_send_info(model, input_key, audio_input, None)
    inputs = build_transcription_inputs(
        audio_input, language, prompt, temperature, extensions
    )

    t_submit = time.time()
    current = ""
    last_emit = 0.0
    try:
        for event in replicate.stream(model, input=inputs):
            # Each event renders to the next chunk of text
            chunk = str(event)
            if not chunk:
                continue
            current += chunk
            now = time.time()
            if now - last_emit >= 0.05:
                last_emit = now
                await emit_transcript_delta(
                    task_id, current, time_start, record_stop, t_submit
                )
    except Exception as e:
        console.print(f"Replicate 增量转录结果异常：{e}", style="bright_yellow")
        # Treat as failure; caller may retry without incremental result delivery.
        t_complete = time.time()
        return current, 503, t_submit, t_complete

    t_complete = time.time()
    return current, 200, t_submit, t_complete


async def _nonstream_run(
    audio_input,
    language: str,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
) -> Tuple[str, int, float, float]:
    import replicate

    model = _get_model()
    input_key = _get_input_key()
    try:
        audio_input.seek(0)
    except Exception:
        pass
    _log_send_info(model, input_key, audio_input, None)
    inputs = build_transcription_inputs(
        audio_input, language, prompt, temperature, extensions
    )

    t_submit = time.time()
    try:
        text = replicate.run(model, input=inputs)
        t_complete = time.time()
        # replicate.run may return a list/iterator or dict depending on model; normalize to str
        if isinstance(text, (list, tuple)):
            text = "".join(str(x) for x in text)
        elif not isinstance(text, str):
            text = str(text)
        return text, 200, t_submit, t_complete
    except Exception as e:
        t_complete = time.time()
        console.print(f"Replicate 转录异常：{e}", style="bright_yellow")
        return "", 503, t_submit, t_complete


async def transcribe_with_retries(
    payload_buf: io.BytesIO,
    payload_mime: str,
    language: str,
    enable_incremental_results: bool,
    task_id: str,
    time_start: float,
    record_stop: float,
    max_retries: int,
    base_delay: float,
    prompt: str | None = None,
    temperature: float | None = None,
    extensions: PreparedRequestExtensions | None = None,
) -> Tuple[str, int, float, float]:
    """Replicate retry wrapper. Tries incremental results first, then falls back with backoff."""
    _ensure_token()
    payload_bytes = _payload_bytes(payload_buf)

    text_result = ""
    status_code = 0
    t_submit = time.time()
    t_complete = t_submit

    transport_mode = _get_audio_transport_mode()
    if _replicate_debug():
        console.print(
            f"[Replicate Debug] Using transport mode: {transport_mode}", style="dim"
        )
    data_uri_cache: str | None = None

    def _build_audio_input():
        nonlocal data_uri_cache
        if transport_mode == "data_uri":
            if data_uri_cache is None:
                data_uri_cache = _make_audio_input_data_uri(payload_bytes, payload_mime)
            return data_uri_cache
        return _make_audio_input_file(payload_bytes, payload_mime)

    # Send audio directly to Replicate. Incremental result delivery is attempted once;
    # fall back to sync with retries.
    for attempt in range(max_retries):
        try:
            if enable_incremental_results and attempt == 0:
                incremental_input = _build_audio_input()
                (
                    text_result,
                    status_code,
                    t_submit,
                    t_complete,
                ) = await _incremental_results_run(
                    incremental_input,
                    language,
                    task_id,
                    time_start,
                    record_stop,
                    prompt,
                    temperature,
                    extensions,
                )
                if status_code == 200:
                    break
            # Non-incremental path or retry after incremental result delivery failure
            run_input = _build_audio_input()
            text_result, status_code, t_submit, t_complete = await _nonstream_run(
                run_input, language, prompt, temperature, extensions
            )
            if status_code == 200:
                break
        except Exception as e:
            t_complete = time.time()
            console.print(
                f"Replicate 转录异常（第 {attempt + 1}/{max_retries} 次）：{e}",
                style="bright_yellow",
            )

        if attempt + 1 >= max_retries:
            break
        delay = base_delay * (2**attempt) + random.uniform(0.0, 0.1)
        import asyncio

        await asyncio.sleep(delay)

    return text_result, status_code, t_submit, t_complete
