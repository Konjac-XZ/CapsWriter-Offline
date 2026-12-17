from __future__ import annotations

import asyncio
import base64
import binascii
import ctypes
import logging
import os
import platform
import re
import struct
import sys
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping
from typing import Any, cast

import yaml

from src.infra.file_change_signal import AsyncFileChangeSignal
from src.polish.providers import (
    PolishProviderConfig,
    get_polish_provider,
    provider_name_from_model,
)
from src.polish.providers.base import PolishCompletionRequest


_LOGGER = logging.getLogger("capswriter.polish.vision_context")

try:
    import win32con
    import win32gui
    import win32process
    import win32ui
except Exception:  # pragma: no cover - runtime environment specific
    win32con = None
    win32gui = None
    win32process = None
    win32ui = None


@dataclass(slots=True)
class ActiveWindowCapture:
    hwnd: int
    title: str
    class_name: str | None
    process_id: int | None
    process_name: str | None
    width: int
    height: int
    image_bytes: bytes
    mime_type: str = "image/png"


_vision_config_cache: dict[str, Any] = {}
_vision_config_mtime: float | None = None


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------


def _get_root_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


def _load_vision_config() -> dict:
    config_path = _get_root_dir() / "config" / "polish" / "vision.yaml"
    global _vision_config_cache, _vision_config_mtime

    try:
        mtime = config_path.stat().st_mtime
    except FileNotFoundError:
        _vision_config_cache = {}
        _vision_config_mtime = None
        _LOGGER.warning("视觉上下文配置文件未找到，功能默认关闭 path=%s", config_path)
        return {}
    except Exception:
        _vision_config_cache = {}
        _vision_config_mtime = None
        _LOGGER.exception(
            "视觉上下文配置文件状态读取失败，功能默认关闭 path=%s", config_path
        )
        return {}

    if _vision_config_mtime == mtime:
        return _vision_config_cache

    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        _vision_config_cache = {}
        _vision_config_mtime = mtime
        _LOGGER.warning("视觉上下文配置文件加载失败，功能默认关闭: %s", exc)
        return {}

    _vision_config_cache = data if isinstance(data, dict) else {}
    _vision_config_mtime = mtime
    return _vision_config_cache


def _cfg() -> dict:
    return _load_vision_config()


# ---------------------------------------------------------------------------
# Env helpers
# ---------------------------------------------------------------------------


def _get_env(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def is_vision_context_enabled() -> bool:
    return bool(_cfg().get("enabled", False))


def set_vision_context_enabled(enabled: bool) -> bool:
    path = _get_root_dir() / "config" / "polish" / "vision.yaml"
    try:
        original = path.read_text(encoding="utf-8")
    except OSError:
        return False
    replacement = "true" if enabled else "false"
    pattern = re.compile(
        r"^(?P<prefix>enabled\s*:\s*)(?P<value>true|false)(?P<suffix>\s*(#.*)?)$",
        re.IGNORECASE | re.MULTILINE,
    )
    updated, count = pattern.subn(
        lambda match: f"{match.group('prefix')}{replacement}{match.group('suffix')}",
        original,
        count=1,
    )
    if count != 1:
        return False
    try:
        path.write_text(updated, encoding="utf-8")
    except OSError:
        return False
    global _vision_config_mtime
    _vision_config_mtime = None
    return True


class VisionContextService:
    def __init__(self) -> None:
        self.task: asyncio.Task[None] | None = None
        self.payload: dict[str, Any] = {}
        self.last_error: str | None = None
        self._feature_state_logged = False
        self._missing_config_warned = False

    def start(self) -> asyncio.Task[None] | None:
        if self.task is not None and not self.task.done():
            return self.task
        if platform.system() != "Windows":
            _LOGGER.warning("视觉上下文当前平台不是 Windows，已跳过")
            return None

        loop = asyncio.get_running_loop()
        task = loop.create_task(self.run(), name="vision_context_loop")
        self.task = task
        return task

    async def stop(self, task: asyncio.Task | None) -> None:
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            if self.task is task:
                self.task = None

    def recent_summary(self) -> str | None:
        if not is_vision_context_enabled():
            return None

        payload = self.payload

        summary = str(payload.get("summary") or "").strip()
        if not summary:
            return None

        interval = max(10.0, float(_cfg().get("interval_seconds", 60.0)))
        ttl = max(
            interval * 2.0, float(_cfg().get("summary_ttl_seconds", interval * 2.0))
        )
        captured_tick = payload.get("captured_tick")
        if captured_tick is not None and time.monotonic() - captured_tick > ttl:
            return None

        max_chars = max(64, int(_cfg().get("summary_max_chars", 800)))
        if len(summary) > max_chars:
            summary = summary[: max_chars - 1].rstrip() + "…"

        meta: list[str] = []
        process_name = str(payload.get("process_name") or "").strip()
        title = str(payload.get("title") or "").strip()
        if process_name:
            meta.append(f"进程：{process_name}")
        if title:
            meta.append(f"窗口标题：{title}")

        if meta:
            return "\n".join(["；".join(meta), f"视觉摘要：{summary}"])
        return summary

    # ---------------------------------------------------------------------------
    # Background loop
    # ---------------------------------------------------------------------------

    async def run(self) -> None:
        if not self._feature_state_logged:
            if is_vision_context_enabled():
                _LOGGER.info("视觉上下文功能已启用")
            self._feature_state_logged = True

        change_signal = AsyncFileChangeSignal(
            asyncio.get_running_loop(),
            (_get_root_dir() / "config" / "polish" / "vision.yaml",),
        )
        try:
            change_signal.start()
            observing = True
        except Exception:
            observing = False
            _LOGGER.warning("视觉上下文配置通知不可用，已切换轮询", exc_info=True)

        try:
            while True:
                change_signal.clear()
                if not is_vision_context_enabled():
                    if observing:
                        await change_signal.wait(timeout=30.0)
                    else:
                        await asyncio.sleep(1.0)
                    continue

                interval_s = max(10.0, float(_cfg().get("interval_seconds", 60.0)))
                try:
                    await self.refresh()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    _LOGGER.exception("视觉上下文后台更新异常")
                await asyncio.sleep(interval_s)
        finally:
            change_signal.stop()

    async def refresh(self) -> None:
        cfg = _cfg()
        base_url = _get_env("LLM_VISION_BASE_URL")
        api_key = _get_env("LLM_VISION_API_KEY")
        model: str | None = cfg.get("model") or None
        timeout_s = float(cfg.get("timeout", 30.0))

        if not model or "/" not in model:
            if not self._missing_config_warned:
                missing = ["LiteLLM-native model (config/polish/vision.yaml)"]
                _LOGGER.warning(
                    "视觉上下文配置不完整，跳过视觉摘要 missing=%s", missing
                )
                self._missing_config_warned = True
            return

        self._missing_config_warned = False

        capture = await asyncio.to_thread(_capture_active_window)
        if capture is None:
            _LOGGER.debug("未能捕获当前活动窗口，保留上次视觉摘要")
            return

        _LOGGER.debug(
            "已捕获活动窗口 hwnd=%s size=%sx%s",
            capture.hwnd,
            capture.width,
            capture.height,
        )

        summary = await self.request_summary(
            capture, base_url, api_key, model, timeout_s
        )
        if not summary:
            return

        self.payload = {
            "captured_at": time.time(),
            "captured_tick": time.monotonic(),
            "summary": summary,
            "title": capture.title,
            "class_name": capture.class_name,
            "process_id": capture.process_id,
            "process_name": capture.process_name,
            "width": capture.width,
            "height": capture.height,
            "hwnd": capture.hwnd,
        }
        self.last_error = None
        _LOGGER.debug("视觉摘要已更新 length=%s", len(summary))

    async def request_summary(
        self,
        capture: ActiveWindowCapture,
        base_url: str | None,
        api_key: str | None,
        model: str,
        timeout_s: float,
    ) -> str | None:
        cfg = _cfg()
        prompt = str(cfg.get("prompt") or "").strip()
        detail = str(cfg.get("image_detail") or "auto").strip() or "auto"
        temperature = cfg.get("temperature")
        max_output_tokens = cfg.get("max_output_tokens")

        data_url = _to_data_url(capture.image_bytes, capture.mime_type)
        user_text = _build_capture_prompt(capture)
        messages: list[dict[str, Any]] = []
        if prompt:
            messages.append(
                {
                    "role": "system",
                    "content": prompt,
                }
            )
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": data_url,
                            "detail": detail,
                        },
                    },
                ],
            }
        )

        _LOGGER.debug(
            "发送视觉摘要请求 provider=%s model=%s image_bytes=%s",
            provider_name_from_model(model),
            model,
            len(capture.image_bytes),
        )

        raw_litellm_cfg = cfg.get("litellm", {})
        provider_options = (
            dict(raw_litellm_cfg) if isinstance(raw_litellm_cfg, Mapping) else {}
        )
        provider_options.pop("api_base", None)
        provider = None
        try:
            provider = await get_polish_provider(
                PolishProviderConfig(
                    name=provider_name_from_model(model),
                    api_key=api_key or "",
                    base_url=base_url or "",
                    timeout_s=timeout_s,
                    options=provider_options,
                )
            )
            result = await provider.complete(
                PolishCompletionRequest(
                    model=model,
                    messages=messages,
                    temperature=(
                        float(temperature) if temperature is not None else None
                    ),
                    max_output_tokens=(
                        int(max_output_tokens)
                        if max_output_tokens is not None
                        else None
                    ),
                    stream=False,
                )
            )
            summary = result.text
            if isinstance(summary, str) and summary.strip():
                return summary.strip()

            _LOGGER.warning("视觉摘要响应未提取到摘要")
            return None
        except Exception as exc:
            self.last_error = type(exc).__name__
            _LOGGER.warning(
                "视觉摘要请求异常 error_type=%s timeout_s=%s",
                type(exc).__name__,
                timeout_s,
            )
            return None
        finally:
            if provider is not None and not bool(
                provider_options.get("reuse_client", True)
            ):
                await provider.close()


_default_service = VisionContextService()


def get_vision_context_task() -> asyncio.Task[None] | None:
    return _default_service.task


def start_vision_context_service() -> asyncio.Task[None] | None:
    return _default_service.start()


async def stop_vision_context_service(task: asyncio.Task | None) -> None:
    await _default_service.stop(task)


def get_recent_vision_context_summary() -> str | None:
    return _default_service.recent_summary()


# ---------------------------------------------------------------------------
# Active-window capture
# ---------------------------------------------------------------------------


def _capture_active_window() -> ActiveWindowCapture | None:
    if platform.system() != "Windows":
        return None
    if not all((win32gui, win32ui, win32process, win32con)):
        return None
    gui = cast(Any, win32gui)
    process_api = cast(Any, win32process)

    try:
        hwnd = int(gui.GetForegroundWindow() or 0)
    except Exception:
        return None

    if not hwnd:
        return None

    try:
        if not gui.IsWindow(hwnd) or not gui.IsWindowVisible(hwnd):
            return None
        if gui.IsIconic(hwnd):
            return None
        left, top, right, bottom = gui.GetWindowRect(hwnd)
    except Exception:
        return None

    width = max(0, int(right - left))
    height = max(0, int(bottom - top))
    if width < 32 or height < 32:
        return None

    image_bytes = _capture_window_png(hwnd, width, height)
    if not image_bytes:
        return None

    process_id = None
    try:
        process_id = int(process_api.GetWindowThreadProcessId(hwnd)[1])
    except Exception:
        process_id = None

    return ActiveWindowCapture(
        hwnd=hwnd,
        title=_safe_window_title(hwnd),
        class_name=_safe_class_name(hwnd),
        process_id=process_id,
        process_name=_safe_process_name(process_id),
        width=width,
        height=height,
        image_bytes=image_bytes,
    )


def _safe_window_title(hwnd: int) -> str:
    try:
        return cast(Any, win32gui).GetWindowText(hwnd) or ""
    except Exception:
        return ""


def _safe_class_name(hwnd: int) -> str | None:
    try:
        class_name = cast(Any, win32gui).GetClassName(hwnd)
    except Exception:
        return None
    return class_name or None


def _safe_process_name(process_id: int | None) -> str | None:
    if not process_id:
        return None

    try:
        import psutil

        return psutil.Process(process_id).name()
    except Exception:
        return None


def _capture_window_png(hwnd: int, width: int, height: int) -> bytes | None:
    gui = cast(Any, win32gui)
    ui = cast(Any, win32ui)
    con = cast(Any, win32con)
    hwnd_dc = None
    src_dc = None
    mem_dc = None
    bitmap = None
    try:
        hwnd_dc = gui.GetWindowDC(hwnd)
        if not hwnd_dc:
            return None

        src_dc = ui.CreateDCFromHandle(hwnd_dc)
        mem_dc = src_dc.CreateCompatibleDC()
        bitmap = ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(src_dc, width, height)
        mem_dc.SelectObject(bitmap)

        render_full_content_flag = 0x00000002
        result = ctypes.windll.user32.PrintWindow(
            hwnd, mem_dc.GetSafeHdc(), render_full_content_flag
        )
        if result != 1:
            mem_dc.BitBlt((0, 0), (width, height), src_dc, (0, 0), con.SRCCOPY)

        bmp_info = bitmap.GetInfo()
        bmp_bytes = bitmap.GetBitmapBits(True)
        return _bitmap_to_png(
            bmp_bytes,
            int(bmp_info.get("bmWidth", width)),
            int(bmp_info.get("bmHeight", height)),
            int(bmp_info.get("bmWidthBytes", width * 4)),
        )
    except Exception:
        return None
    finally:
        try:
            if bitmap is not None:
                gui.DeleteObject(bitmap.GetHandle())
        except Exception:
            pass
        try:
            if mem_dc is not None:
                mem_dc.DeleteDC()
        except Exception:
            pass
        try:
            if src_dc is not None:
                src_dc.DeleteDC()
        except Exception:
            pass
        try:
            if hwnd_dc is not None:
                gui.ReleaseDC(hwnd, hwnd_dc)
        except Exception:
            pass


def _bitmap_to_png(
    bitmap_bytes: bytes, width: int, height: int, bytes_per_line: int
) -> bytes | None:
    if (
        not bitmap_bytes
        or width <= 0
        or height <= 0
        or bytes_per_line < width * 4
        or len(bitmap_bytes) < bytes_per_line * height
    ):
        return None

    scanlines = bytearray()
    for source_row in range(height - 1, -1, -1):
        offset = source_row * bytes_per_line
        bgra = bitmap_bytes[offset : offset + width * 4]
        rgba = bytearray(width * 4)
        rgba[0::4] = bgra[2::4]
        rgba[1::4] = bgra[1::4]
        rgba[2::4] = bgra[0::4]
        rgba[3::4] = bgra[3::4]
        scanlines.append(0)  # PNG filter type: None
        scanlines.extend(rgba)

    def chunk(kind: bytes, payload: bytes) -> bytes:
        checksum = binascii.crc32(kind + payload) & 0xFFFFFFFF
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", checksum)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(scanlines)))
        + chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# Prompt helpers
# ---------------------------------------------------------------------------


def _to_data_url(image_bytes: bytes, mime_type: str) -> str:
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _build_capture_prompt(capture: ActiveWindowCapture) -> str:
    lines = [
        "请根据这张当前活动窗口截图，总结用户此刻正在进行的工作。",
        "重点关注：当前软件/页面类型、正在编辑或查看的内容、明显的任务意图、可见关键词。",
        "避免臆测不可见内容；若看不清，请明确说明。输出简洁中文摘要。",
        f"窗口标题：{capture.title or '未知'}",
        f"窗口类名：{capture.class_name or '未知'}",
        f"进程名：{capture.process_name or '未知'}",
        f"窗口尺寸：{capture.width}x{capture.height}",
    ]
    return "\n".join(lines)
