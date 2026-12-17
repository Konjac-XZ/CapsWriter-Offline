import io
import logging
import os
import time
import wave
import shutil
from asyncio.subprocess import PIPE
import asyncio.subprocess as asp
import asyncio
import subprocess as sp

import numpy as np
from src.audio.pcm import resample_audio

from src.provider.provider_settings import get_int as ps_get_int


_LOGGER = logging.getLogger("capswriter.transcribe.openai.audio")


_DEFAULT_SAMPLE_RATE: dict[str, int] = {
    "openai": 44100,
    "replicate": 44100,
    "elevenlabs": 44100,
    "qwen_audio_legacy": 44100,
    "alibabacloud": 44100,
    "qwen_audio": 44100,
    "soniox": 44100,
    "openrouter": 44100,
    "xiaomi": 44100,
    # Keep Gemini distinct so users can opt into a different rate without affecting others
    "gemini": 16000,
}


def _canonical_provider_type(provider: str | None) -> str:
    p = (provider or "openai").strip().lower()
    if p in ("gemini", "google-gemini", "google"):
        return "gemini"
    if p in ("soniox-rest", "soniox_http"):
        return "soniox"
    if p in ("open-router",):
        return "openrouter"
    if p in ("mimo", "xiaomi-mimo"):
        return "xiaomi"
    if p in ("qwen-audio", "qwen-audio-3", "qwen_audio", "alibaba_qwen_audio_3"):
        return "qwen_audio"
    if p == "qwen-audio-legacy":
        return "qwen_audio_legacy"
    return p or "openai"


def _get_active_provider_type() -> str:
    try:
        from src.provider.provider_settings import get_resolved_model

        resolved = get_resolved_model()
        if resolved is not None:
            return _canonical_provider_type(resolved.adapter_type)
    except Exception:
        pass
    try:
        from src.provider.provider_config import (
            provider_manager,
        )  # local import to avoid cycles

        ptype = provider_manager.get_active_provider_type()
        if ptype:
            return _canonical_provider_type(ptype)
    except Exception:
        pass

    env_provider = os.getenv("TRANSCRIBE_PROVIDER", "openai")
    return _canonical_provider_type(env_provider)


def _get_target_sample_rate() -> int:
    provider_type = _get_active_provider_type()
    env_names = {
        "openai": ("OPENAI_TRANSCRIBE_SAMPLE_RATE", "TRANSCRIBE_SAMPLE_RATE"),
        "replicate": ("REPLICATE_TRANSCRIBE_SAMPLE_RATE", "TRANSCRIBE_SAMPLE_RATE"),
        "elevenlabs": ("ELEVENLABS_TRANSCRIBE_SAMPLE_RATE", "TRANSCRIBE_SAMPLE_RATE"),
        "qwen_audio_legacy": (
            "DASHSCOPE_TRANSCRIBE_SAMPLE_RATE",
            "TRANSCRIBE_SAMPLE_RATE",
        ),
        "alibabacloud": (
            "ALIBABACLOUD_TRANSCRIBE_SAMPLE_RATE",
            "TRANSCRIBE_SAMPLE_RATE",
        ),
        "qwen_audio": (
            "QWEN_AUDIO_3_TRANSCRIBE_SAMPLE_RATE",
            "TRANSCRIBE_SAMPLE_RATE",
        ),
        "soniox": ("SONIOX_TRANSCRIBE_SAMPLE_RATE", "TRANSCRIBE_SAMPLE_RATE"),
        "gemini": ("GEMINI_TRANSCRIBE_SAMPLE_RATE", "TRANSCRIBE_SAMPLE_RATE"),
        "openrouter": ("OPENROUTER_TRANSCRIBE_SAMPLE_RATE", "TRANSCRIBE_SAMPLE_RATE"),
        "xiaomi": ("XIAOMI_TRANSCRIBE_SAMPLE_RATE", "TRANSCRIBE_SAMPLE_RATE"),
    }.get(provider_type, ("TRANSCRIBE_SAMPLE_RATE",))

    default_sr = _DEFAULT_SAMPLE_RATE.get(provider_type, 44100)

    try:
        sr = ps_get_int("sample_rate", env=env_names, default=default_sr)
        resolved = int(sr) if sr else default_sr
        if os.getenv("CAPSWRITER_DEBUG_SAMPLE_RATE"):
            # Lightweight diagnostic to confirm provider-aware sample-rate selection is active
            _LOGGER.debug(
                "sample rate resolved provider_type=%s env=%s default=%s resolved=%s",
                provider_type,
                env_names,
                default_sr,
                resolved,
            )
        return resolved
    except Exception:
        return default_sr


def _force_mono() -> bool:
    return os.getenv("OPENAI_TRANSCRIBE_MONO", "1").strip() not in (
        "0",
        "false",
        "False",
    )


def _use_mp3_upload() -> bool:
    # 默认开启 MP3（若系统存在 ffmpeg），可通过环境变量关闭
    if shutil.which("ffmpeg") is None:
        return False
    return os.getenv("OPENAI_TRANSCRIBE_USE_MP3", "1").strip() not in (
        "0",
        "false",
        "False",
    )


def _mp3_bitrate() -> str:
    return os.getenv("OPENAI_TRANSCRIBE_MP3_BITRATE", "64k")


def _ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def _ffmpeg_processing_enabled() -> bool:
    # Whether to let ffmpeg handle resampling and mono fold-down when available
    return os.getenv("OPENAI_TRANSCRIBE_FFMPEG_PROCESS", "1").strip() not in (
        "0",
        "false",
        "False",
    )


def _prefer_ffmpeg_for_wav() -> bool:
    # If true, use ffmpeg for WAV generation too (for better resample/mix); fallback to Python WAV if ffmpeg fails
    return os.getenv("OPENAI_TRANSCRIBE_FFMPEG_WAV", "1").strip() not in (
        "0",
        "false",
        "False",
    )


def _build_wav_buf_from_pcm(pcm: bytes, channels: int, sr: int) -> io.BytesIO:
    """Encode raw PCM (s16le) bytes into a WAV buffer and return a seeked BytesIO."""
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    wav_buf.seek(0)
    return wav_buf


def _sanitized_f32_bytes(audio: np.ndarray) -> bytes:
    """Return bounded float32 bytes without modifying the captured recording."""
    bounded = np.clip(audio, -1.0, 1.0)
    np.nan_to_num(bounded, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    return bounded.astype(np.float32, copy=False).tobytes()


async def _run_encoder(args: list[str], audio: bytes) -> tuple[int, bytes]:
    flags = sp.CREATE_NO_WINDOW if hasattr(sp, "CREATE_NO_WINDOW") else 0
    proc = await asp.create_subprocess_exec(
        *args, stdin=PIPE, stdout=PIPE, stderr=PIPE, creationflags=flags
    )
    communication = asyncio.create_task(proc.communicate(input=audio))
    try:
        stdout, _ = await asyncio.shield(communication)
        return proc.returncode or 0, stdout
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.shield(communication)
        except (Exception, asyncio.CancelledError):
            pass
        await proc.wait()
        raise


async def make_audio_payload(
    audio_concat: np.ndarray, actual_sr: int
) -> tuple[io.BytesIO, str, float, int, int]:
    """Create upload payload from float32 audio [-1,1].

    Prefers ffmpeg with float32 input for resample + mono fold-down and encoding (MP3 or WAV).
    Falls back to Python WAV writer with safe clipping.

    Returns (buffer, mime, elapsed_ms, payload_sample_rate, payload_channels).
    """
    t_start = time.monotonic()
    in_channels = int(audio_concat.shape[1]) if audio_concat.ndim == 2 else 1

    ffmpeg = _ffmpeg_path()
    target_sr = _get_target_sample_rate()
    want_mono = _force_mono()
    out_channels = 1 if want_mono else in_channels

    # If we can, let ffmpeg do both resampling and fold-down from float32
    prefer_ffmpeg = ffmpeg is not None and _ffmpeg_processing_enabled()

    if _use_mp3_upload() and ffmpeg is not None:
        try:
            # Keep the captured recording immutable: retry WAV encoding runs in
            # a worker at the same time as this upload encoding.
            f32 = _sanitized_f32_bytes(audio_concat)
            args = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "f32le",
                "-ar",
                str(actual_sr),
                "-ac",
                str(in_channels),
                "-i",
                "pipe:0",
                "-vn",
                "-ac",
                str(out_channels),
                "-ar",
                str(target_sr),
                "-c:a",
                "libmp3lame",
                "-b:a",
                _mp3_bitrate(),
                "-f",
                "mp3",
                "pipe:1",
            ]
            returncode, stdout = await _run_encoder(args, f32)
            if returncode == 0 and stdout:
                elapsed = (time.monotonic() - t_start) * 1000.0
                return (
                    io.BytesIO(stdout),
                    "audio/mpeg",
                    elapsed,
                    int(target_sr),
                    int(out_channels),
                )
            # fallthrough if encoder fails
        except Exception:
            pass

    # Try WAV via ffmpeg if preferred and available
    if ffmpeg is not None and prefer_ffmpeg and _prefer_ffmpeg_for_wav():
        try:
            f32 = _sanitized_f32_bytes(audio_concat)
            args = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "f32le",
                "-ar",
                str(actual_sr),
                "-ac",
                str(in_channels),
                "-i",
                "pipe:0",
                "-vn",
                "-ac",
                str(out_channels),
                "-ar",
                str(target_sr),
                "-c:a",
                "pcm_s16le",
                "-f",
                "wav",
                "pipe:1",
            ]
            returncode, stdout = await _run_encoder(args, f32)
            if returncode == 0 and stdout:
                elapsed = (time.monotonic() - t_start) * 1000.0
                return (
                    io.BytesIO(stdout),
                    "audio/wav",
                    elapsed,
                    int(target_sr),
                    int(out_channels),
                )
        except Exception:
            pass

    # Final fallback: write WAV in Python using s16le; do safe clipping and keep given SR/channels
    f32_clamped = np.clip(audio_concat, -1.0, 1.0)
    np.nan_to_num(f32_clamped, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    pcm = (f32_clamped * (2**15 - 1)).astype(np.int16).tobytes()
    wav_buf = _build_wav_buf_from_pcm(pcm, in_channels, actual_sr)
    elapsed = (time.monotonic() - t_start) * 1000.0
    return wav_buf, "audio/wav", elapsed, int(actual_sr), int(in_channels)


def preprocess_audio(audio_concat: np.ndarray) -> tuple[np.ndarray, int]:
    """Apply optional mono downmix and downsampling.

    Returns processed audio and the actual sample rate used.
    """
    if audio_concat.ndim == 1:
        audio_concat = audio_concat.reshape(-1, 1)

    # If we'll let ffmpeg handle resampling and mono, avoid altering the signal here
    if _ffmpeg_path() is not None and _ffmpeg_processing_enabled():
        return audio_concat, 48000

    # Otherwise: light-weight safe processing in Python
    # Optional mono fold-down by average (utility-grade)
    if _force_mono() and audio_concat.shape[1] > 1:
        audio_concat = audio_concat.mean(axis=1, keepdims=True)

    # Use the same filtered converter even when FFmpeg processing is disabled.
    target_sr = _get_target_sample_rate()
    if target_sr not in (48000, 44100, 32000, 24000, 16000):
        target_sr = 48000
    return resample_audio(audio_concat, 48000, target_sr), target_sr


# Public helpers for orchestrator/debug
def get_mp3_bitrate() -> str:
    return _mp3_bitrate()
