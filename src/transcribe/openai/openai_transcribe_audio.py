import io
import logging
import os
import time
import wave
import shutil
from asyncio.subprocess import PIPE
import asyncio.subprocess as asp
import asyncio
from collections.abc import AsyncIterator
import subprocess as sp

import numpy as np
from src.audio.media_process import communicate_media
from src.audio.pcm import upload_chunks
from src.audio.pcm_store import PcmStore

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


_CHUNK_FRAMES = 65536


def _encode_wav(audio: np.ndarray, channels: int, sr: int) -> io.BytesIO:
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.setnframes(len(audio))
        for offset in range(0, len(audio), _CHUNK_FRAMES):
            chunk = np.clip(audio[offset : offset + _CHUNK_FRAMES], -1.0, 1.0)
            np.nan_to_num(chunk, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
            wf.writeframesraw((chunk * 32767).astype("<i2").tobytes())
    wav_buf.seek(0)
    return wav_buf


def _sanitized_f32_bytes(audio: np.ndarray) -> bytes:
    """Return bounded float32 bytes without modifying the captured recording."""
    bounded = np.clip(audio, -1.0, 1.0)
    np.nan_to_num(bounded, copy=False, nan=0.0, posinf=1.0, neginf=-1.0)
    return bounded.astype(np.float32, copy=False).tobytes()


async def _pcm_chunks(audio: np.ndarray) -> AsyncIterator[bytes]:
    for offset in range(0, len(audio), _CHUNK_FRAMES):
        yield await asyncio.to_thread(
            _sanitized_f32_bytes, audio[offset : offset + _CHUNK_FRAMES]
        )


async def _run_encoder(args: list[str], audio: bytes | np.ndarray) -> tuple[int, bytes]:
    flags = sp.CREATE_NO_WINDOW if hasattr(sp, "CREATE_NO_WINDOW") else 0
    proc = await asp.create_subprocess_exec(
        *args, stdin=PIPE, stdout=PIPE, stderr=PIPE, creationflags=flags
    )
    stdout, _ = await communicate_media(
        proc, audio if isinstance(audio, bytes) else _pcm_chunks(audio)
    )
    return proc.returncode or 0, stdout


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
            returncode, stdout = await _run_encoder(args, audio_concat)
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
        except TimeoutError:
            _LOGGER.warning("FFmpeg MP3 编码超时，回退本地 WAV")
            prefer_ffmpeg = False
        except Exception:
            _LOGGER.debug("FFmpeg MP3 编码失败", exc_info=True)

    # Try WAV via ffmpeg if preferred and available
    if ffmpeg is not None and prefer_ffmpeg and _prefer_ffmpeg_for_wav():
        try:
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
            returncode, stdout = await _run_encoder(args, audio_concat)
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
            _LOGGER.warning("FFmpeg WAV 编码失败，回退本地 WAV", exc_info=True)

    # Final fallback: write WAV in Python using s16le; do safe clipping and keep given SR/channels
    wav_buf = await asyncio.to_thread(_encode_wav, audio_concat, in_channels, actual_sr)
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

    # The Python fallback uses the same filter across all blocks. Avoid a
    # second full recording for the downmix and a third for the resampler.
    downmix = _force_mono() and audio_concat.shape[1] > 1
    target_sr = _get_target_sample_rate()
    if target_sr not in (48000, 44100, 32000, 24000, 16000):
        target_sr = 48000
    if not downmix and target_sr == 48000:
        return audio_concat, target_sr
    channels = 1 if downmix else audio_concat.shape[1]
    blocks = upload_chunks(audio_concat, target_sr, downmix)
    return PcmStore.assemble(blocks, channels), target_sr


# Public helpers for orchestrator/debug
def get_mp3_bitrate() -> str:
    return _mp3_bitrate()
