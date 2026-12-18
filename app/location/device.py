from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.geodata import Location

BROWSER_GEO_HTML = """
<div class="geo-wrap">
    <button type="button" class="geo-btn" data-geo-btn>
        📍 Определить мою геопозицию
    </button>
</div>
"""

BROWSER_GEO_CSS = """
.geo-wrap {
    width: 100%;
    margin: 0.25rem 0 0.5rem 0;
}
.geo-btn {
    width: 100%;
    padding: 0.45rem 0.75rem;
    border-radius: 0.5rem;
    border: 1px solid rgba(128, 128, 128, 0.35);
    background: var(--st-secondary-background-color, #f0f2f6);
    color: var(--st-text-color, inherit);
    font-family: var(--st-font, inherit);
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    transition: border-color 0.15s ease, opacity 0.15s ease;
}
.geo-btn:hover:not(:disabled) {
    border-color: var(--st-primary-color, #ff4b4b);
}
.geo-btn:disabled {
    opacity: 0.65;
    cursor: wait;
}
"""

BROWSER_GEO_JS = """
export default function(component) {
    const { setTriggerValue, parentElement } = component;
    const button = parentElement.querySelector('[data-geo-btn]');
    if (!button) return;

    const defaultLabel = button.textContent.trim();
    button.onclick = () => {
        if (!navigator.geolocation) {
            setTriggerValue('location', { error: 'unsupported' });
            return;
        }
        button.disabled = true;
        button.textContent = 'Определяю геопозицию...';

        navigator.geolocation.getCurrentPosition(
            (position) => {
                button.disabled = false;
                button.textContent = defaultLabel;
                setTriggerValue('location', {
                    latitude: position.coords.latitude,
                    longitude: position.coords.longitude,
                    accuracy: Number.isFinite(position.coords.accuracy)
                        ? Math.round(position.coords.accuracy)
                        : null,
                });
            },
            (err) => {
                button.disabled = false;
                button.textContent = defaultLabel;
                const codeMap = {
                    1: 'permission_denied',
                    2: 'position_unavailable',
                    3: 'timeout',
                };
                setTriggerValue('location', {
                    error: codeMap[err.code] || 'unknown_error',
                });
            },
            {
                enableHighAccuracy: true,
                timeout: 10000,
                maximumAge: 60000,
            }
        );
    };
}
"""


class LocationSource(StrEnum):
    """Source used to resolve the user's current coordinates."""

    BROWSER = "browser"
    IP = "ip"


@dataclass(frozen=True)
class DeviceLocation:
    """Resolved coordinates and metadata for the user's device."""

    latitude: float
    longitude: float
    source: LocationSource
    accuracy_m: int | None = None
    city: str | None = None
    country: str | None = None

    def to_location(self) -> Location:
        """Convert to the core geodata Location model."""
        return Location(latitude=self.latitude, longitude=self.longitude)


@dataclass(frozen=True)
class GeolocationResult:
    """Outcome of a user geolocation attempt."""

    location: DeviceLocation | None = None
    error_code: str | None = None
    fallback_from_error: str | None = None


def parse_browser_geolocation(payload: Any) -> GeolocationResult | None:
    """Validate and normalize raw geolocation data returned by the browser."""
    if payload is None or not isinstance(payload, dict):
        return None
    if payload.get("error"):
        return GeolocationResult(error_code=str(payload["error"]))

    lat = finite_float(payload.get("latitude"))
    lon = finite_float(payload.get("longitude"))
    if (
        lat is None
        or lon is None
        or not (-90.0 <= lat <= 90.0)
        or not (-180.0 <= lon <= 180.0)
    ):
        return GeolocationResult(error_code="invalid_coordinates")

    raw_acc = payload.get("accuracy")
    accuracy_m = (
        max(0, int(round(float(raw_acc))))
        if isinstance(raw_acc, (int, float))
        and not isinstance(raw_acc, bool)
        and math.isfinite(raw_acc)
        else None
    )
    return GeolocationResult(
        location=DeviceLocation(
            latitude=round(lat, 6),
            longitude=round(lon, 6),
            source=LocationSource.BROWSER,
            accuracy_m=accuracy_m,
        )
    )


def finite_float(value: Any) -> float | None:
    """Parse a finite float from raw JSON data."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None
