from __future__ import annotations

from collections.abc import Mapping
from threading import Lock
from typing import Any
from urllib.parse import unquote

from app.web.access import ByokCredentials

COOKIE_API_KEY = "latlon_byok_api_key"
COOKIE_BASE_URL = "latlon_byok_base_url"
COOKIE_MODEL = "latlon_byok_model"
COOKIE_MAX_AGE_S = 30 * 24 * 60 * 60

_COMPONENT_LOCK = Lock()
_COMPONENT: Any = None

_COOKIE_JS = """
function writeCookie(name, value, maxAgeSeconds) {
    const secure = window.location.protocol === "https:" ? "; Secure" : "";
    const encoded = encodeURIComponent(value || "");
    document.cookie = `${name}=${encoded}; path=/; max-age=${maxAgeSeconds}; SameSite=Lax${secure}`;
}

export default function(component) {
    const { data, setTriggerValue } = component;
    if (!data || !data.id || !data.action) return;

    if (window.__latlonLastCookieActionId === data.id) {
        return;
    }
    window.__latlonLastCookieActionId = data.id;

    const maxAge = Number(data.max_age_s || 0);
    if (data.action === "set") {
        writeCookie(data.names.api_key, data.values.api_key || "", maxAge);
        writeCookie(data.names.base_url, data.values.base_url || "", maxAge);
        writeCookie(data.names.model, data.values.model || "", maxAge);
        setTriggerValue("done", { id: data.id, action: "set" });
    } else if (data.action === "clear") {
        writeCookie(data.names.api_key, "", 0);
        writeCookie(data.names.base_url, "", 0);
        writeCookie(data.names.model, "", 0);
        setTriggerValue("done", { id: data.id, action: "clear" });
    }
}
"""


def read_saved_credentials(cookies: Mapping[str, str] | None) -> ByokCredentials:
    """Read and URL-decode saved BYOK credentials from request cookies."""
    if not cookies:
        return ByokCredentials(api_key="", model="", base_url=None)
    api_key = _decode_cookie(cookies.get(COOKIE_API_KEY))
    model = _decode_cookie(cookies.get(COOKIE_MODEL))
    base_url = _decode_cookie(cookies.get(COOKIE_BASE_URL)) or None
    return ByokCredentials(api_key=api_key, model=model, base_url=base_url)


def sync_credentials_cookies(
    action: dict[str, Any] | None,
    *,
    key: str = "byok_cookie_sync",
) -> dict[str, Any] | None:
    """Execute a pending browser cookie write or clear action via Streamlit."""
    if action is None:
        return None
    component = _get_cookie_component()
    payload = {
        **action,
        "max_age_s": COOKIE_MAX_AGE_S,
        "names": {
            "api_key": COOKIE_API_KEY,
            "base_url": COOKIE_BASE_URL,
            "model": COOKIE_MODEL,
        },
    }
    result = component(key=key, data=payload, on_done_change=lambda: None)
    done = getattr(result, "done", None)
    return done if isinstance(done, dict) else None


def _get_cookie_component() -> Any:
    global _COMPONENT
    if _COMPONENT is not None:
        return _COMPONENT
    with _COMPONENT_LOCK:
        if _COMPONENT is None:
            import streamlit as st

            _COMPONENT = st.components.v2.component(
                "latlon_scout_cookie_sync",
                js=_COOKIE_JS,
            )
    return _COMPONENT


def _decode_cookie(raw: str | None) -> str:
    if not raw:
        return ""
    return unquote(raw).strip()
