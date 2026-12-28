from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

import streamlit as st

from app.geodata import GeodataProviderError, TransportMode
from app.providers.ettu import EttuRealtimeTransitProvider
from app.providers.ettu.client import YEKATERINBURG_TZ, EttuError
from app.providers.ettu.models import ParsedSnapshot, ParsedVehicle

logger = logging.getLogger(__name__)

_MODES = {
    TransportMode.TRAM: ("Трамваи", "🟪"),
    TransportMode.TROLLEYBUS: ("Троллейбусы", "🔵"),
    TransportMode.BUS: ("Автобусы", "🟢"),
}


def session_transit_provider() -> EttuRealtimeTransitProvider:
    if "transit_provider" not in st.session_state:
        st.session_state.transit_provider = EttuRealtimeTransitProvider()
    return st.session_state.transit_provider


def _refresh_transit() -> None:
    provider = session_transit_provider()
    snapshots: dict[TransportMode, ParsedSnapshot] = {}
    errors: dict[TransportMode, str] = {}
    with ThreadPoolExecutor(max_workers=len(_MODES)) as pool:
        requests = {
            mode: pool.submit(provider.get_active_snapshot, mode) for mode in _MODES
        }
        for mode, request in requests.items():
            try:
                snapshots[mode] = request.result()
            except GeodataProviderError as exc:
                errors[mode] = (
                    exc.detail_ru if isinstance(exc, EttuError) else "ошибка провайдера"
                )
                logger.warning(
                    "ETTU snapshot failed mode=%s reason=%s",
                    mode.value,
                    str(exc) if isinstance(exc, EttuError) else type(exc).__name__,
                )
    for reason in dict.fromkeys(errors.values()):
        labels = ", ".join(_MODES[m][0] for m in errors if errors[m] == reason)
        st.toast(f"ЕТТУ · {labels} — {reason}", icon="⚠️")
    st.session_state.transit_errors = errors
    st.session_state.transit_snapshots = snapshots


def _hide_transit() -> None:
    st.session_state.pop("transit_snapshots", None)
    st.session_state.pop("transit_errors", None)


def render_transit_controls() -> list[tuple[TransportMode, ParsedVehicle]]:
    """Fetch only on demand and filter the session's citywide snapshot locally."""
    snapshots = st.session_state.get("transit_snapshots")
    st.button(
        "Обновить транспорт" if snapshots is not None else "Транспорт",
        icon=":material/refresh:" if snapshots is not None else ":material/tram:",
        help="Загрузить автобусы, трамваи и троллейбусы Екатеринбурга из ЕТТУ",
        on_click=_refresh_transit,
    )
    if snapshots is None:
        return []

    visible = []
    times = [s.observed_at.astimezone(YEKATERINBURG_TZ) for s in snapshots.values()]
    status = min(times).strftime("%H:%M:%S") if times else "нет данных"
    if len(snapshots) != len(_MODES):
        status = f"⚠️ {status}"
    with st.popover(f"Маршруты · {status}", key="transit_filters"):
        st.caption("ЕТТУ · Екатеринбург · время местное. Обновление по кнопке.")
        st.toggle(
            "Показывать направление движения",
            value=True,
            key="show_transit_direction",
            help="Пунктирный контур означает предположительное направление.",
        )
        for mode, (label, color) in _MODES.items():
            snapshot = snapshots.get(mode)
            enabled = st.toggle(
                f"{color} {label}", value=True, key=f"show_{mode.value}"
            )
            key = f"routes_{mode.value}"
            routes = {v.route for v in snapshot.vehicles} if snapshot else set()
            # Keep selected routes even when no vehicle is currently reporting.
            routes.update(st.session_state.get(key, []))
            selected = st.multiselect(
                f"Номера · {label.lower()}",
                sorted(routes, key=lambda ref: (len(ref), ref)),
                placeholder="Все маршруты",
                key=key,
                disabled=not enabled or snapshot is None,
                label_visibility="collapsed",
            )
            if snapshot is None:
                errors = st.session_state.get("transit_errors", {})
                st.warning(f"{label} · {errors.get(mode, 'данные недоступны')}")
            elif enabled:
                matches = [
                    (mode, v)
                    for v in snapshot.vehicles
                    if not selected or v.route in selected
                ]
                visible.extend(matches)
                st.caption(
                    f"На карте · {len(matches)}" if matches else "Нет свежих позиций"
                )
        st.button("Скрыть транспорт", on_click=_hide_transit)
    return visible
