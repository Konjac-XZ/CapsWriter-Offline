"""Built-in provider-specific projections for semantic ASR requests."""

from src.transcribe.provider_profiles.alibaba import ALIBABA_PROFILES
from src.transcribe.provider_profiles.bytedance import BYTEDANCE_PROFILES
from src.transcribe.provider_profiles.gemini import GEMINI_PROFILES
from src.transcribe.provider_profiles.openai_family import OPENAI_FAMILY_PROFILES
from src.transcribe.provider_profiles.oaipro import OAIPRO_PROFILES
from src.transcribe.provider_profiles.openrouter import OPENROUTER_PROFILES
from src.transcribe.provider_profiles.soniox import SONIOX_PROFILES
from src.transcribe.provider_profiles.tencent import TENCENT_PROFILES
from src.transcribe.provider_profiles.xiaomi import XIAOMI_PROFILES

BUILTIN_BACKEND_PROFILES = {
    **ALIBABA_PROFILES,
    **BYTEDANCE_PROFILES,
    **GEMINI_PROFILES,
    **OPENAI_FAMILY_PROFILES,
    **OAIPRO_PROFILES,
    **OPENROUTER_PROFILES,
    **SONIOX_PROFILES,
    **TENCENT_PROFILES,
    **XIAOMI_PROFILES,
}

__all__ = ["BUILTIN_BACKEND_PROFILES"]
