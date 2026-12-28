from __future__ import annotations

import logging
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from threading import Lock
from time import monotonic

from app.geodata import (
    Location,
    TransportMode,
    UnsupportedGeodataFilter,
    straight_line_distance_m,
)
from app.providers.ettu.client import (
    YEKATERINBURG_TZ,
    fetch_http_snapshot,
    parse_ettu_snapshot,
    resolve_cache_ttl,
)
from app.providers.ettu.geometry import (
    ensure_in_yekaterinburg,
    normalize_route_ref,
    toward_center,
)
from app.providers.ettu.history import VehicleHistory
from app.providers.ettu.models import (
    CLOCK_SKEW_WARNING_S,
    DEFAULT_ETTU_BASE_URL,
    ENDPOINT_BY_MODE,
    ETTU_ATTRIBUTION,
    MAX_VEHICLE_AGE_S,
    ParsedSnapshot,
    ParsedVehicle,
    RealtimeVehicle,
    RouteDirection,
    SnapshotFetcher,
    TransitArrivalsResult,
    VehicleArrival,
)
from app.providers.ettu.network import TransitNetwork, load_network, with_bus_stops
from app.providers.ettu.routes import (
    compute_arrival,
    describe_position,
    load_mode_routes,
    orient_vehicle,
    resolve_target_stops,
)
from app.providers.osm_sqlite import configured_sqlite_path

logger = logging.getLogger(__name__)


class EttuRealtimeTransitProvider:
    """Live public transport tracker for Yekaterinburg backed by map.ettu.ru."""

    attribution = ETTU_ATTRIBUTION

    def __init__(
        self,
        *,
        base_url: str | None = None,
        catalog_path: Path | None = None,
        cache_ttl_s: float | None = None,
        max_vehicle_age_s: int = MAX_VEHICLE_AGE_S,
        timeout_s: float = 10.0,
        fetcher: SnapshotFetcher | None = None,
    ) -> None:
        raw_url = (
            base_url
            if base_url is not None
            else os.getenv("ETTU_BASE_URL", DEFAULT_ETTU_BASE_URL)
        )
        self._base_url = raw_url.strip().rstrip("/") or DEFAULT_ETTU_BASE_URL
        self._catalog_path = (
            catalog_path if catalog_path is not None else configured_sqlite_path()
        )
        self._cache_ttl_s = resolve_cache_ttl(cache_ttl_s)
        self._max_vehicle_age_s = max(30, max_vehicle_age_s)
        self._timeout_s = timeout_s
        self._fetcher = fetcher

        self._history = VehicleHistory()
        self._cache_lock = Lock()
        self._cache: dict[TransportMode, tuple[float, ParsedSnapshot]] = {}
        self._routes_lock = Lock()
        self._routes_by_mode: dict[
            TransportMode, dict[str, tuple[RouteDirection, ...]]
        ] = {}

    def get_network(self, mode: TransportMode) -> TransitNetwork:
        network = load_network(self._base_url, mode)
        if mode == TransportMode.BUS:
            return with_bus_stops(network, self._get_mode_routes(mode))
        return network

    def get_active_snapshot(self, mode: TransportMode) -> ParsedSnapshot:
        """Return all fresh, in-service vehicles for the city map."""
        if mode not in ENDPOINT_BY_MODE:
            raise UnsupportedGeodataFilter(f"Unsupported ETTU mode: {mode.value}")
        snapshot = self._get_snapshot(mode, refresh=True)
        active = self._filter_active_vehicles(snapshot.vehicles, None, [])
        return ParsedSnapshot(snapshot.observed_at, tuple(active))

    def get_transit_status(
        self,
        origin: Location,
        *,
        mode: TransportMode = TransportMode.TRAM,
        route_number: str | None = None,
        stop_name: str | None = None,
        radius_m: int = 1500,
        limit: int = 5,
    ) -> TransitArrivalsResult:
        """Return live positions and ETA estimates for Yekaterinburg transit."""
        ensure_in_yekaterinburg(origin)
        if mode not in ENDPOINT_BY_MODE:
            raise UnsupportedGeodataFilter(
                f"ETTU live tracking supports only bus, tram and trolleybus in "
                f"Yekaterinburg, not '{mode.value}'."
            )

        snapshot = self._get_snapshot(mode)
        normalized_route = route_number.strip() if route_number else None
        directions = (
            self._get_mode_routes(mode).get(normalize_route_ref(normalized_route), ())
            if normalized_route
            else ()
        )
        warnings: list[str] = [
            "Данные реального времени доступны для автобусов, трамваев и троллейбусов "
            "Екатеринбурга (источник: ETTU).",
        ]
        if not self._catalog_path.is_file():
            warnings.append(
                "Локальный каталог OSM SQLite не найден: направление маршрута и ETA "
                "рассчитываться не будут."
            )

        fresh_vehicles = self._filter_active_vehicles(
            snapshot.vehicles, normalized_route, warnings
        )
        if normalized_route and directions:
            return self._build_route_result(
                origin,
                mode,
                normalized_route,
                directions,
                fresh_vehicles,
                snapshot.observed_at,
                stop_name=stop_name,
                limit=limit,
                warnings=warnings,
            )

        if normalized_route and not directions:
            warnings.append(
                f"Топология маршрута {normalized_route} не найдена в OSM SQLite; "
                "показаны позиции бортов без прогноза прибытия."
            )
        elif stop_name:
            warnings.append(
                "Чтобы оценить прибытие к конкретной остановке, укажите номер "
                "маршрута."
            )

        return self._build_nearby_result(
            origin,
            mode,
            normalized_route,
            fresh_vehicles,
            snapshot.observed_at,
            radius_m=radius_m,
            limit=limit,
            warnings=warnings,
        )

    def _filter_active_vehicles(
        self,
        vehicles: tuple[ParsedVehicle, ...],
        route_number: str | None,
        warnings: list[str],
    ) -> list[ParsedVehicle]:
        active = [v for v in vehicles if v.on_route and v.route]
        if route_number:
            route_key = normalize_route_ref(route_number)
            active = [v for v in active if normalize_route_ref(v.route) == route_key]

        stale_count = sum(1 for v in active if v.gps_age_s > self._max_vehicle_age_s)
        fresh = [v for v in active if v.gps_age_s <= self._max_vehicle_age_s]
        if stale_count:
            warnings.append(
                f"Исключено устаревших отметок GPS (старше "
                f"{self._max_vehicle_age_s} с): {stale_count}."
            )
        skewed_count = sum(1 for v in fresh if v.clock_skew_s > CLOCK_SKEW_WARNING_S)
        if skewed_count:
            warnings.append(
                f"У {skewed_count} борт. метка времени опережает часы сервера."
            )
        return fresh

    def _build_route_result(
        self,
        origin: Location,
        mode: TransportMode,
        route_number: str,
        directions: tuple[RouteDirection, ...],
        raw_vehicles: list[ParsedVehicle],
        observed_at: datetime,
        *,
        stop_name: str | None,
        limit: int,
        warnings: list[str],
    ) -> TransitArrivalsResult:
        target_matches = resolve_target_stops(directions, origin, stop_name)
        if stop_name and not target_matches:
            warnings.append(
                f"Остановка «{stop_name}» не найдена на маршруте "
                f"{route_number} в OSM SQLite; показаны текущие позиции бортов."
            )

        oriented_vehicles: list[RealtimeVehicle] = []
        arrivals: list[VehicleArrival] = []
        for raw in raw_vehicles:
            match = raw.match
            vehicle = _to_realtime_vehicle(raw, mode, origin)
            oriented_vehicles.append(vehicle)
            if not target_matches or match is None:
                continue
            target_idx = target_matches.get(match.direction.relation_id)
            if target_idx is None:
                continue
            arrival = compute_arrival(vehicle, match, target_idx)
            if arrival is None:
                vehicle.target_status = "passed"
            else:
                vehicle.target_status = (
                    "at_stop" if arrival.stops_away == 0 else "ahead"
                )
                arrivals.append(arrival)

        oriented_vehicles.sort(key=lambda item: item.distance_from_user_m)
        arrivals.sort(key=lambda item: (item.eta_s, item.distance_along_route_m))
        visible_arrivals = arrivals[:limit]
        visible_vehicles = oriented_vehicles[:limit]

        if visible_arrivals:
            warnings.append(
                "Время прибытия оценочное: рассчитано по средней скорости и "
                "топологии остановок OSM без учёта пробок, светофоров и расписания."
            )
            unconfirmed_count = sum(
                1 for item in visible_arrivals if not item.vehicle.direction_confirmed
            )
        else:
            unconfirmed_count = sum(
                1 for item in visible_vehicles if not item.direction_confirmed
            )

        if unconfirmed_count:
            warnings.append(
                f"У {unconfirmed_count} борт. направление не подтверждено "
                "(борт стоит или поворачивает, либо курс ETTU не совпал с сегментом)."
            )
        if target_matches and not arrivals:
            warnings.append(
                "Нет данных о приближении бортов к указанной остановке."
            )

        resolved_name, resolved_loc = _pick_target_stop(
            directions, target_matches, origin
        )
        return TransitArrivalsResult(
            mode=mode,
            route=route_number,
            target_stop_name=resolved_name,
            target_stop_location=resolved_loc,
            observed_at=observed_at.astimezone(YEKATERINBURG_TZ).isoformat(),
            arrivals=visible_arrivals,
            vehicles=visible_vehicles,
            warnings=warnings,
        )

    def _build_nearby_result(
        self,
        origin: Location,
        mode: TransportMode,
        route_number: str | None,
        raw_vehicles: list[ParsedVehicle],
        observed_at: datetime,
        *,
        radius_m: int,
        limit: int,
        warnings: list[str],
    ) -> TransitArrivalsResult:
        enriched: list[RealtimeVehicle] = []
        for raw in raw_vehicles:
            dist_m = straight_line_distance_m(origin, raw.location)
            if not route_number and dist_m > radius_m:
                continue
            enriched.append(_to_realtime_vehicle(raw, mode, origin))

        enriched.sort(key=lambda item: item.distance_from_user_m)
        if not enriched:
            warnings.append(
                "В заданном радиусе не найдено активных бортов со свежими координатами."
            )

        return TransitArrivalsResult(
            mode=mode,
            route=route_number,
            observed_at=observed_at.astimezone(YEKATERINBURG_TZ).isoformat(),
            vehicles=enriched[:limit],
            warnings=warnings,
        )

    def _get_snapshot(
        self, mode: TransportMode, *, refresh: bool = False
    ) -> ParsedSnapshot:
        now = monotonic()
        with self._cache_lock:
            cached = self._cache.get(mode)
            if (
                not refresh and cached is not None
                and now - cached[0] < self._cache_ttl_s
            ):
                return cached[1]

        raw_snapshot = (
            self._fetcher(mode)
            if self._fetcher is not None
            else fetch_http_snapshot(
                self._base_url, mode, timeout_s=self._timeout_s
            )
        )
        parsed = parse_ettu_snapshot(
            raw_snapshot.payload, reference_time=raw_snapshot.reference_time, mode=mode
        )
        logger.info(
            "Fetched ETTU snapshot mode=%s total_vehicles=%d",
            mode.value,
            len(parsed.vehicles),
        )
        routes = self._get_mode_routes(mode)
        with self._cache_lock:
            cached = self._cache.get(mode)
            if cached and cached[1].observed_at > parsed.observed_at:
                return cached[1]
            self._history.expire(parsed.observed_at)
            vehicles = []
            for vehicle in parsed.vehicles:
                if (
                    vehicle.on_route and vehicle.route
                    and vehicle.gps_age_s <= self._max_vehicle_age_s
                ):
                    vehicle = self._history.observe(mode, vehicle, parsed.observed_at)
                    directions = routes.get(normalize_route_ref(vehicle.route), ())
                    vehicle = orient_vehicle(vehicle, directions)
                vehicles.append(vehicle)
            snapshot = replace(parsed, vehicles=tuple(vehicles))
            self._cache[mode] = (now, snapshot)
        return snapshot

    def _get_mode_routes(
        self, mode: TransportMode
    ) -> dict[str, tuple[RouteDirection, ...]]:
        if not self._catalog_path.is_file():
            return {}
        with self._routes_lock:
            mode_routes = self._routes_by_mode.get(mode)
            if mode_routes is None:
                mode_routes = load_mode_routes(self._catalog_path, mode)
                self._routes_by_mode[mode] = mode_routes
        return mode_routes


def _to_realtime_vehicle(
    raw: ParsedVehicle,
    mode: TransportMode,
    origin: Location,
) -> RealtimeVehicle:
    match = raw.match
    if match is not None:
        position_description = describe_position(raw.location, match)
        direction_label = match.direction.direction_label
        direction_confirmed = match.direction_confirmed
    else:
        position_description = "сегмент маршрута не определён"
        if raw.velocity_kmh is not None:
            state = "движется" if raw.velocity_kmh > 0 else "стоит"
            position_description = f"{state} ({position_description})"
        direction_label = None
        direction_confirmed = False

    return RealtimeVehicle(
        board_num=raw.board_num,
        route=raw.route,
        mode=mode,
        location=raw.location,
        velocity_kmh=raw.velocity_kmh,
        compass_bearing_deg=raw.compass_bearing_deg,
        heading_ru=raw.heading_ru,
        bearing_source=raw.bearing_source,
        bearing_confirmed=raw.bearing_confirmed,
        next_stop=raw.next_stop,
        toward_center=toward_center(raw.location, raw.compass_bearing_deg),
        direction_label=direction_label,
        direction_confirmed=direction_confirmed,
        position_description=position_description,
        distance_from_user_m=straight_line_distance_m(origin, raw.location),
        gps_age_s=raw.gps_age_s,
        atime_local=raw.atime_local,
        on_route=raw.on_route,
        depot=raw.depot,
        clock_skew_s=raw.clock_skew_s,
    )


def _pick_target_stop(
    directions: tuple[RouteDirection, ...],
    target_matches: dict[str, int],
    origin: Location,
) -> tuple[str | None, Location | None]:
    if not target_matches:
        return None, None
    _, stop = min(
        (
            (
                straight_line_distance_m(origin, direction.stops[idx].location),
                direction.stops[idx],
            )
            for direction in directions
            if (idx := target_matches.get(direction.relation_id)) is not None
        ),
        key=lambda item: item[0],
    )
    return stop.name, stop.location
