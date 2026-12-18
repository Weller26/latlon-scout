from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

DEFAULT_BYOK_BASE_URL = "https://polza.ai/api/v1"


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
    base_url: str | None


def resolve_model_config(byok: ByokCredentials | None) -> ResolvedModelConfig:
    """Validate and resolve user-supplied BYOK model configuration."""
    if byok is None:
        raise ValueError("BYOK model settings are required.")
    api_key = byok.api_key.strip()
    model = byok.model.strip()
    base_url = byok.base_url.strip() if byok.base_url else None
    if not api_key:
        raise ValueError("API key is required for BYOK mode.")
    if not model:
        raise ValueError("Model name is required for BYOK mode.")
    return ResolvedModelConfig(
        model=model,
        api_key=api_key,
        base_url=base_url or None,
    )


def build_chat_model(config: ResolvedModelConfig) -> BaseChatModel:
    """Instantiate an OpenAI-compatible chat model from resolved config."""
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url,
        timeout=30.0,
        max_retries=0,
    )
