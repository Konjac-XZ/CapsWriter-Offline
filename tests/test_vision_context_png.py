from __future__ import annotations

import asyncio
import struct
import zlib

import pytest

from src.polish.providers.base import PolishCompletionResult
from src.polish.vision_context import (
    ActiveWindowCapture,
    _bitmap_to_png,
    VisionContextService,
)


def test_vision_service_owns_summary_and_only_stops_its_current_task(monkeypatch):
    from src.polish import vision_context

    first = vision_context.VisionContextService()
    second = vision_context.VisionContextService()
    first.payload = {"summary": "first"}
    monkeypatch.setattr(vision_context, "is_vision_context_enabled", lambda: True)
    assert first.recent_summary() == "first"
    assert second.recent_summary() is None

    async def exercise():
        monkeypatch.setattr(vision_context.platform, "system", lambda: "Windows")
        monkeypatch.setattr(first, "run", asyncio.Event().wait)
        old_task = first.start()
        assert old_task is not None and first.start() is old_task
        await first.stop(old_task)
        new_task = first.start()
        assert new_task is not None
        await first.stop(old_task)
        assert first.task is new_task
        assert second.task is None
        await first.stop(new_task)
        assert first.task is None

    asyncio.run(exercise())


def _png_payload(png: bytes) -> tuple[tuple[int, int], bytes]:
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    offset = 8
    dimensions: tuple[int, int] | None = None
    compressed = bytearray()
    while offset < len(png):
        length = struct.unpack(">I", png[offset : offset + 4])[0]
        kind = png[offset + 4 : offset + 8]
        payload = png[offset + 8 : offset + 8 + length]
        offset += 12 + length
        if kind == b"IHDR":
            dimensions = struct.unpack(">II", payload[:8])
        elif kind == b"IDAT":
            compressed.extend(payload)
        elif kind == b"IEND":
            break

    assert dimensions is not None
    return dimensions, zlib.decompress(bytes(compressed))


def test_bitmap_to_png_flips_bottom_up_bgra_to_top_down_rgba() -> None:
    # GetBitmapBits returns bottom-up BGRA rows. Each row here has four padding bytes.
    bitmap = bytes(
        [
            0,
            0,
            255,
            255,  # bottom-left: red
            0,
            255,
            0,
            255,  # bottom-right: green
            11,
            12,
            13,
            14,
            255,
            0,
            0,
            255,  # top-left: blue
            255,
            255,
            255,
            255,  # top-right: white
            21,
            22,
            23,
            24,
        ]
    )

    png = _bitmap_to_png(bitmap, width=2, height=2, bytes_per_line=12)

    assert png is not None
    dimensions, scanlines = _png_payload(png)
    assert dimensions == (2, 2)
    assert scanlines == bytes(
        [
            0,
            0,
            0,
            255,
            255,
            255,
            255,
            255,
            255,
            0,
            255,
            0,
            0,
            255,
            0,
            255,
            0,
            255,
        ]
    )


def test_bitmap_to_png_rejects_incomplete_bitmap() -> None:
    assert _bitmap_to_png(b"\0" * 7, width=2, height=1, bytes_per_line=8) is None


def test_vision_summary_uses_shared_litellm_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.vision_context as vision_context

    requests = []
    configs = []

    class FakeProvider:
        async def complete(self, request):
            requests.append(request)
            return PolishCompletionResult("视觉摘要", 200)

        async def close(self) -> None:
            return None

    async def fake_get_provider(config):
        configs.append(config)
        return FakeProvider()

    monkeypatch.setattr(vision_context, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(
        vision_context,
        "_cfg",
        lambda: {
            "prompt": "系统提示",
            "temperature": 0.1,
            "max_output_tokens": 512,
            "image_detail": "high",
            "litellm": {
                "request_options": {"extra_headers": {"X-Title": "CapsWriter"}}
            },
        },
    )
    capture = ActiveWindowCapture(
        hwnd=1,
        title="文档",
        class_name="Editor",
        process_id=2,
        process_name="editor.exe",
        width=100,
        height=80,
        image_bytes=b"png-data",
    )

    service = VisionContextService()
    result = asyncio.run(
        service.request_summary(
            capture,
            "https://example.test/v1",
            "test-key",
            "openai/gpt-4.1-mini",
            30.0,
        )
    )

    assert result == "视觉摘要"
    assert configs[0].name == "openai"
    assert configs[0].options == {
        "request_options": {"extra_headers": {"X-Title": "CapsWriter"}}
    }
    request = requests[0]
    assert request.model == "openai/gpt-4.1-mini"
    assert request.stream is False
    assert request.temperature == 0.1
    assert request.max_output_tokens == 512
    content = request.messages[-1]["content"]
    assert isinstance(content, list)
    assert content[-1]["image_url"]["detail"] == "high"


def test_vision_summary_records_only_safe_error_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.polish.vision_context as vision_context

    class FakeProvider:
        async def complete(self, _request):
            raise RuntimeError("Bearer sk-sensitive-value")

        async def close(self) -> None:
            return None

    async def fake_get_provider(_config):
        return FakeProvider()

    monkeypatch.setattr(vision_context, "get_polish_provider", fake_get_provider)
    monkeypatch.setattr(vision_context, "_cfg", lambda: {})
    capture = ActiveWindowCapture(
        hwnd=1,
        title="",
        class_name=None,
        process_id=None,
        process_name=None,
        width=1,
        height=1,
        image_bytes=b"png",
    )

    service = VisionContextService()
    result = asyncio.run(
        service.request_summary(
            capture,
            None,
            None,
            "openai/gpt-4.1-mini",
            1.0,
        )
    )

    assert result is None
    assert service.last_error == "RuntimeError"
