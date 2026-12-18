from __future__ import annotations

from threading import Lock
from typing import Any

from app.location.device import (
    BROWSER_GEO_CSS,
    BROWSER_GEO_HTML,
    BROWSER_GEO_JS,
    GeolocationResult,
)
from app.location.ip_lookup import resolve_user_location

_COMPONENT_LOCK = Lock()
_COMPONENT: Any = None


def _get_browser_component() -> Any:
    global _COMPONENT
    if _COMPONENT is not None:
        return _COMPONENT
    with _COMPONENT_LOCK:
        if _COMPONENT is None:
            import streamlit as st

            _COMPONENT = st.components.v2.component(
                "latlon_scout_device_geolocation",
                html=BROWSER_GEO_HTML,
                css=BROWSER_GEO_CSS,
                js=BROWSER_GEO_JS,
            )
    return _COMPONENT


def request_device_location(
    *,
    key: str = "device_geolocation",
    client_ip: str | None = None,
    allow_ip_fallback: bool = True,
) -> GeolocationResult | None:
    """Obtain device location via browser Geolocation API with IP fallback."""
    component = _get_browser_component()
    result = component(key=key, on_location_change=lambda: None)
    payload = getattr(result, "location", None)
    return resolve_user_location(
        payload,
        client_ip=client_ip,
        allow_ip_fallback=allow_ip_fallback,
    )
