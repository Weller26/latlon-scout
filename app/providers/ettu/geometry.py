from __future__ import annotations

import math
import re

from app.geodata import Location, UnsupportedGeodataFilter, straight_line_distance_m

_YEKATERINBURG_CENTER = Location(latitude=56.8389, longitude=60.6057)
_YEKATERINBURG_MAX_RADIUS_M = 45_000
_COMPASS_LABELS_RU = (
    "на север",
    "на северо-восток",
    "на восток",
    "на юго-восток",
    "на юг",
    "на юго-запад",
    "на запад",
    "на северо-запад",
)
_NOISE_STOP_TOKENS = frozenset(
    {
        "остановка",
        "ост",
        "улица",
        "ул",
        "проспект",
        "пр",
        "прт",
        "переулок",
        "пер",
        "бульвар",
        "бул",
        "б-р",
        "станция",
        "ст",
    }
)
_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)


def ettu_course_to_bearing(course_deg: float) -> float:
    """Convert ETTU map.ettu.ru course angle to compass bearing (0=N, 90=E)."""
    return (course_deg + 90.0) % 360.0


def ensure_in_yekaterinburg(location: Location) -> None:
    """Raise UnsupportedGeodataFilter when location is outside Yekaterinburg area."""
    distance_m = straight_line_distance_m(location, _YEKATERINBURG_CENTER)
    if distance_m > _YEKATERINBURG_MAX_RADIUS_M:
        raise UnsupportedGeodataFilter(
            "Live transit tracking is available only for Yekaterinburg "
            "(ETTU covers buses, trams and trolleybuses within Yekaterinburg)."
        )


def project_point_to_segment(
    point: Location, start: Location, end: Location
) -> tuple[float, float]:
    """Project a point onto a segment and return (parameter t, distance in meters)."""
    cos_lat = math.cos(math.radians((start.latitude + end.latitude) / 2.0))
    px = (point.longitude - start.longitude) * cos_lat
    py = point.latitude - start.latitude
    dx = (end.longitude - start.longitude) * cos_lat
    dy = end.latitude - start.latitude
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq == 0:
        return 0.0, float(straight_line_distance_m(point, start))
    t = max(0.0, min(1.0, (px * dx + py * dy) / seg_len_sq))
    closest = Location(
        latitude=start.latitude + t * dy,
        longitude=start.longitude + (t * dx) / cos_lat,
    )
    return t, float(straight_line_distance_m(point, closest))


def compass_bearing_deg(start: Location, end: Location) -> float:
    """Compute compass bearing from start to end (0=N, 90=E)."""
    phi1 = math.radians(start.latitude)
    phi2 = math.radians(end.latitude)
    delta_lon = math.radians(end.longitude - start.longitude)
    x = math.sin(delta_lon) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(
        delta_lon
    )
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def angular_diff_deg(first: float, second: float) -> float:
    """Return smallest absolute difference between two angles in degrees."""
    return abs(((first - second + 180.0) % 360.0) - 180.0)


def bearing_to_compass_ru(bearing_deg: float) -> str:
    """Format a compass bearing as a Russian cardinal/intercardinal direction."""
    idx = int((bearing_deg + 22.5) // 45) % 8
    return _COMPASS_LABELS_RU[idx]


def normalize_route_ref(ref: str) -> str:
    return ref.strip().casefold()


def normalize_stop_name(name: str) -> str:
    cleaned = name.casefold().replace("ё", "е")
    return " ".join(_TOKEN_RE.findall(cleaned))


def significant_tokens(normalized_name: str) -> set[str]:
    tokens = set(normalized_name.split())
    filtered = {token for token in tokens if token not in _NOISE_STOP_TOKENS}
    return filtered or tokens


def toward_center(location: Location, bearing: float | None) -> bool | None:
    """Compare local motion to the city center, without inferring a destination."""
    center = _YEKATERINBURG_CENTER
    if bearing is None or straight_line_distance_m(location, center) < 300:
        return None
    diff = angular_diff_deg(bearing, compass_bearing_deg(location, center))
    if 60 < diff < 120:
        return None
    return diff <= 60
