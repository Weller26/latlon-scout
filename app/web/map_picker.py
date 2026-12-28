from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from app.geodata import Location, TransportMode
from app.providers import format_provider_label
from app.providers.ettu.models import ParsedVehicle
from app.web.service import MapPlace, RouteSummary

_COMPONENT_LOCK = Lock()
_COMPONENT: Any = None
_ASSETS_DIR = Path(__file__).resolve().parent / "components" / "map_picker"
_VENDOR_DIR = _ASSETS_DIR / "vendor"


def _load_asset(filename: str) -> str:
    return (_ASSETS_DIR / filename).read_text(encoding="utf-8")


def _load_leaflet_css() -> str:
    return (_VENDOR_DIR / "leaflet.css").read_text(encoding="utf-8")


def _load_leaflet_js() -> str:
    script = (_VENDOR_DIR / "leaflet.js").read_text(encoding="utf-8")
    lines = [
        line for line in script.splitlines()
        if not line.startswith("//# sourceMappingURL=")
    ]
    return "if (!window.L) {\n" + "\n".join(lines) + "\n}\n"


@dataclass(frozen=True)
class PickedPoint:
    """Coordinates selected by clicking on the interactive map."""

    latitude: float
    longitude: float


def _get_map_component() -> Any:
    global _COMPONENT
    if _COMPONENT is not None:
        return _COMPONENT
    with _COMPONENT_LOCK:
        if _COMPONENT is None:
            import streamlit as st

            combined_css = _load_leaflet_css() + "\n" + _load_asset("styles.css")
            combined_js = _load_leaflet_js() + "\n" + _load_asset("map.js")
            _COMPONENT = st.components.v2.component(
                "latlon_scout_interactive_map",
                html=_load_asset("index.html"),
                css=combined_css,
                js=combined_js,
                isolate_styles=False,
            )
    return _COMPONENT


def render_interactive_map(
    origin: Location,
    places: tuple[MapPlace, ...] = (),
    route: RouteSummary | None = None,
    *,
    vehicles: Sequence[tuple[TransportMode, ParsedVehicle]] = (),
    networks: Sequence[dict[str, Any]] = (),
    show_direction: bool = True,
    key: str = "interactive_map",
) -> PickedPoint | None:
    """Render an interactive Leaflet map that returns clicked coordinates."""
    routes = (route, *route.alternatives) if route else ()
    payload: dict[str, Any] = {
        "origin": {"lat": origin.latitude, "lon": origin.longitude},
        "showDirection": show_direction,
        "networks": networks,
        "vehicles": [
            {
                "mode": mode.value,
                "route": vehicle.route,
                "lat": vehicle.location.latitude,
                "lon": vehicle.location.longitude,
                "board": vehicle.board_num,
                "speed": vehicle.velocity_kmh,
                "heading": vehicle.heading_ru,
                "bearing": vehicle.compass_bearing_deg,
                "bearingSource": vehicle.bearing_source,
                "bearingConfirmed": vehicle.bearing_confirmed,
                "direction": (
                    vehicle.match.direction.direction_label if vehicle.match else None
                ),
                "directionConfirmed": bool(
                    vehicle.match and vehicle.match.direction_confirmed
                ),
                "nextStop": vehicle.next_stop,
                "time": vehicle.atime_local,
            }
            for mode, vehicle in vehicles
        ],
        "places": [
            {
                "name": p.name,
                "address": p.address,
                "lat": p.latitude,
                "lon": p.longitude,
                "distance_m": p.distance_m,
                "source": format_provider_label(p.source) if p.source else None,
            }
            for p in places
        ],
        "routes": [
            {
                "lat": route.destination[0],
                "lon": route.destination[1],
                "name": route.destination_name,
                "origin": route.origin,
                "originName": route.origin_name,
                "summary": route.summary,
                "distance": route.total_distance_text,
                "duration": route.total_duration_text,
                "geometry": route.geometry,
                "mode": route.mode,
                "schematicEdges": route.schematic_edges,
            }
            for route in routes
        ],
    }
    component = _get_map_component()
    result = component(
        key=key,
        data=payload,
        on_picked_change=lambda: None,
    )
    return parse_map_click(getattr(result, "picked", None))


def parse_map_click(payload: Any) -> PickedPoint | None:
    """Validate clicked coordinates returned by the map component."""
    if not isinstance(payload, dict):
        return None
    lat = _finite_float(payload.get("latitude"))
    lon = _finite_float(payload.get("longitude"))
    if (
        lat is None
        or lon is None
        or not (-90.0 <= lat <= 90.0)
        or not (-180.0 <= lon <= 180.0)
    ):
        return None
    return PickedPoint(latitude=round(lat, 6), longitude=round(lon, 6))


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None
