from __future__ import annotations

from collections.abc import Mapping
from threading import Lock
from typing import Any
from urllib.parse import unquote

from app.web.access import ByokCredentials

COOKIE_API_KEY = "latlon_byok_api_key"
COOKIE_BASE_URL = "latlon_byok_base_url"
COOKIE_MODEL = "latlon_byok_model"
COOKIE_TWO_GIS_API_KEY = "latlon_byok_2gis_api_key"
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
    if (!data || !data.id || !data.action || !data.names) return;

    const seen = (window.__latlonSeenCookieActions ||= {});
    if (seen[data.id]) {
        return;
    }
    seen[data.id] = true;

    const maxAge = Number(data.max_age_s || 0);
    const values = data.values || {};
    if (data.action === "set") {
        for (const [key, cookieName] of Object.entries(data.names)) {
            writeCookie(cookieName, values[key] || "", maxAge);
        }
        setTriggerValue("done", { id: data.id, action: "set" });
    } else if (data.action === "clear") {
        for (const cookieName of Object.values(data.names)) {
            writeCookie(cookieName, "", 0);
        }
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


def read_saved_two_gis_key(cookies: Mapping[str, str] | None) -> str:
    """Read and URL-decode a saved 2GIS API key from request cookies."""
    if not cookies:
        return ""
    return _decode_cookie(cookies.get(COOKIE_TWO_GIS_API_KEY))


def sync_credentials_cookies(
    action: dict[str, Any] | None,
    *,
    key: str = "byok_cookie_sync",
) -> dict[str, Any] | None:
    """Execute a pending browser cookie write or clear action via Streamlit."""
    return _sync_cookies(
        action,
        names={
            "api_key": COOKIE_API_KEY,
            "base_url": COOKIE_BASE_URL,
            "model": COOKIE_MODEL,
        },
        key=key,
    )


def sync_two_gis_cookie(
    action: dict[str, Any] | None,
    *,
    key: str = "two_gis_cookie_sync",
) -> dict[str, Any] | None:
    """Execute a pending browser cookie write or clear action for the 2GIS key."""
    return _sync_cookies(
        action,
        names={"two_gis_api_key": COOKIE_TWO_GIS_API_KEY},
        key=key,
    )


def _sync_cookies(
    action: dict[str, Any] | None,
    *,
    names: dict[str, str],
    key: str,
) -> dict[str, Any] | None:
    if action is None:
        return None
    component = _get_cookie_component()
    payload = {
        **action,
        "max_age_s": COOKIE_MAX_AGE_S,
        "names": names,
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
