from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

DEFAULT_BYOK_BASE_URL = "https://polza.ai/api/v1"
BYOK_BASE_URLS: dict[str, str] = {
    "Polza.ai": DEFAULT_BYOK_BASE_URL,
    "OpenRouter": "https://openrouter.ai/api/v1",
    "OpenAI": "https://api.openai.com/v1",
}


@dataclass(frozen=True)
class ByokCredentials:
    """User-supplied model credentials for BYOK mode."""

    api_key: str
    model: str
    base_url: str | None = None


@dataclass(frozen=True)
class ResolvedModelConfig:
    """Resolved model settings ready to instantiate a chat model."""

    model: str
    api_key: str
    base_url: str


def validate_base_url(base_url: str | None) -> str:
    """Validate that the BYOK base URL is an allowed HTTPS endpoint."""
    raw = (base_url or "").strip() or DEFAULT_BYOK_BASE_URL
    normalized = _validate_https_url(raw)
    if normalized not in set(BYOK_BASE_URLS.values()):
        raise ValueError("Selected LLM Base URL is not in the allowed list.")
    return normalized


def _validate_https_url(raw: str) -> str:
    parsed = urlparse(raw)
    if parsed.scheme != "https":
        raise ValueError("LLM Base URL must use HTTPS.")
    if parsed.username or parsed.password:
        raise ValueError("LLM Base URL must not contain credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("LLM Base URL must not contain query or fragment.")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("LLM Base URL must include a hostname.")
    _reject_non_global_ip_literal(hostname)
    port = parsed.port
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and port != 443:
        netloc = f"{netloc}:{port}"
    path = parsed.path.rstrip("/")
    return f"https://{netloc}{path}"


def _reject_non_global_ip_literal(hostname: str) -> None:
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return
    if not ip.is_global:
        raise ValueError("LLM Base URL must not target a private or local IP.")


def resolve_model_config(byok: ByokCredentials | None) -> ResolvedModelConfig:
    """Validate and resolve user-supplied BYOK model configuration."""
    if byok is None:
        raise ValueError("BYOK model settings are required.")
    api_key = byok.api_key.strip()
    model = byok.model.strip()
    if not api_key:
        raise ValueError("API key is required for BYOK mode.")
    if not model:
        raise ValueError("Model name is required for BYOK mode.")
    base_url = validate_base_url(byok.base_url)
    return ResolvedModelConfig(
        model=model,
        api_key=api_key,
        base_url=base_url,
    )


def build_chat_model(config: ResolvedModelConfig) -> BaseChatModel:
    """Instantiate an OpenAI-compatible chat model from resolved config."""
    from langchain_openai import ChatOpenAI

    validated_url = validate_base_url(config.base_url)
    return ChatOpenAI(
        model=config.model,
        api_key=config.api_key,
        base_url=validated_url,
        timeout=30.0,
        max_retries=0,
    )
