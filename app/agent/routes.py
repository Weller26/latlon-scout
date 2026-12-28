from app.geodata import (
    GeodataProviderError,
    Location,
    ObjectInventoryProvider,
    ObjectKind,
    Route,
    RouteMode,
    RouteOptions,
    RoutingProvider,
    TaggedObject,
    straight_line_distance_m,
)
from app.providers.overpass import OverpassObjectsProvider

_LANDMARK_RADIUS_M = 45
_LARGE_LANDMARK_RADIUS_M = 150
_LARGE_TYPES = {
    "stadium", "arena", "university", "mall",
    "train_station", "cathedral",
}
_DISTINCTIVE_TYPES = _LARGE_TYPES | {
    "museum", "theatre", "cinema", "library", "church", "mosque",
    "synagogue", "townhall", "monument", "tower", "castle",
}
_MAX_LANDMARKS = 6
_LANDMARK_KINDS = {
    ObjectKind.BUILDING, ObjectKind.ORGANIZATION, ObjectKind.ATTRACTION,
    ObjectKind.PARK, ObjectKind.STATION,
}


def prefer_faster_transit(provider: RoutingProvider, walk: Route) -> Route:
    """Compare a long walk to one actual transit itinerary."""
    if walk.total_duration_s < 15 * 60:
        return walk
    try:
        transit = provider.build_route(
            walk.origin, walk.destination,
            RouteOptions(
                mode=RouteMode.PUBLIC_TRANSIT,
                destination_name=walk.destination_name,
            ),
        )
    except (GeodataProviderError, ValueError):
        return walk
    if transit.total_duration_s < walk.total_duration_s and any(
        step.from_stop and step.to_stop and step.route_name
        for step in transit.steps
    ):
        return transit
    return walk


def _landmark_points(route: Route) -> list[tuple[int, Location]]:
    """Sample separated maneuver starts and points on long walking legs."""
    points: list[tuple[int, Location]] = []
    cursor = 0
    for index, step in enumerate(route.steps, 1):
        if not step.distance_m or step.route_name:
            continue
        start = step.location or (route.origin if index == 1 else None)
        if start is None:
            continue
        if not points or straight_line_distance_m(points[-1][1], start) >= 80:
            points.append((index, start))
        if step.distance_m < 200 or route.mode == RouteMode.PUBLIC_TRANSIT:
            continue
        try:
            cursor = route.geometry.index(start, cursor)
        except ValueError:
            continue
        remaining = step.distance_m / 2
        for pos in range(cursor + 1, len(route.geometry)):
            previous = route.geometry[pos - 1]
            current = route.geometry[pos]
            length = straight_line_distance_m(previous, current)
            if length < remaining:
                remaining -= length
                continue
            fraction = remaining / length
            lat, lon = previous.latitude, previous.longitude
            midpoint = Location(
                latitude=lat + fraction * (current.latitude - lat),
                longitude=lon + fraction * (current.longitude - lon),
            )
            points.append((index, midpoint))
            break
    return points


def _landmark_type(item: TaggedObject) -> str | None:
    for key in ("leisure", "building", "amenity", "tourism", "historic", "shop"):
        value = item.tags.get(key)
        if value in _DISTINCTIVE_TYPES:
            return value
    return item.tags.get("shop") or item.tags.get("amenity")


def _landmark_rank(item: TaggedObject) -> tuple[int, int]:
    category = _landmark_type(item)
    distance = item.straight_line_distance_m or 0
    if category in _DISTINCTIVE_TYPES or item.kind in {
        ObjectKind.ATTRACTION, ObjectKind.STATION, ObjectKind.PARK,
    }:
        return 0, distance
    if item.name and item.kind == ObjectKind.BUILDING:
        return 1, distance
    if "brand" in item.tags or category in {"kiosk", "newsagent", "atm"}:
        return 4, distance
    return (2 if item.name else 3), distance


def route_landmarks(
    route: Route, catalog: ObjectInventoryProvider | None,
) -> dict[int, list[dict]]:
    if catalog is None or route.mode == RouteMode.DRIVING:
        return {}
    points = _landmark_points(route)
    if isinstance(catalog, OverpassObjectsProvider) and points:
        points = [points[len(points) // 2]]
    elif len(points) > _MAX_LANDMARKS:
        points = [
            points[round(i * (len(points) - 1) / (_MAX_LANDMARKS - 1))]
            for i in range(_MAX_LANDMARKS)
        ]
    landmarks: dict[int, list[dict]] = {}
    used = {route.destination_name}
    for index, point in points:
        try:
            if isinstance(catalog, OverpassObjectsProvider):
                nearby = catalog.collect_objects(
                    point, _LANDMARK_RADIUS_M, kind=ObjectKind.ORGANIZATION,
                    timeout=4.0,
                )
            else:
                nearby = catalog.collect_objects(point, _LARGE_LANDMARK_RADIUS_M)
        except (GeodataProviderError, ValueError):
            break
        candidates = []
        for item in nearby:
            if item.kind not in _LANDMARK_KINDS:
                continue
            if (
                (item.straight_line_distance_m or 0) > _LANDMARK_RADIUS_M
                and _landmark_type(item) not in _LARGE_TYPES
            ):
                continue
            candidates.append(item)
        for item in sorted(candidates, key=_landmark_rank):
            label = item.name or item.address
            if not label or label in used:
                continue
            if not item.name and item.kind != ObjectKind.BUILDING:
                continue
            used.add(label)
            start = route.steps[index - 1].location or route.origin
            landmarks.setdefault(index, []).append({
                "name": item.name,
                "kind": item.kind.value,
                "category": _landmark_type(item),
                "address": item.address,
                "near": "start" if point == start else "along",
                "distance_from_path_m": item.straight_line_distance_m,
            })
            break
    return landmarks
