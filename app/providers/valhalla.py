import os

import httpx
from pydantic import BaseModel, ValidationError

from app.geodata import (
    GeodataProviderError,
    Location,
    Route,
    RouteMode,
    RouteOptions,
    RouteStep,
    UnsupportedGeodataFilter,
)
from app.providers.osm import OSM_ATTRIBUTION

DEFAULT_VALHALLA_URL = "https://valhalla1.openstreetmap.de/route"
_USER_AGENT = "LatLon-Scout/0.1"
_COSTING_BY_MODE = {
    RouteMode.WALKING: "pedestrian",
    RouteMode.DRIVING: "auto",
    RouteMode.CYCLING: "bicycle",
}


class _ValhallaSummary(BaseModel):
    length: float
    time: float


class _ValhallaManeuver(BaseModel):
    type: int
    instruction: str
    street_names: list[str] = []
    time: float
    length: float
    begin_shape_index: int | None = None
    travel_mode: str | None = None


class _ValhallaLeg(BaseModel):
    summary: _ValhallaSummary
    maneuvers: list[_ValhallaManeuver]
    shape: str


class _ValhallaTrip(BaseModel):
    summary: _ValhallaSummary
    legs: list[_ValhallaLeg]


class _ValhallaResponse(BaseModel):
    trip: _ValhallaTrip


class ValhallaRoutingProvider:
    """Route builder backed by a Valhalla HTTP API over OpenStreetMap data."""

    attribution = OSM_ATTRIBUTION

    def __init__(self, endpoint: str | None = None) -> None:
        raw = endpoint if endpoint is not None else os.getenv("VALHALLA_URL", "")
        self._endpoint = raw.strip() or DEFAULT_VALHALLA_URL

    def build_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        costing = _COSTING_BY_MODE.get(options.mode)
        if costing is None:
            raise UnsupportedGeodataFilter(
                f"The Valhalla provider does not support mode '{options.mode}'."
            )

        body = {
            "locations": [
                {"lat": origin.latitude, "lon": origin.longitude},
                {"lat": destination.latitude, "lon": destination.longitude},
            ],
            "costing": costing,
            "directions_options": {"language": "ru-RU", "units": "kilometers"},
        }
        try:
            response = httpx.post(
                self._endpoint,
                json=body,
                headers={"User-Agent": _USER_AGENT},
                timeout=15.0,
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise GeodataProviderError("The Valhalla API timed out.") from None
        except httpx.HTTPStatusError as exc:
            detail = _extract_error_message(exc.response)
            suffix = f": {detail}" if detail else ""
            raise GeodataProviderError(
                f"The Valhalla API returned HTTP {exc.response.status_code}{suffix}."
            ) from None
        except httpx.InvalidURL:
            raise GeodataProviderError("The Valhalla URL is invalid.") from None
        except httpx.RequestError:
            raise GeodataProviderError("Could not reach the Valhalla API.") from None

        try:
            trip = _ValhallaResponse.model_validate(response.json()).trip
        except (ValueError, ValidationError):
            raise GeodataProviderError(
                "The Valhalla API returned invalid route data."
            ) from None

        geometry: list[Location] = []
        steps: list[RouteStep] = []
        street_summary: list[str] = []

        for leg in trip.legs:
            leg_points = decode_polyline(leg.shape, precision=6)
            if geometry and leg_points and geometry[-1] == leg_points[0]:
                geometry.extend(leg_points[1:])
            else:
                geometry.extend(leg_points)

            for maneuver in leg.maneuvers:
                step_loc = None
                if (
                    maneuver.begin_shape_index is not None
                    and 0 <= maneuver.begin_shape_index < len(leg_points)
                ):
                    step_loc = leg_points[maneuver.begin_shape_index]
                street_name = ", ".join(maneuver.street_names) or None
                if street_name and street_name not in street_summary:
                    street_summary.append(street_name)
                steps.append(
                    RouteStep(
                        instruction=maneuver.instruction,
                        distance_m=round(maneuver.length * 1000),
                        duration_s=round(maneuver.time),
                        street_name=street_name,
                        maneuver_type=str(maneuver.type),
                        transport_mode=maneuver.travel_mode or costing,
                        location=step_loc,
                    )
                )

        summary = (
            ", ".join(street_summary[:4])
            or "Маршрут по дорожной сети OpenStreetMap (Valhalla)"
        )
        return Route(
            provider="valhalla",
            mode=options.mode,
            origin=origin,
            destination=destination,
            destination_name=options.destination_name,
            total_distance_m=round(trip.summary.length * 1000),
            total_duration_s=round(trip.summary.time),
            summary=summary,
            steps=steps,
            geometry=geometry,
            attribution=self.attribution,
        )


def decode_polyline(encoded: str, *, precision: int = 6) -> list[Location]:
    """Decode an encoded polyline string into WGS84 coordinates."""
    factor = 10**precision
    points: list[Location] = []
    index = 0
    lat = 0
    lon = 0
    length = len(encoded)

    while index < length:
        for is_lon in (False, True):
            shift = 0
            result = 0
            while index < length:
                byte = ord(encoded[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += delta
            else:
                lat += delta
        points.append(
            Location(
                latitude=max(-90.0, min(90.0, lat / factor)),
                longitude=max(-180.0, min(180.0, lon / factor)),
            )
        )
    return points


def _extract_error_message(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return None
