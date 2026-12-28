import json
import math
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from functools import cached_property
from itertools import pairwise
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree

from app.geodata import (
    EARTH_RADIUS_M,
    GeodataProviderError,
    Location,
    ObjectKind,
    Route,
    RouteMode,
    RouteOptions,
    RouteStep,
    RoutingProvider,
    TransitAlternative,
    TransportMode,
    UnsupportedGeodataFilter,
    straight_line_distance_m,
)
from app.providers.osm import OSM_ATTRIBUTION, OsmObject
from app.providers.transit_geometry import ride_segments

TRANSIT_RELATION_FILTERS = (
    "r/public_transport=stop_area",
    "r/route=" + ",".join(TransportMode),
)


@dataclass(frozen=True)
class TransitMember:
    object_id: str
    role: str


@dataclass(frozen=True)
class TransitRelation:
    id: str
    kind: Literal["stop_area", "route"]
    tags: dict[str, str]
    members: tuple[TransitMember, ...]


def load_transit_relations(path: Path) -> tuple[TransitRelation, ...]:
    try:
        document = ElementTree.parse(path)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid transit relations XML from Osmium.") from exc

    relations = []
    for relation in document.iter("relation"):
        tags = {
            tag.attrib["k"]: tag.attrib["v"] for tag in relation.iter("tag")
        }
        if tags.get("public_transport") == "stop_area":
            kind: Literal["stop_area", "route"] = "stop_area"
        elif tags.get("type") == "route" and tags.get("route") in {
            mode.value for mode in TransportMode
        }:
            kind = "route"
        else:
            continue
        members = tuple(
            TransitMember(
                f"osm:{member.attrib['type']}:{member.attrib['ref']}",
                member.attrib.get("role", ""),
            )
            for member in relation.iter("member")
        )
        relations.append(TransitRelation(
            f"osm:relation:{relation.attrib['id']}", kind, tags, members,
        ))
    return tuple(relations)


def with_route_modes(
    objects: Sequence[OsmObject], relations: Sequence[TransitRelation]
) -> Iterator[OsmObject]:
    modes: dict[str, set[TransportMode]] = {}
    for relation in relations:
        if relation.kind != "route":
            continue
        mode = TransportMode(relation.tags["route"])
        for member in relation.members:
            if member.role.startswith(("stop", "platform")):
                modes.setdefault(member.object_id, set()).add(mode)
    for item in objects:
        if item.id in modes and item.kind in (
            ObjectKind.STOP, ObjectKind.STOP_POSITION, ObjectKind.STATION
        ):
            combined = modes[item.id].union(item.transport_modes)
            yield item.model_copy(update={
                "transport_modes": sorted(combined)
            })
        else:
            yield item


_WALK_SPEED_MPS = 1.33
_WALK_DETOUR_FACTOR = 1.25
_BOARDING_PENALTY_S = 240
_TRANSFER_PENALTY_S = 90
_DWELL_PER_STOP_S = 20
_MAX_ACCESS_WALK_M = 900
_EXTENDED_ACCESS_WALK_M = 1800
_MAX_TRANSFER_WALK_M = 250
_MAX_ALTERNATIVES = 2
_MODE_SPEED_MPS = {
    TransportMode.SUBWAY: 9.7,
    TransportMode.TRAIN: 12.5,
    TransportMode.LIGHT_RAIL: 8.0,
    TransportMode.BUS: 5.5,
    TransportMode.TROLLEYBUS: 5.5,
    TransportMode.TRAM: 5.0,
}
_MODE_LABEL_RU = {
    TransportMode.BUS: "Автобус",
    TransportMode.TROLLEYBUS: "Троллейбус",
    TransportMode.TRAM: "Трамвай",
    TransportMode.SUBWAY: "Метро",
    TransportMode.TRAIN: "Электричка",
    TransportMode.LIGHT_RAIL: "Скоростной трамвай",
}


@dataclass(frozen=True)
class _TransitStop:
    stop_id: str
    name: str
    location: Location


@dataclass(frozen=True)
class _RouteStop:
    stop_id: str
    can_board: bool
    can_alight: bool


@dataclass(frozen=True)
class _TransitRoute:
    route_id: str
    label: str
    mode: TransportMode
    stops: tuple[_RouteStop, ...]
    cumulative_dist_m: tuple[int, ...]
    ref: str | None = None

    @property
    def line(self) -> tuple[TransportMode, str]:
        return self.mode, self.ref or self.label


@dataclass(frozen=True)
class _LegPlan:
    kind: Literal["walk", "ride"]
    from_stop: str | None
    to_stop: str | None
    distance_m: int
    duration_s: int
    route: _TransitRoute | None = None
    board_idx: int = 0
    alight_idx: int = 0


class _TransitGraph:
    def __init__(
        self,
        stops: dict[str, _TransitStop],
        routes: tuple[_TransitRoute, ...],
        routes_by_stop: dict[str, list[tuple[int, int]]],
        transfers: dict[str, list[tuple[str, int]]],
    ) -> None:
        self.stops = stops
        self.routes = routes
        self.routes_by_stop = routes_by_stop
        self.transfers = transfers


def _load_transit_graph(path: Path) -> _TransitGraph:
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as database:
            route_rows = database.execute(
                "SELECT osm_id, tags FROM transit_relations WHERE kind = 'route'"
            ).fetchall()
            member_rows = database.execute(
                """
                SELECT m.relation_id, m.object_id, m.role,
                       o.latitude, o.longitude, o.tags
                FROM transit_members AS m
                JOIN transit_relations AS r ON r.osm_id = m.relation_id
                JOIN objects AS o ON o.osm_id = m.object_id
                WHERE r.kind = 'route'
                ORDER BY m.relation_id, m.position
                """
            ).fetchall()
    except sqlite3.Error:
        raise GeodataProviderError(
            "Could not read transit routes from the OSM SQLite catalog."
        ) from None

    route_meta: dict[str, tuple[str, TransportMode, str | None]] = {}
    for route_id, raw_tags in route_rows:
        tags = json.loads(raw_tags)
        raw_mode = tags.get("route")
        if raw_mode not in {mode.value for mode in TransportMode}:
            continue
        mode = TransportMode(raw_mode)
        ref = tags.get("ref")
        name = tags.get("name") or (
            f"{_MODE_LABEL_RU[mode]} {ref}" if ref else _MODE_LABEL_RU[mode]
        )
        route_meta[route_id] = (name, mode, ref)

    stops: dict[str, _TransitStop] = {}
    grouped_members: dict[str, list[tuple[str, str]]] = {}
    for relation_id, object_id, role, lat, lon, raw_tags in member_rows:
        if relation_id not in route_meta:
            continue
        if role and not role.startswith(("stop", "platform")):
            continue
        if object_id not in stops:
            tags = json.loads(raw_tags)
            stop_name = (
                tags.get("name")
                or tags.get("name:ru")
                or tags.get("ref")
                or object_id
            )
            stops[object_id] = _TransitStop(
                object_id, stop_name, Location(latitude=lat, longitude=lon)
            )
        grouped_members.setdefault(relation_id, []).append((object_id, role))

    routes: list[_TransitRoute] = []
    routes_by_stop: dict[str, list[tuple[int, int]]] = {}
    for relation_id, members in grouped_members.items():
        label, mode, ref = route_meta[relation_id]
        deduped = _dedupe_route_stops(members, stops)
        if len(deduped) < 2:
            continue
        cum_dist = [0]
        for prev, curr in pairwise(deduped):
            seg = straight_line_distance_m(
                stops[prev.stop_id].location, stops[curr.stop_id].location
            )
            cum_dist.append(cum_dist[-1] + seg)
        route_idx = len(routes)
        routes.append(
            _TransitRoute(
                relation_id, label, mode, tuple(deduped), tuple(cum_dist), ref
            )
        )
        for stop_idx, route_stop in enumerate(deduped):
            routes_by_stop.setdefault(route_stop.stop_id, []).append(
                (route_idx, stop_idx)
            )

    transfers = _build_transfer_map(stops)
    return _TransitGraph(stops, tuple(routes), routes_by_stop, transfers)


def _dedupe_route_stops(
    members: list[tuple[str, str]], stops: dict[str, _TransitStop]
) -> list[_RouteStop]:
    result: list[_RouteStop] = []
    for object_id, role in members:
        can_board = "exit_only" not in role
        can_alight = "entry_only" not in role
        stop = stops[object_id]
        if result:
            prev = stops[result[-1].stop_id]
            near_prev = (
                straight_line_distance_m(prev.location, stop.location) <= 90
                or prev.name == stop.name
                and straight_line_distance_m(prev.location, stop.location) <= 200
            )
            if near_prev:
                # Prefer the member carrying a real name over a bare ID.
                chosen_id = (
                    object_id
                    if prev.name == prev.stop_id and stop.name != stop.stop_id
                    else result[-1].stop_id
                )
                result[-1] = _RouteStop(
                    chosen_id,
                    result[-1].can_board or can_board,
                    result[-1].can_alight or can_alight,
                )
                continue
        result.append(_RouteStop(object_id, can_board, can_alight))
    return result


def _build_transfer_map(
    stops: dict[str, _TransitStop],
) -> dict[str, list[tuple[str, int]]]:
    lat_step = math.degrees(_MAX_TRANSFER_WALK_M / EARTH_RADIUS_M)
    buckets: dict[tuple[int, int], list[_TransitStop]] = {}
    for stop in stops.values():
        key = (
            int(stop.location.latitude / lat_step),
            int(stop.location.longitude / (lat_step * 2)),
        )
        buckets.setdefault(key, []).append(stop)

    transfers: dict[str, list[tuple[str, int]]] = {}
    for stop in stops.values():
        bx = int(stop.location.latitude / lat_step)
        by = int(stop.location.longitude / (lat_step * 2))
        neighbors: list[tuple[str, int]] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other in buckets.get((bx + dx, by + dy), ()):
                    if other.stop_id == stop.stop_id:
                        continue
                    dist = straight_line_distance_m(stop.location, other.location)
                    if dist <= _MAX_TRANSFER_WALK_M:
                        neighbors.append((other.stop_id, dist))
        if neighbors:
            transfers[stop.stop_id] = neighbors
    return transfers


class OsmTransitRoutingProvider:
    """Public transit router over OSM SQLite transit relations."""

    attribution = OSM_ATTRIBUTION

    def __init__(
        self, path: Path, *, walk_provider: RoutingProvider | None = None
    ) -> None:
        self._path = path
        self._walk_provider = walk_provider

    @cached_property
    def _graph(self) -> _TransitGraph:
        return _load_transit_graph(self._path)

    def build_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        if options.mode != RouteMode.PUBLIC_TRANSIT:
            raise UnsupportedGeodataFilter(
                "The osm_transit provider supports only public_transit mode."
            )
        graph = self._graph
        if not graph.routes:
            raise GeodataProviderError(
                "No public transit routes were found in the OSM SQLite catalog."
            )

        for radius in (_MAX_ACCESS_WALK_M, _EXTENDED_ACCESS_WALK_M):
            plan = self._plan_transit(graph, origin, destination, radius)
            if plan:
                break
        else:
            raise GeodataProviderError(
                "Could not find an OSM public transit route between these points."
            )

        walks: dict[tuple[Location, Location], Route | None] = {}
        route = self._materialize_route(graph, origin, destination, options, plan, walks)
        for legs in self._alternatives(graph, origin, destination, radius, plan):
            other = self._materialize_route(
                graph, origin, destination, options, legs, walks
            )
            route.alternatives.append(TransitAlternative(
                summary=other.summary,
                total_duration_s=other.total_duration_s,
                walking_distance_m=sum(
                    step.distance_m for step in other.steps if not step.route_name
                ),
                steps=other.steps,
                geometry=other.geometry,
                schematic_edges=other.schematic_edges,
            ))
        return route

    def _alternatives(
        self,
        graph: _TransitGraph,
        origin: Location,
        destination: Location,
        radius: int,
        primary: list[_LegPlan],
    ) -> Iterator[list[_LegPlan]]:
        """Exclude one line at a time so trips can share a transfer leg."""
        type Line = tuple[TransportMode, str]
        type Lines = frozenset[Line]
        excluded: Lines = frozenset()
        tried: set[Lines] = set()
        candidates: dict[tuple[Line, ...], tuple[list[_LegPlan], Lines]] = {}
        plan = primary
        seen = set()
        for _ in range(_MAX_ALTERNATIVES):
            lines = tuple(leg.route.line for leg in plan if leg.route)
            seen.add(lines)
            for line in lines:
                blocked = excluded | {line}
                if blocked in tried:
                    continue
                tried.add(blocked)
                other = self._plan_transit(
                    graph, origin, destination, radius, blocked
                )
                if not other:
                    continue
                key = tuple(leg.route.line for leg in other if leg.route)
                if key not in seen:
                    candidates.setdefault(key, (other, blocked))
            if not candidates:
                return
            best = min(
                candidates,
                key=lambda key: (
                    sum(leg.duration_s for leg in candidates[key][0]), len(key), key,
                ),
            )
            plan, excluded = candidates.pop(best)
            yield plan

    def _plan_transit(
        self,
        graph: _TransitGraph,
        origin: Location,
        destination: Location,
        max_walk_m: int,
        excluded: frozenset[tuple[TransportMode, str]] = frozenset(),
    ) -> list[_LegPlan] | None:
        start_stops = _nearby_stops(graph.stops, origin, max_walk_m)
        end_stops = _nearby_stops(graph.stops, destination, max_walk_m)
        if not start_stops or not end_stops:
            return None

        best_time: dict[str, int] = {}
        parent: dict[str, tuple[str | None, _LegPlan]] = {}
        frontier: set[str] = set()

        for stop_id, dist_m in start_stops:
            walk_s = _estimate_walk_s(dist_m)
            best_time[stop_id] = walk_s
            parent[stop_id] = (
                None,
                _LegPlan("walk", None, stop_id, dist_m, walk_s),
            )
            frontier.add(stop_id)

        for _round in range(3):
            improved: set[str] = set()
            seen_routes: dict[int, int] = {}
            for stop_id in sorted(frontier):
                for route_idx, stop_idx in graph.routes_by_stop.get(stop_id, ()):
                    route = graph.routes[route_idx]
                    if route.line in excluded or not route.stops[stop_idx].can_board:
                        continue
                    prev_idx = seen_routes.get(route_idx)
                    if prev_idx is None or (
                        best_time[stop_id] < best_time[route.stops[prev_idx].stop_id]
                    ):
                        seen_routes[route_idx] = stop_idx

            for route_idx, start_idx in seen_routes.items():
                route = graph.routes[route_idx]
                speed = _MODE_SPEED_MPS[route.mode]
                board_stop = route.stops[start_idx].stop_id
                board_time = best_time[board_stop] + _BOARDING_PENALTY_S
                base_dist = route.cumulative_dist_m[start_idx]

                for end_idx in range(start_idx + 1, len(route.stops)):
                    r_stop = route.stops[end_idx]
                    if not r_stop.can_alight:
                        continue
                    ride_dist = route.cumulative_dist_m[end_idx] - base_dist
                    ride_s = round(ride_dist / speed) + _DWELL_PER_STOP_S * (
                        end_idx - start_idx
                    )
                    arrival = board_time + ride_s
                    if arrival < best_time.get(r_stop.stop_id, 10**9):
                        best_time[r_stop.stop_id] = arrival
                        parent[r_stop.stop_id] = (
                            board_stop,
                            _LegPlan(
                                "ride",
                                board_stop,
                                r_stop.stop_id,
                                ride_dist,
                                ride_s + _BOARDING_PENALTY_S,
                                route=route,
                                board_idx=start_idx,
                                alight_idx=end_idx,
                            ),
                        )
                        improved.add(r_stop.stop_id)

            transfer_improved: set[str] = set()
            for stop_id in sorted(improved):
                arrival = best_time[stop_id]
                for next_id, dist_m in graph.transfers.get(stop_id, ()):
                    walk_s = _estimate_walk_s(dist_m) + _TRANSFER_PENALTY_S
                    if arrival + walk_s < best_time.get(next_id, 10**9):
                        best_time[next_id] = arrival + walk_s
                        parent[next_id] = (
                            stop_id,
                            _LegPlan("walk", stop_id, next_id, dist_m, walk_s),
                        )
                        transfer_improved.add(next_id)
            frontier = improved | transfer_improved
            if not frontier:
                break

        best_end: tuple[int, str, int] | None = None
        for stop_id, dist_m in end_stops:
            if stop_id not in best_time or parent[stop_id][0] is None:
                continue
            total = best_time[stop_id] + _estimate_walk_s(dist_m)
            if best_end is None or total < best_end[0]:
                best_end = (total, stop_id, dist_m)

        if best_end is None:
            return None

        _, stop_id, end_dist_m = best_end
        legs: list[_LegPlan] = [
            _LegPlan(
                "walk",
                stop_id,
                None,
                end_dist_m,
                _estimate_walk_s(end_dist_m),
            )
        ]
        cursor: str | None = stop_id
        while cursor is not None:
            prev_stop, leg = parent[cursor]
            legs.append(leg)
            cursor = prev_stop
        legs.reverse()
        return legs

    def _materialize_route(
        self,
        graph: _TransitGraph,
        origin: Location,
        destination: Location,
        options: RouteOptions,
        legs: list[_LegPlan],
        walks: dict[tuple[Location, Location], Route | None],
    ) -> Route:
        steps: list[RouteStep] = []
        geometry: list[Location] = [origin]
        schematic_edges: list[int] = []

        def add_path(points: Sequence[Location], end: Location) -> None:
            # A gap between two known paths is not a road segment.
            for index, point in enumerate(points):
                if point != geometry[-1]:
                    if index == 0:
                        schematic_edges.append(len(geometry) - 1)
                    geometry.append(point)
            if end != geometry[-1]:
                schematic_edges.append(len(geometry) - 1)
                geometry.append(end)

        total_distance_m = 0
        total_duration_s = 0
        ride_labels: list[str] = []

        for leg in legs:
            if leg.kind == "walk":
                start_loc = (
                    graph.stops[leg.from_stop].location if leg.from_stop else origin
                )
                end_loc = (
                    graph.stops[leg.to_stop].location if leg.to_stop else destination
                )
                target_label = (
                    f"остановки «{graph.stops[leg.to_stop].name}»"
                    if leg.to_stop
                    else "пункта назначения"
                )
                key = (start_loc, end_loc)
                if key not in walks:
                    walks[key] = self._try_walk_leg(start_loc, end_loc)
                walk_route = walks[key]
                add_path(walk_route.geometry if walk_route else [], end_loc)
                if walk_route is not None:
                    total_distance_m += walk_route.total_distance_m
                    total_duration_s += walk_route.total_duration_s
                    if walk_route.steps:
                        steps.extend(walk_route.steps)
                        continue
                    steps.append(
                        RouteStep(
                            instruction=f"Дойдите пешком до {target_label}.",
                            distance_m=walk_route.total_distance_m,
                            duration_s=walk_route.total_duration_s,
                            maneuver_type="walk",
                            transport_mode="pedestrian",
                            location=start_loc,
                        )
                    )
                else:
                    dist_m = round(leg.distance_m * _WALK_DETOUR_FACTOR)
                    total_distance_m += dist_m
                    total_duration_s += leg.duration_s
                    steps.append(
                        RouteStep(
                            instruction=f"Пройдите пешком до {target_label}.",
                            distance_m=dist_m,
                            duration_s=leg.duration_s,
                            maneuver_type="walk",
                            transport_mode="pedestrian",
                            location=start_loc,
                        )
                    )
                continue

            assert leg.route is not None
            board_stop = graph.stops[leg.from_stop]  # type: ignore[index]
            alight_stop = graph.stops[leg.to_stop]  # type: ignore[index]
            stop_count = leg.alight_idx - leg.board_idx
            ride_labels.append(leg.route.label)
            stops = [
                graph.stops[stop.stop_id].location
                for stop in leg.route.stops[leg.board_idx : leg.alight_idx + 1]
            ]
            segments = ride_segments(self._path, leg.route.route_id, stops)
            ride_distance = 0
            for i, segment in enumerate(segments):
                start, end = stops[i], stops[i + 1]
                # Stay on the road at intermediate stops, even if the
                # platform itself is mapped on the sidewalk.
                if segment and i + 1 < len(segments) and segments[i + 1]:
                    add_path(segment, segment[-1])
                else:
                    add_path(segment, end)
                ride_distance += sum(
                    straight_line_distance_m(a, b)
                    for a, b in pairwise(segment or [start, end])
                )
            total_distance_m += ride_distance
            ride_duration = (
                round(ride_distance / _MODE_SPEED_MPS[leg.route.mode])
                + _DWELL_PER_STOP_S * stop_count + _BOARDING_PENALTY_S
            )
            total_duration_s += ride_duration
            steps.append(
                RouteStep(
                    instruction=(
                        f"Сядьте на {leg.route.label} на остановке «{board_stop.name}» "
                        f"и проедьте {stop_count} ост. до «{alight_stop.name}»."
                    ),
                    distance_m=ride_distance,
                    duration_s=ride_duration,
                    maneuver_type="transit",
                    transport_mode=leg.route.mode.value,
                    route_name=leg.route.label,
                    from_stop=board_stop.name,
                    to_stop=alight_stop.name,
                    stop_count=stop_count,
                    location=board_stop.location,
                )
            )

        if not ride_labels:
            summary = "Пеший маршрут"
        else:
            summary = " → ".join(ride_labels)
        warnings = [(
            "Маршрут общественного транспорта построен по топологии маршрутов "
            "OpenStreetMap. Время в пути "
            "оценочное (без расписания и пробок)."
        )]
        if any(
            straight_line_distance_m(geometry[i], geometry[i + 1]) > 50
            for i in schematic_edges
        ):
            warnings.append("Часть пути показана схематично из-за отсутствия геометрии.")
        direct_walk_s = _estimate_walk_s(
            straight_line_distance_m(origin, destination)
        )
        if direct_walk_s < total_duration_s:
            warnings.append(
                "Путь пешком напрямую может быть быстрее поездки с ожиданием транспорта."
            )

        return Route(
            provider="osm_transit",
            mode=RouteMode.PUBLIC_TRANSIT,
            origin=origin,
            destination=destination,
            destination_name=options.destination_name,
            total_distance_m=total_distance_m,
            total_duration_s=total_duration_s,
            summary=summary,
            steps=steps,
            geometry=geometry,
            schematic_edges=schematic_edges,
            warnings=warnings,
            attribution=self.attribution,
        )

    def _try_walk_leg(
        self, start: Location, end: Location
    ) -> Route | None:
        if self._walk_provider is None:
            return None
        try:
            return self._walk_provider.build_route(
                start, end, RouteOptions(mode=RouteMode.WALKING)
            )
        except GeodataProviderError:
            return None


def _nearby_stops(
    stops: dict[str, _TransitStop], point: Location, max_distance_m: int
) -> list[tuple[str, int]]:
    matches = []
    for stop in stops.values():
        dist = straight_line_distance_m(point, stop.location)
        if dist <= max_distance_m:
            matches.append((stop.stop_id, dist))
    return sorted(matches, key=lambda item: item[1])


def _estimate_walk_s(straight_distance_m: int) -> int:
    return round((straight_distance_m * _WALK_DETOUR_FACTOR) / _WALK_SPEED_MPS)
