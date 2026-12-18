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

DEFAULT_OSRM_BASE_URL = "https://routing.openstreetmap.de"
_USER_AGENT = "LatLon-Scout/0.1"
_FOSSGIS_PROFILES = {
    RouteMode.WALKING: ("routed-foot", "foot"),
    RouteMode.DRIVING: ("routed-car", "driving"),
    RouteMode.CYCLING: ("routed-bike", "bike"),
}
_MODIFIER_TEXT = {
    "uturn": "развернитесь",
    "sharp right": "резко поверните направо",
    "right": "поверните направо",
    "slight right": "возьмите правее",
    "straight": "двигайтесь прямо",
    "slight left": "возьмите левее",
    "left": "поверните налево",
    "sharp left": "резко поверните налево",
}


class _OsrmGeometry(BaseModel):
    type: str
    coordinates: list[list[float]]


class _OsrmManeuver(BaseModel):
    type: str
    modifier: str | None = None
    location: list[float] | None = None
    exit: int | None = None


class _OsrmStep(BaseModel):
    distance: float
    duration: float
    name: str = ""
    mode: str | None = None
    maneuver: _OsrmManeuver


class _OsrmLeg(BaseModel):
    distance: float
    duration: float
    summary: str = ""
    steps: list[_OsrmStep] = []


class _OsrmRoute(BaseModel):
    distance: float
    duration: float
    geometry: _OsrmGeometry
    legs: list[_OsrmLeg]


class _OsrmResponse(BaseModel):
    code: str
    message: str | None = None
    routes: list[_OsrmRoute] = []


class OsrmRoutingProvider:
    """Route builder backed by an OSRM HTTP API over OpenStreetMap data."""

    attribution = OSM_ATTRIBUTION

    def __init__(self, base_url: str | None = None) -> None:
        raw = base_url if base_url is not None else os.getenv("OSRM_URL", "")
        self._base_url = raw.strip().rstrip("/") or DEFAULT_OSRM_BASE_URL

    def build_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        if options.mode not in _FOSSGIS_PROFILES:
            raise UnsupportedGeodataFilter(
                f"The OSRM provider does not support mode '{options.mode}'."
            )

        url = self._route_url(origin, destination, options.mode)
        params = {
            "steps": "true",
            "geometries": "geojson",
            "overview": "full",
            "alternatives": "false",
        }
        try:
            response = httpx.get(
                url, params=params, headers={"User-Agent": _USER_AGENT}, timeout=15.0
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise GeodataProviderError("The OSRM API timed out.") from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise GeodataProviderError(
                f"The OSRM API returned HTTP {status}."
            ) from None
        except httpx.InvalidURL:
            raise GeodataProviderError("The OSRM URL is invalid.") from None
        except httpx.RequestError:
            raise GeodataProviderError("Could not reach the OSRM API.") from None

        try:
            payload = _OsrmResponse.model_validate(response.json())
        except (ValueError, ValidationError):
            raise GeodataProviderError(
                "The OSRM API returned invalid route data."
            ) from None

        if payload.code != "Ok" or not payload.routes:
            detail = payload.message or payload.code
            raise GeodataProviderError(f"OSRM could not build a route: {detail}.")

        route_data = payload.routes[0]
        geometry = [
            Location(latitude=coord[1], longitude=coord[0])
            for coord in route_data.geometry.coordinates
            if len(coord) >= 2
        ]
        steps = [
            _to_route_step(step, options.mode)
            for leg in route_data.legs
            for step in leg.steps
        ]
        summary = ", ".join(
            leg.summary for leg in route_data.legs if leg.summary
        ) or "Маршрут по дорожной сети OpenStreetMap (OSRM)"

        return Route(
            provider="osrm",
            mode=options.mode,
            origin=origin,
            destination=destination,
            destination_name=options.destination_name,
            total_distance_m=round(route_data.distance),
            total_duration_s=round(route_data.duration),
            summary=summary,
            steps=steps,
            geometry=geometry,
            attribution=self.attribution,
        )

    def _route_url(
        self, origin: Location, destination: Location, mode: RouteMode
    ) -> str:
        routed_dir, profile = _FOSSGIS_PROFILES[mode]
        coords = (
            f"{origin.longitude},{origin.latitude};"
            f"{destination.longitude},{destination.latitude}"
        )
        if "routing.openstreetmap.de" in self._base_url:
            return f"{self._base_url}/{routed_dir}/route/v1/{profile}/{coords}"
        return f"{self._base_url}/route/v1/{profile}/{coords}"


def _to_route_step(step: _OsrmStep, mode: RouteMode) -> RouteStep:
    maneuver = step.maneuver
    location = (
        Location(latitude=maneuver.location[1], longitude=maneuver.location[0])
        if maneuver.location and len(maneuver.location) >= 2
        else None
    )
    return RouteStep(
        instruction=_format_instruction(step, mode),
        distance_m=round(step.distance),
        duration_s=round(step.duration),
        street_name=step.name or None,
        maneuver_type=maneuver.type,
        transport_mode=step.mode or mode.value,
        location=location,
    )


def _format_instruction(step: _OsrmStep, mode: RouteMode) -> str:
    maneuver_type = step.maneuver.type
    modifier = step.maneuver.modifier
    street = f" на «{step.name}»" if step.name else ""
    along = f" по «{step.name}»" if step.name else ""
    action = _MODIFIER_TEXT.get(modifier or "", "двигайтесь прямо")

    if maneuver_type == "depart":
        verb = "Идите" if mode == RouteMode.WALKING else "Начните движение"
        return f"{verb}{along}."
    if maneuver_type == "arrive":
        return "Вы прибыли в пункт назначения."
    if maneuver_type in ("roundabout", "rotary"):
        exit_num = step.maneuver.exit
        exit_text = f", съезд {exit_num}" if exit_num else ""
        return f"На круговом движении выполните съезд{exit_text}{street}."
    if maneuver_type == "fork":
        return f"На развилке {action}{street}."
    if maneuver_type == "end of road":
        return f"В конце дороги {action}{street}."
    if maneuver_type == "new name":
        return f"Продолжайте движение{along}."
    if maneuver_type == "continue":
        return f"Продолжайте движение ({action}){along}."
    return f"{action.capitalize()}{street}."
