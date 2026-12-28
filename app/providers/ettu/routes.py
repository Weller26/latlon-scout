from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from app.geodata import Location, TransportMode, straight_line_distance_m
from app.providers.ettu.geometry import (
    angular_diff_deg,
    compass_bearing_deg,
    normalize_route_ref,
    normalize_stop_name,
    project_point_to_segment,
    significant_tokens,
)
from app.providers.ettu.history import with_bearing
from app.providers.ettu.models import (
    AT_STOP_DISTANCE_M,
    AT_STOP_T_THRESHOLD,
    CONFIRMED_BEARING_DIFF_DEG,
    DWELL_PER_STOP_S,
    MAX_FALLBACK_BEARING_DIFF_DEG,
    MAX_MATCH_DISTANCE_M,
    MODE_LABEL_RU,
    MODE_SPEED_MPS,
    ParsedVehicle,
    RealtimeVehicle,
    RouteDirection,
    RouteStop,
    SegmentMatch,
    VehicleArrival,
)

logger = logging.getLogger(__name__)


def load_mode_routes(
    path: Path, mode: TransportMode
) -> dict[str, tuple[RouteDirection, ...]]:
    """Load ordered stop sequences for all routes of a mode from OSM SQLite."""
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
        logger.warning("Failed to read transit routes from SQLite catalog=%s", path)
        return {}

    meta: dict[str, tuple[str, str, str]] = {}
    for relation_id, raw_tags in route_rows:
        try:
            tags = json.loads(raw_tags)
        except ValueError:
            continue
        if tags.get("route") != mode.value:
            continue
        ref = str(tags.get("ref") or "").strip()
        if not ref:
            continue
        label = str(tags.get("name") or f"{MODE_LABEL_RU[mode]} {ref}").strip()
        from_name = str(tags.get("from") or "").strip()
        to_name = str(tags.get("to") or "").strip()
        direction = (
            f"{from_name} → {to_name}"
            if from_name and to_name
            else (f"до «{to_name}»" if to_name else label)
        )
        meta[relation_id] = (ref, label, direction)

    grouped_stops: dict[str, list[RouteStop]] = {}
    grouped_platforms: dict[str, list[RouteStop]] = {}
    for relation_id, object_id, role, lat, lon, raw_tags in member_rows:
        if relation_id not in meta:
            continue
        is_stop = role.startswith("stop")
        is_platform = role.startswith("platform")
        if not is_stop and not is_platform:
            continue
        try:
            tags = json.loads(raw_tags)
        except ValueError:
            continue
        stop_name = str(
            tags.get("name") or tags.get("name:ru") or tags.get("ref") or object_id
        ).strip()
        entry = RouteStop(
            stop_id=object_id,
            name=stop_name,
            location=Location(latitude=lat, longitude=lon),
            normalized_name=normalize_stop_name(stop_name),
        )
        if is_stop:
            grouped_stops.setdefault(relation_id, []).append(entry)
        else:
            grouped_platforms.setdefault(relation_id, []).append(entry)

    routes_by_ref: dict[str, list[RouteDirection]] = {}
    for relation_id, (ref, label, direction) in meta.items():
        # Prefer stop nodes (placed on tracks/road centerline) over offset platforms.
        raw_stops = grouped_stops.get(relation_id) or grouped_platforms.get(relation_id)
        if not raw_stops:
            continue
        deduped = _dedupe_stops(raw_stops)
        if len(deduped) < 2:
            continue
        cum_dist = [0]
        for prev, curr in zip(deduped, deduped[1:]):
            cum_dist.append(
                cum_dist[-1] + straight_line_distance_m(prev.location, curr.location)
            )
        if direction == label:
            direction = f"{deduped[0].name} → {deduped[-1].name}"
        routes_by_ref.setdefault(normalize_route_ref(ref), []).append(
            RouteDirection(
                relation_id=relation_id,
                ref=ref,
                mode=mode,
                name=label,
                direction_label=direction,
                stops=tuple(deduped),
                cumulative_dist_m=tuple(cum_dist),
            )
        )
    return {ref: tuple(items) for ref, items in routes_by_ref.items()}


def resolve_target_stops(
    directions: tuple[RouteDirection, ...],
    origin: Location,
    stop_name: str | None,
) -> dict[str, int]:
    """Resolve target stop index per route direction by name or proximity."""
    matches: dict[str, int] = {}
    if stop_name is None or not stop_name.strip():
        for direction in directions:
            nearest_idx = min(
                range(len(direction.stops)),
                key=lambda idx: straight_line_distance_m(
                    origin, direction.stops[idx].location
                ),
            )
            matches[direction.relation_id] = nearest_idx
        return matches

    query_norm = normalize_stop_name(stop_name)
    query_tokens = significant_tokens(query_norm)
    for direction in directions:
        scored: list[tuple[int, int, int]] = []
        for idx, stop in enumerate(direction.stops):
            score = _stop_match_score(query_norm, query_tokens, stop.normalized_name)
            if score == 0:
                continue
            dist = straight_line_distance_m(origin, stop.location)
            scored.append((score, -dist, idx))
        if scored:
            scored.sort(reverse=True)
            matches[direction.relation_id] = scored[0][2]
    return matches


def match_vehicle_to_directions(
    vehicle: ParsedVehicle,
    directions: tuple[RouteDirection, ...],
) -> SegmentMatch | None:
    """Project a vehicle onto the best matching route direction and segment."""
    candidates: list[SegmentMatch] = []
    nearest = MAX_MATCH_DISTANCE_M
    bearing = vehicle.compass_bearing_deg
    for direction in directions:
        stops = direction.stops
        for idx, (first, second) in enumerate(zip(stops, stops[1:])):
            start, end = first.location, second.location
            t, dist_m = project_point_to_segment(vehicle.location, start, end)
            if dist_m > MAX_MATCH_DISTANCE_M or start == end:
                continue
            nearest = min(nearest, dist_m)
            angle = compass_bearing_deg(start, end)
            diff = angular_diff_deg(bearing, angle) if bearing is not None else None
            if diff is not None and diff > MAX_FALLBACK_BEARING_DIFF_DEG:
                continue
            candidates.append(
                SegmentMatch(
                    direction=direction,
                    seg_idx=idx,
                    t=t,
                    dist_to_route_m=dist_m,
                    seg_bearing_deg=angle,
                    bearing_diff_deg=diff,
                    direction_confirmed=(
                        vehicle.bearing_confirmed
                        and diff is not None
                        and diff <= CONFIRMED_BEARING_DIFF_DEG
                    ),
                )
            )

    # Do not snap to a distant parallel segment just because its bearing fits.
    nearby = [m for m in candidates if m.dist_to_route_m <= nearest + 35]
    if not nearby or (bearing is None and nearest > AT_STOP_DISTANCE_M):
        return None
    aligned = [
        m for m in nearby if m.bearing_diff_deg is not None
        and m.bearing_diff_deg <= CONFIRMED_BEARING_DIFF_DEG
    ]
    choices = aligned or nearby
    best = min(choices, key=_match_rank)
    for other in choices:
        if other is best or other.dist_to_route_m > best.dist_to_route_m + 20:
            continue
        if other.direction is best.direction and abs(other.seg_idx - best.seg_idx) == 1:
            if angular_diff_deg(other.seg_bearing_deg, best.seg_bearing_deg) < 60:
                continue
        if (other.bearing_diff_deg or 0) - (best.bearing_diff_deg or 0) < 20:
            # Shared tracks, a crossing or an ambiguous fork.
            return None
    return best


def _is_loop(direction: RouteDirection) -> bool:
    stops = direction.stops
    return len(stops) > 2 and stops[0].stop_id == stops[-1].stop_id


def orient_vehicle(
    vehicle: ParsedVehicle, directions: tuple[RouteDirection, ...]
) -> ParsedVehicle:
    """Keep physical heading separate from the ordered OSM stop sequence."""
    if not directions:
        return vehicle
    match = match_vehicle_to_directions(vehicle, directions)
    if match is None:
        return vehicle
    stops = match.direction.stops
    idx = match.seg_idx + 1
    distance = straight_line_distance_m(vehicle.location, stops[idx].location)
    at_end = distance <= AT_STOP_DISTANCE_M
    if at_end and match.t >= 0.5:
        idx += 1
        if idx == len(stops):
            if _is_loop(match.direction):
                idx = 1
            elif not vehicle.velocity_kmh:
                # An incoming heading at a terminus cannot predict the return trip.
                return vehicle
    if vehicle.compass_bearing_deg is None:
        vehicle = with_bearing(vehicle, match.seg_bearing_deg, "route")
    return replace(
        vehicle, match=match, next_stop=stops[idx].name if idx < len(stops) else None
    )


def compute_arrival(
    vehicle: RealtimeVehicle,
    match: SegmentMatch,
    target_idx: int,
) -> VehicleArrival | None:
    """Estimate arrival distance, stop count, and ETA to a target stop index."""
    stops = match.direction.stops
    cum_dist = match.direction.cumulative_dist_m
    target_stop = stops[target_idx]

    dist_to_target = straight_line_distance_m(vehicle.location, target_stop.location)
    if _is_loop(match.direction) and target_idx == len(stops) - 1:
        target_idx = 0
    if match.seg_idx == target_idx and (
        match.t <= AT_STOP_T_THRESHOLD or dist_to_target <= AT_STOP_DISTANCE_M
    ):
        return VehicleArrival(
            vehicle=vehicle,
            target_stop_name=target_stop.name,
            stops_away=0,
            distance_along_route_m=dist_to_target,
            eta_s=0,
        )
    wraps = match.seg_idx >= target_idx
    if wraps and not _is_loop(match.direction):
        return None

    seg_len = cum_dist[match.seg_idx + 1] - cum_dist[match.seg_idx]
    remaining_on_seg = round(seg_len * (1.0 - match.t))
    distance_m = remaining_on_seg + (cum_dist[target_idx] - cum_dist[match.seg_idx + 1])
    stops_away = target_idx - match.seg_idx
    if wraps:
        distance_m += cum_dist[-1]
        stops_away += len(stops) - 1

    if dist_to_target <= AT_STOP_DISTANCE_M and stops_away == 1:
        stops_away = 0
        distance_m = min(distance_m, dist_to_target)

    speed_mps = MODE_SPEED_MPS[vehicle.mode]
    travel_s = round(distance_m / speed_mps) + max(0, stops_away - 1) * DWELL_PER_STOP_S
    eta_s = 0 if stops_away == 0 else max(1, travel_s - vehicle.gps_age_s)
    return VehicleArrival(
        vehicle=vehicle,
        target_stop_name=target_stop.name,
        stops_away=stops_away,
        distance_along_route_m=distance_m,
        eta_s=eta_s,
    )


def describe_position(location: Location, match: SegmentMatch) -> str:
    """Return a human-readable Russian description of a matched vehicle position."""
    from_stop = match.direction.stops[match.seg_idx]
    to_stop = match.direction.stops[match.seg_idx + 1]
    if (
        match.t <= AT_STOP_T_THRESHOLD
        or straight_line_distance_m(location, from_stop.location) <= AT_STOP_DISTANCE_M
    ):
        return f"на остановке «{from_stop.name}»"
    if straight_line_distance_m(location, to_stop.location) <= AT_STOP_DISTANCE_M:
        return f"на остановке «{to_stop.name}»"
    if match.t >= 1.0 - AT_STOP_T_THRESHOLD:
        return f"подъезжает к остановке «{to_stop.name}»"
    return f"между остановками «{from_stop.name}» и «{to_stop.name}»"


def _dedupe_stops(stops: list[RouteStop]) -> list[RouteStop]:
    deduped: list[RouteStop] = []
    for stop in stops:
        if deduped:
            prev = deduped[-1]
            dist_m = straight_line_distance_m(prev.location, stop.location)
            if dist_m <= 50 or (
                prev.normalized_name == stop.normalized_name and dist_m <= 200
            ):
                continue
        deduped.append(stop)
    return deduped


def _stop_match_score(
    query_norm: str, query_tokens: set[str], stop_norm: str
) -> int:
    if not query_norm or not stop_norm:
        return 0
    if query_norm == stop_norm:
        return 4
    stop_tokens = significant_tokens(stop_norm)
    if query_tokens and stop_tokens and query_tokens == stop_tokens:
        return 3
    if query_norm in stop_norm or stop_norm in query_norm:
        return 2
    if query_tokens and stop_tokens and query_tokens.issubset(stop_tokens):
        return 1
    return 0


def _match_rank(match: SegmentMatch) -> tuple[float, float]:
    # Prefer close proximity to the route while breaking ties by heading alignment.
    return (match.dist_to_route_m, match.bearing_diff_deg or 0.0)
