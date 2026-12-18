from __future__ import annotations

import math
from dataclasses import dataclass
from threading import Lock
from typing import Any

from app.geodata import Location
from app.web.service import MapPlace, RouteSummary

_COMPONENT_LOCK = Lock()
_COMPONENT: Any = None

_MAP_HTML = """
<div class="latlon-map-shell">
    <div class="latlon-map-canvas" data-map-canvas></div>
    <div class="latlon-map-fallback" data-map-fallback hidden>
        Не удалось загрузить карту Leaflet. Проверьте подключение к интернету.
    </div>
</div>
"""

_MAP_CSS = """
.latlon-map-shell {
    width: 100%;
    position: relative;
    border-radius: 0.6rem;
    overflow: hidden;
    border: 1px solid rgba(128, 128, 128, 0.25);
    margin: 0.25rem 0 0.5rem 0;
}
.latlon-map-canvas {
    width: 100%;
    height: 360px;
    background: var(--st-secondary-background-color, #eef1f5);
}
.latlon-map-fallback {
    padding: 1rem;
    font-size: 0.9rem;
    color: var(--st-text-color, #333);
}
"""

_MAP_JS = """
const LEAFLET_CSS_ID = "latlon-leaflet-css";
const LEAFLET_JS_ID = "latlon-leaflet-js";
const LEAFLET_CSS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css";
const LEAFLET_JS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";

function ensureLeafletLoaded() {
    if (!document.getElementById(LEAFLET_CSS_ID)) {
        const link = document.createElement("link");
        link.id = LEAFLET_CSS_ID;
        link.rel = "stylesheet";
        link.href = LEAFLET_CSS_URL;
        document.head.appendChild(link);
    }

    if (window.L) {
        return Promise.resolve(window.L);
    }

    if (window.__latlonLeafletPromise) {
        return window.__latlonLeafletPromise;
    }

    window.__latlonLeafletPromise = new Promise((resolve, reject) => {
        const existing = document.getElementById(LEAFLET_JS_ID);
        if (existing) {
            existing.addEventListener("load", () => resolve(window.L));
            existing.addEventListener("error", reject);
            return;
        }
        const script = document.createElement("script");
        script.id = LEAFLET_JS_ID;
        script.src = LEAFLET_JS_URL;
        script.async = true;
        script.onload = () => resolve(window.L);
        script.onerror = reject;
        document.head.appendChild(script);
    });
    return window.__latlonLeafletPromise;
}

function buildPopupElement(title, lines) {
    const wrapper = document.createElement("div");
    const heading = document.createElement("strong");
    heading.textContent = title;
    wrapper.appendChild(heading);

    for (const line of lines) {
        if (!line) continue;
        wrapper.appendChild(document.createElement("br"));
        const span = document.createElement("span");
        span.textContent = line;
        wrapper.appendChild(span);
    }
    return wrapper;
}

function shouldIgnoreMapClick(state, event) {
    if (state.isDragging || state.pointerMoved) {
        return true;
    }
    if (state.lastDragEndAt > 0 && performance.now() - state.lastDragEndAt < 300) {
        return true;
    }
    const origEvent = event.originalEvent;
    if (origEvent) {
        if (typeof origEvent.button === "number" && origEvent.button !== 0) {
            return true;
        }
        const target = origEvent.target;
        if (
            target &&
            typeof target.closest === "function" &&
            target.closest(".leaflet-control, .leaflet-popup")
        ) {
            return true;
        }
        if (
            state.pointerDownPos &&
            typeof origEvent.clientX === "number" &&
            typeof origEvent.clientY === "number" &&
            Math.hypot(
                origEvent.clientX - state.pointerDownPos.x,
                origEvent.clientY - state.pointerDownPos.y
            ) > 5
        ) {
            return true;
        }
    }
    return false;
}

function updateMapContent(L, state, data) {
    const origin = [data.origin.lat, data.origin.lon];
    const originKey = `${origin[0].toFixed(6)},${origin[1].toFixed(6)}`;
    const overlayKey = JSON.stringify({
        places: data.places || [],
        route: data.route || null,
    });

    state.originMarker.setLatLng(origin);
    state.originMarker.setPopupContent(
        buildPopupElement("Выбранная точка", [
            `${origin[0].toFixed(6)}, ${origin[1].toFixed(6)}`,
            "Короткий клик — выбрать точку, зажатие ЛКМ — двигать карту.",
        ])
    );

    if (state.lastOverlayKey !== overlayKey) {
        state.overlayLayer.clearLayers();
        const bounds = L.latLngBounds([origin]);

        for (const place of data.places || []) {
            const pos = [place.lat, place.lon];
            bounds.extend(pos);
            const lines = [];
            if (place.address) lines.push(place.address);
            if (typeof place.distance_m === "number") {
                lines.push(`~${place.distance_m} м по прямой`);
            }
            if (place.source) lines.push(`Источник: ${place.source}`);

            L.circleMarker(pos, {
                radius: 7,
                color: "#ffffff",
                weight: 1.5,
                fillColor: "#dc2626",
                fillOpacity: 0.95,
            })
                .addTo(state.overlayLayer)
                .bindPopup(buildPopupElement(place.name || "Место", lines));
        }

        if (data.route) {
            const dest = [data.route.lat, data.route.lon];
            bounds.extend(dest);
            const lines = [];
            if (data.route.summary) lines.push(data.route.summary);
            if (data.route.distance && data.route.duration) {
                lines.push(`${data.route.distance}, ~${data.route.duration}`);
            }
            L.circleMarker(dest, {
                radius: 8,
                color: "#ffffff",
                weight: 2,
                fillColor: "#059669",
                fillOpacity: 1,
            })
                .addTo(state.overlayLayer)
                .bindPopup(
                    buildPopupElement(
                        data.route.name || "Цель маршрута",
                        lines
                    )
                );
        }

        if (
            bounds.isValid() &&
            bounds.getNorthEast().distanceTo(bounds.getSouthWest()) > 5
        ) {
            state.map.fitBounds(bounds.pad(0.2), { maxZoom: 16 });
        }
        state.lastOverlayKey = overlayKey;
    } else if (state.lastOriginKey !== originKey && state.lastPickedKey !== originKey) {
        state.map.panTo(origin);
    }

    state.lastOriginKey = originKey;
    if (state.lastPickedKey === originKey) {
        state.lastPickedKey = null;
    }
}

export default function(component) {
    const { data, parentElement, setTriggerValue } = component;
    const canvas = parentElement.querySelector("[data-map-canvas]");
    const fallback = parentElement.querySelector("[data-map-fallback]");
    if (!canvas || !data || !data.origin) return;

    // Keep the live Leaflet map when Streamlit only updates `data`.
    if (canvas.__latlonState && canvas.__latlonState.map && window.L) {
        canvas.__latlonState.setTriggerValue = setTriggerValue;
        updateMapContent(window.L, canvas.__latlonState, data);
        return;
    }

    let disposed = false;

    if (typeof canvas.__latlonCleanup === "function") {
        canvas.__latlonCleanup();
        canvas.__latlonCleanup = null;
    }

    ensureLeafletLoaded()
        .then((L) => {
            if (disposed || !canvas.isConnected) return;

            if (typeof canvas.__latlonCleanup === "function") {
                canvas.__latlonCleanup();
                canvas.__latlonCleanup = null;
            }
            if (canvas._leaflet_id) {
                canvas._leaflet_id = null;
                canvas.innerHTML = "";
            }

            const origin = [data.origin.lat, data.origin.lon];
            const map = L.map(canvas, {
                zoomControl: true,
                dragging: true,
                tap: false,
            }).setView(origin, 15);

            L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
                maxZoom: 19,
                attribution: "&copy; OpenStreetMap contributors",
            }).addTo(map);

            const originMarker = L.circleMarker(origin, {
                radius: 9,
                color: "#ffffff",
                weight: 2,
                fillColor: "#1d4ed8",
                fillOpacity: 1,
            }).addTo(map);
            const overlayLayer = L.layerGroup().addTo(map);

            const state = {
                map,
                originMarker,
                overlayLayer,
                setTriggerValue,
                isDragging: false,
                lastDragEndAt: 0,
                pointerDownPos: null,
                pointerMoved: false,
                lastOriginKey: null,
                lastOverlayKey: null,
                lastPickedKey: null,
            };

            const onPointerDown = (e) => {
                if (!canvas.contains(e.target)) {
                    state.pointerDownPos = null;
                    return;
                }
                state.pointerDownPos = { x: e.clientX, y: e.clientY };
                state.pointerMoved = false;
            };
            const onPointerMove = (e) => {
                if (!state.pointerDownPos) return;
                if (
                    Math.hypot(
                        e.clientX - state.pointerDownPos.x,
                        e.clientY - state.pointerDownPos.y
                    ) > 5
                ) {
                    state.pointerMoved = true;
                }
            };
            const onPointerUp = () => {
                if (state.pointerMoved) {
                    state.lastDragEndAt = performance.now();
                }
                state.pointerDownPos = null;
            };

            window.addEventListener("pointerdown", onPointerDown, true);
            window.addEventListener("pointermove", onPointerMove, true);
            window.addEventListener("pointerup", onPointerUp, true);

            map.on("dragstart", () => {
                state.isDragging = true;
                state.pointerMoved = true;
            });
            map.on("dragend", () => {
                state.isDragging = false;
                state.lastDragEndAt = performance.now();
            });

            map.on("click", (event) => {
                const ignored = shouldIgnoreMapClick(state, event);
                state.pointerDownPos = null;
                state.pointerMoved = false;
                if (ignored) {
                    return;
                }

                const lat = Number(event.latlng.lat.toFixed(6));
                const lon = Number(event.latlng.lng.toFixed(6));
                state.lastPickedKey = `${lat.toFixed(6)},${lon.toFixed(6)}`;
                state.originMarker.setLatLng([lat, lon]);
                state.originMarker.setPopupContent(
                    buildPopupElement("Выбранная точка", [
                        `${lat.toFixed(6)}, ${lon.toFixed(6)}`,
                    ])
                );
                state.setTriggerValue("picked", { latitude: lat, longitude: lon });
            });

            const cleanup = () => {
                window.removeEventListener("pointerdown", onPointerDown, true);
                window.removeEventListener("pointermove", onPointerMove, true);
                window.removeEventListener("pointerup", onPointerUp, true);
                map.remove();
                if (canvas.__latlonState === state) {
                    canvas.__latlonState = null;
                }
            };

            canvas.__latlonState = state;
            canvas.__latlonCleanup = cleanup;

            updateMapContent(L, state, data);

            setTimeout(() => {
                if (!disposed && canvas.__latlonState === state) {
                    map.invalidateSize();
                }
            }, 50);
        })
        .catch(() => {
            if (!disposed && fallback) {
                canvas.hidden = true;
                fallback.hidden = false;
            }
        });

    return () => {
        disposed = true;
        if (typeof canvas.__latlonCleanup === "function") {
            canvas.__latlonCleanup();
            canvas.__latlonCleanup = null;
        }
    };
}
"""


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

            _COMPONENT = st.components.v2.component(
                "latlon_scout_interactive_map",
                html=_MAP_HTML,
                css=_MAP_CSS,
                js=_MAP_JS,
                isolate_styles=False,
            )
    return _COMPONENT


def render_interactive_map(
    origin: Location,
    places: tuple[MapPlace, ...] = (),
    route: RouteSummary | None = None,
    *,
    key: str = "interactive_map",
) -> PickedPoint | None:
    """Render an interactive Leaflet map that returns clicked coordinates."""
    payload: dict[str, Any] = {
        "origin": {"lat": origin.latitude, "lon": origin.longitude},
        "places": [
            {
                "name": p.name,
                "address": p.address,
                "lat": p.latitude,
                "lon": p.longitude,
                "distance_m": p.distance_m,
                "source": p.source,
            }
            for p in places
        ],
        "route": (
            {
                "lat": route.destination[0],
                "lon": route.destination[1],
                "name": route.destination_name,
                "summary": route.summary,
                "distance": route.total_distance_text,
                "duration": route.total_duration_text,
            }
            if route is not None
            else None
        ),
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
