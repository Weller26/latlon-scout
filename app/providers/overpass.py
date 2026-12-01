from typing import Literal

import httpx
from pydantic import BaseModel, TypeAdapter

from app.geodata import (
    GeodataProviderError,
    Location,
    NearbyObject,
    ObjectKind,
    RadiusMeters,
    SearchOptions,
    UnsupportedGeodataFilter,
    straight_line_distance_m,
)
from app.providers.osm import (
    EXCLUDED_ORGANIZATION_TAG_VALUES,
    ORGANIZATION_TAG_VALUES,
    OSM_ATTRIBUTION,
    OSM_RADIUS,
    OsmObject,
    filter_osm_objects,
)

DEFAULT_OVERPASS_URL = "https://overpass.private.coffee/api/interpreter"
_USER_AGENT = "LatLon-Scout/0.1"
_ORGANIZATION_FILTERS = (
    *(f'["{key}"]["{key}"!~"^({"|".join(values)})$"]'
      for key, values in EXCLUDED_ORGANIZATION_TAG_VALUES.items()),
    *(f'["{key}"~"^({"|".join(values)})$"]'
      for key, values in ORGANIZATION_TAG_VALUES.items()),
)


class _OverpassElement(BaseModel):
    type: Literal["node", "way", "relation"]
    id: int
    tags: dict[str, str]
    lat: float | None = None
    lon: float | None = None
    center: Location | None = None


_ELEMENTS = TypeAdapter(list[_OverpassElement])


class OverpassObjectsProvider:
    attribution = OSM_ATTRIBUTION

    def __init__(self, endpoint: str = DEFAULT_OVERPASS_URL) -> None:
        self._endpoint = endpoint

    def search_nearby(
        self, origin: Location, options: SearchOptions
    ) -> list[NearbyObject]:
        if options.kind not in (None, ObjectKind.ORGANIZATION) or (
            options.transport_mode is not None
        ):
            raise UnsupportedGeodataFilter(
                "The Overpass catalog supports organization search only."
            )
        return filter_osm_objects(
            self.collect_objects(
                origin, options.radius_m, kind=ObjectKind.ORGANIZATION
            ),
            options,
        )

    def collect_objects(
        self, origin: Location, radius_m: RadiusMeters,
        *, kind: ObjectKind | None = None, timeout: float = 40.0,
    ) -> list[OsmObject]:
        """Collect all matching OSM records and retain their complete tags."""
        if kind != ObjectKind.ORGANIZATION:
            raise UnsupportedGeodataFilter(
                "Overpass inventory requires kind 'organization'."
            )
        radius_m = OSM_RADIUS.validate_python(radius_m)
        area = f"(around:{radius_m},{origin.latitude},{origin.longitude})"
        selectors = "".join(f"nwr{tags}{area};" for tags in _ORGANIZATION_FILTERS)
        query = f"[out:json][timeout:20];({selectors});out center;"

        try:
            response = httpx.post(
                self._endpoint,
                data={"data": query},
                headers={"User-Agent": _USER_AGENT},
                timeout=timeout,
            )
            response.raise_for_status()
        except httpx.TimeoutException:
            raise GeodataProviderError("The Overpass API timed out.") from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise GeodataProviderError(
                f"The Overpass API returned HTTP {status}."
            ) from None
        except httpx.InvalidURL:
            raise GeodataProviderError("The Overpass URL is invalid.") from None
        except httpx.RequestError:
            raise GeodataProviderError(
                "Could not reach the Overpass API."
            ) from None

        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("The Overpass response is not an object.")
            if payload.get("remark"):
                raise GeodataProviderError(
                    "Overpass reported an incomplete result."
                )
            elements = _ELEMENTS.validate_python(payload["elements"])
            organizations = self._map_organizations(origin, elements)
        except (KeyError, ValueError):
            raise GeodataProviderError(
                "The Overpass API returned invalid organization data."
            ) from None
        return sorted(
            organizations.values(),
            key=lambda item: (
                item.straight_line_distance_m is None,
                item.straight_line_distance_m or 0,
                item.id,
            ),
        )

    @staticmethod
    def _map_organizations(
        origin: Location, elements: list[_OverpassElement]
    ) -> dict[str, OsmObject]:
        organizations = {}
        for element in elements:
            location = element.center
            if element.type == "node":
                location = Location.model_validate(
                    {"lat": element.lat, "lon": element.lon}
                )
            object_id = f"osm:{element.type}:{element.id}"
            distance = (
                straight_line_distance_m(origin, location)
                if location is not None
                else None
            )
            organizations[object_id] = OsmObject.from_tags(
                object_id, element.tags, location, distance
            )
        return organizations
