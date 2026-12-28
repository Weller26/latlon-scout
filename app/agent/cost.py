from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult


class RequestCost(BaseCallbackHandler):
    """Collect provider charges for the model calls in one agent turn."""

    def __init__(self, base_url: str | None) -> None:
        self.host = urlparse(base_url).hostname if isinstance(base_url, str) else None
        self.total = Decimal(0)
        self.currency = ""
        self.missing = False

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        usage = (response.llm_output or {}).get("token_usage") or {}
        if not isinstance(usage, dict):
            self.missing = True
            return

        if self.host == "polza.ai":
            value = usage.get("cost_rub")
            if value is None:
                value = usage.get("cost")
            currency = "₽"
        elif self.host == "openrouter.ai":
            value = usage.get("cost")
            currency = "USD"
        else:
            self.missing = True
            return

        try:
            amount = Decimal(str(value))
        except InvalidOperation:
            self.missing = True
            return
        if not amount.is_finite() or amount < 0:
            self.missing = True
            return
        self.total += amount
        self.currency = currency

    def label(self) -> str:
        if not self.currency:
            return "нет данных" if self.missing else "без вызовов модели"
        amount = format(self.total, ".8f").rstrip("0").rstrip(".")
        if self.total and amount == "0":
            amount = "< 0.00000001"
        suffix = " (неполная сумма)" if self.missing else ""
        return f"{amount} {self.currency}{suffix}"
