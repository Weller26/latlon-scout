"""ETTU stop and route geometry, independent of the live vehicle feed."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache

from app.geodata import Location, TransportMode
from app.providers.ettu.client import YEKATERINBURG_TZ, EttuError, fetch_ettu_json
from app.providers.ettu.geometry import normalize_route_ref, project_point_to_segment
from app.providers.ettu.models import ENDPOINT_BY_MODE, RouteDirection

Coordinates = tuple[float, float]


@dataclass
class NetworkStop:
    position: Coordinates
    name: str
    direction: str
    routes: set[str] = field(default_factory=set)


@dataclass
class TransitNetwork:
    stops: dict[str, NetworkStop] = field(default_factory=dict)
    lines: dict[str, list[list[Coordinates]]] = field(default_factory=dict)


def _records(base_url: str, mode: TransportMode, resource: str) -> list[dict]:
    bus = mode == TransportMode.BUS
    if bus:
        path = f"/api/bus/{resource}.php"
    else:
        path = ENDPOINT_BY_MODE[mode].replace("/boards/", f"/{resource}/")
    payload = fetch_ettu_json(base_url, path, timeout_s=8).payload
    rows = payload.get(resource)
    error = payload.get("error") or {}
    if (
        not isinstance(rows, list)
        or not isinstance(error, dict)
        or str(error.get("code", 0)) != "0"
        or (bus and payload.get("status") != "OK")
    ):
        raise EttuError("Invalid ETTU network response.", "ошибка данных схемы")
    return [row for row in rows if isinstance(row, dict)]


def load_network(base_url: str, mode: TransportMode) -> TransitNetwork:
    return _daily_network(base_url, mode, datetime.now(YEKATERINBURG_TZ).date())


@lru_cache(maxsize=12)
def _daily_network(base_url: str, mode: TransportMode, day: date) -> TransitNetwork:
    """Cache the public ETTU scheme by service, mode and day across sessions."""
    network = TransitNetwork()
    points: dict[str, Coordinates] = {}
    bus = mode == TransportMode.BUS
    for row in _records(base_url, mode, "points"):
        try:
            point_id = str(row["id" if bus else "ID"]).strip()
            if not point_id or point_id == "None":
                continue
            position = Location(
                latitude=row["latitude" if bus else "LAT"],
                longitude=row["longitude" if bus else "LON"],
            )
            # Bus points contain only geometry, with no stop metadata.
            is_stop = not bus and int(row["STATUS"]) & 1
        except (ValueError, KeyError, TypeError):
            continue
        points[point_id] = (position.latitude, position.longitude)
        if is_stop:
            network.stops[point_id] = NetworkStop(
                points[point_id],
                str(row.get("NAME") or "").strip(),
                str(row.get("DIRECTION") or ""),
            )

    for route in _records(base_url, mode, "routes"):
        number = str(route.get("num") or "").strip()
        parts = route.get("trips" if bus else "elements")
        if not number or not isinstance(parts, list):
            continue
        lines = network.lines.setdefault(number, [])
        for part in parts:
            path = part.get("full_path") if isinstance(part, dict) else part
            if not isinstance(path, list):
                continue
            segment: list[Coordinates] = []
            for ref in path:
                key = str(ref).strip()
                if key not in points:
                    # Never draw a shortcut across missing coordinates.
                    segment = []
                    continue
                if key in network.stops:
                    network.stops[key].routes.add(number)
                if segment and segment[-1] == points[key]:
                    continue
                segment.append(points[key])
                if len(segment) == 2:
                    lines.append(segment)
    return network


def with_bus_stops(
    network: TransitNetwork, routes: dict[str, tuple[RouteDirection, ...]]
) -> TransitNetwork:
    """Join local OSM stops by route number without mutating shared ETTU data."""
    stops: dict[str, NetworkStop] = {}
    for number, lines in network.lines.items():
        directions = routes.get(normalize_route_ref(number), ())
        if not directions:
            continue
        segments: list[tuple[Location, Location]] = []
        for line in lines:
            points = [Location(latitude=lat, longitude=lon) for lat, lon in line]
            segments.extend(zip(points, points[1:]))
        for direction in directions:
            for stop in direction.stops:
                if not _near_route(stop.location, segments):
                    continue
                if stop.stop_id not in stops:
                    pos = (stop.location.latitude, stop.location.longitude)
                    stops[stop.stop_id] = NetworkStop(pos, stop.name, "")
                stops[stop.stop_id].routes.add(number)
    return TransitNetwork(stops=stops, lines=network.lines)


def _near_route(stop: Location, segments: list[tuple[Location, Location]]) -> bool:
    # OSM may include alternate branches absent from the ETTU trip.
    # A loose bounding box at city latitude avoids most expensive projections.
    south, north = stop.latitude - 0.001, stop.latitude + 0.001
    west, east = stop.longitude - 0.002, stop.longitude + 0.002
    for a, b in segments:
        if a.latitude < south and b.latitude < south:
            continue
        if a.latitude > north and b.latitude > north:
            continue
        if a.longitude < west and b.longitude < west:
            continue
        if a.longitude > east and b.longitude > east:
            continue
        if project_point_to_segment(stop, a, b)[1] <= 100:
            return True
    return False
