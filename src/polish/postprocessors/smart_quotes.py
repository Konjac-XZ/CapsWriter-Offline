from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.polish.postprocessors.contracts import PolishPostprocessContext
from src.polish.smart_quotes import normalize_zh_cn_smart_quotes


class SmartQuotesPostprocessor:
    name = "smart_quotes"

    def is_enabled(self, config: Mapping[str, Any]) -> bool:
        return bool(config.get("enabled", True))

    def process(self, text: str, context: PolishPostprocessContext) -> str:
        del context
        return normalize_zh_cn_smart_quotes(text)


SMART_QUOTES_POSTPROCESSOR = SmartQuotesPostprocessor()
