"""ETTU stop and route geometry, independent of the live vehicle feed."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.geodata import Location, TransportMode
from app.providers.ettu.client import EttuError, fetch_ettu_json
from app.providers.ettu.models import ENDPOINT_BY_MODE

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
            name = str(row.get("name" if bus else "NAME") or "").strip()
            is_stop = bool(name) if bus else bool(int(row["STATUS"]) & 1)
        except (ValueError, KeyError, TypeError):
            continue
        points[point_id] = (position.latitude, position.longitude)
        if is_stop:
            network.stops[point_id] = NetworkStop(
                points[point_id], name, str(row.get("direction" if bus else "DIRECTION") or "")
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
                segment.append(points[key])
                if len(segment) == 2:
                    lines.append(segment)
    return network
