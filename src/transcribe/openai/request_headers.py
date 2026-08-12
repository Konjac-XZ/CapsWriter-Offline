from __future__ import annotations

from src.provider.provider_settings import get_str as ps_get_str


def _bearer(value: str) -> str:
    normalized = value.strip()
    if normalized.lower().startswith("bearer "):
        return normalized
    return f"Bearer {normalized}"


def get_openai_gateway_headers() -> dict[str, str]:
    """Return optional headers used by OpenAI-compatible gateway routes."""
    headers: dict[str, str] = {}

    cloudflare_token = ps_get_str("cf_aig_authorization", default=None)
    if cloudflare_token:
        headers["cf-aig-authorization"] = _bearer(cloudflare_token)

    gateway_id = ps_get_str("cf_aig_gateway_id", default=None)
    if gateway_id:
        headers["cf-aig-gateway-id"] = gateway_id

    openai_beta = ps_get_str("openai_beta", default=None)
    if openai_beta:
        headers["OpenAI-Beta"] = openai_beta

    return headers
