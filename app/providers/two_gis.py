from collections.abc import Callable
from threading import Lock

import httpx
from pydantic import BaseModel, ValidationError

from app.geodata import (
    GeodataProviderError,
    Location,
    NearbyObject,
    ObjectKind,
    PlaceCategory,
    SearchOptions,
    UnsupportedGeodataFilter,
    straight_line_distance_m,
)

PLACES_URL = "https://catalog.api.2gis.com/3.0/items"
_CATEGORY_QUERIES = {
    PlaceCategory.PHARMACY: "аптека",
    PlaceCategory.CAFE: "кафе",
    PlaceCategory.RESTAURANT: "ресторан",
    PlaceCategory.FAST_FOOD: "быстрое питание",
    PlaceCategory.BAR: "бар",
    PlaceCategory.BAKERY: "пекарня",
    PlaceCategory.SUPERMARKET: "супермаркет",
    PlaceCategory.BOOKSTORE: "книжный магазин",
    PlaceCategory.BANK: "банк",
    PlaceCategory.HOSPITAL: "больница",
    PlaceCategory.CLINIC: "клиника",
    PlaceCategory.HOTEL: "гостиница",
    PlaceCategory.MUSEUM: "музей",
    PlaceCategory.LIBRARY: "библиотека",
    PlaceCategory.FITNESS_CENTRE: "фитнес-клуб",
}
_TWO_GIS_TYPES = {
    ObjectKind.ORGANIZATION: "branch",
    ObjectKind.STOP: "station",
    ObjectKind.PARKING: "parking",
    ObjectKind.BUILDING: "building",
    ObjectKind.STREET: "street",
    ObjectKind.ATTRACTION: "attraction",
}
_KINDS_BY_TYPE = {
    place_type: kind for kind, place_type in _TWO_GIS_TYPES.items()
}
_KINDS_BY_TYPE["station.metro"] = ObjectKind.STOP
_KINDS_BY_TYPE["station_platform"] = ObjectKind.STOP


class _Place(BaseModel):
    id: str
    name: str | None = None
    type: str | None = None
    address_name: str | None = None
    point: Location | None = None


class _PlacesResult(BaseModel):
    items: list[_Place]

class TwoGISError(GeodataProviderError):
    """A 2GIS search failed. Kept for callers of the original search function."""

class TwoGISPlacesProvider:
    def __init__(
        self, api_key: str, *, confirm_request: Callable[[], bool] | None = None
    ) -> None:
        self._api_key = api_key
        self._confirm_request = confirm_request
        self._confirmation_lock = Lock()

    def search_nearby(
        self, origin: Location, options: SearchOptions
    ) -> list[NearbyObject]:
        if options.kind is not None and options.kind not in _TWO_GIS_TYPES:
            raise UnsupportedGeodataFilter(
                f"The 2GIS provider does not support kind '{options.kind}'."
            )
        if options.transport_mode is not None:
            raise UnsupportedGeodataFilter(
                "The 2GIS provider does not support filtering by transit mode."
            )
        query = options.query
        if options.category is not None:
            category_query = _CATEGORY_QUERIES[options.category]
            query = f"{query} {category_query}" if query else category_query
        if query is None and options.kind is None:
            raise ValueError(
                "Provide a search query, place type, or category."
            )
        if query is None and options.radius_m > 2000:
            raise ValueError(
                "Searches by place type alone are limited to a radius of 2000 m."
            )
        if not self._api_key:
            raise TwoGISError("Set 2GIS_API_KEY in .env or the environment.")

        point = f"{origin.longitude},{origin.latitude}"
        params = {
            "key": self._api_key,
            "point": point,
            "location": point,
            "radius": options.radius_m,
            "sort": "distance",
            "page_size": options.limit,
            "fields": "items.point",
        }
        if query is not None:
            params["q"] = query
        if options.kind == ObjectKind.STOP and query is None:
            # Search boarding platforms when the stop name is omitted.
            params["type"] = "station_platform"
        elif options.kind is not None:
            params["type"] = _TWO_GIS_TYPES[options.kind]

        if self._confirm_request is not None:
            with self._confirmation_lock:
                if not self._confirm_request():
                    raise TwoGISError("The 2GIS request was not confirmed.")

        try:
            response = httpx.get(PLACES_URL, params=params, timeout=10.0)
        except httpx.RequestError:
            raise TwoGISError("Could not reach the 2GIS Places API.") from None

        # Read the search status from meta.code even on HTTP 200.
        try:
            payload = response.json()
            meta = payload["meta"]
            code = meta["code"]
        except (ValueError, KeyError, TypeError):
            if not response.is_success:
                raise TwoGISError(
                    f"The 2GIS Places API returned HTTP {response.status_code}."
                ) from None
            raise TwoGISError(
                "The 2GIS Places API returned an unexpected response."
            ) from None

        if response.status_code in (200, 404) and code == 404:
            return []
        if not response.is_success or code != 200:
            status = response.status_code if not response.is_success else code
            if isinstance(status, int):
                raise TwoGISError(
                    f"The 2GIS Places API returned error {status}."
                )
            raise TwoGISError(
                "The 2GIS Places API returned an unexpected status code."
            )

        try:
            places = _PlacesResult.model_validate(payload.get("result")).items
        except ValidationError:
            raise TwoGISError(
                "The 2GIS Places API returned an invalid list of places."
            ) from None

        objects = [
            NearbyObject(
                id=place.id,
                name=place.name,
                kind=(
                    _KINDS_BY_TYPE.get(place.type)
                    if place.type is not None
                    else None
                ),
                address=place.address_name,
                location=place.point,
                straight_line_distance_m=(
                    straight_line_distance_m(origin, place.point)
                    if place.point is not None
                    else None
                ),
            )
            for place in places
        ]
        return [
            item
            for item in objects
            if item.straight_line_distance_m is None
            or item.straight_line_distance_m <= options.radius_m
        ][:options.limit]
