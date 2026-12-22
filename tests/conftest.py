from __future__ import annotations

import socket
from collections.abc import Sequence
from typing import Any

import httpx
import pytest

from app.geodata import (
    Location,
    NearbyObject,
    ObjectKind,
    RadiusMeters,
    Route,
    RouteMode,
    RouteOptions,
    RouteStep,
    SearchOptions,
    SourceAttribution,
    TaggedObject,
)

_SENSITIVE_AND_PROVIDER_ENV_VARS = (
    "MODEL",
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "2GIS_API_KEY",
    "LANGFUSE_TRACING_ENABLED",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_HOST",
    "LANGFUSE_BASE_URL",
    "OSM_DATA_PROVIDER",
    "OSM_SQLITE_PATH",
    "OSM_GEOJSON_PATH",
    "OSM_ROUTING_ENGINE",
    "OVERPASS_URL",
    "OSRM_URL",
    "VALHALLA_URL",
    "WEB_MAX_2GIS_CALLS_PER_TURN",
)


@pytest.fixture(autouse=True)
def isolate_env_and_block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear sensitive/provider env vars and fail if a test hits the network."""
    for var in _SENSITIVE_AND_PROVIDER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"Unexpected real network call: args={args!r}, kwargs={kwargs!r}")

    monkeypatch.setattr(httpx, "get", _blocked)
    monkeypatch.setattr(httpx, "post", _blocked)
    monkeypatch.setattr(httpx.Client, "send", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


@pytest.fixture
def ekb_origin() -> Location:
    return Location(latitude=56.8389, longitude=60.6057)


@pytest.fixture
def ekb_dest() -> Location:
    return Location(latitude=56.8431, longitude=60.6528)


@pytest.fixture
def sample_attribution() -> SourceAttribution:
    return SourceAttribution("© Test Source", "https://example.org/copyright")


@pytest.fixture
def sample_place(ekb_origin: Location) -> NearbyObject:
    return NearbyObject(
        id="osm:node:1",
        name="Аптека №1",
        kind=ObjectKind.ORGANIZATION,
        address="ул. Ленина, 1",
        location=ekb_origin,
        straight_line_distance_m=120,
    )


@pytest.fixture
def sample_tagged_object(ekb_origin: Location) -> TaggedObject:
    return TaggedObject(
        id="osm:node:2",
        name="Центральный парк",
        kind=ObjectKind.PARK,
        address="ул. Мира, 5",
        location=ekb_origin,
        straight_line_distance_m=250,
        tags={"leisure": "park", "name": "Центральный парк"},
    )


@pytest.fixture
def sample_route(
    ekb_origin: Location,
    ekb_dest: Location,
    sample_attribution: SourceAttribution,
) -> Route:
    return Route(
        provider="osrm",
        mode=RouteMode.WALKING,
        origin=ekb_origin,
        destination=ekb_dest,
        destination_name="Тестовая точка",
        total_distance_m=850,
        total_duration_s=610,
        summary="пр. Ленина",
        steps=[
            RouteStep(
                instruction="Идите по «пр. Ленина».",
                distance_m=850,
                duration_s=610,
                street_name="пр. Ленина",
                maneuver_type="depart",
                transport_mode="walking",
                location=ekb_origin,
            )
        ],
        geometry=[ekb_origin, ekb_dest],
        warnings=["Тестовое предупреждение"],
        attribution=sample_attribution,
    )


class FakeGeodataProvider:
    def __init__(
        self,
        items: Sequence[NearbyObject] = (),
        *,
        error: Exception | None = None,
        attribution: SourceAttribution | None = None,
    ) -> None:
        self._items = list(items)
        self._error = error
        self.attribution = attribution
        self.calls: list[tuple[Location, SearchOptions]] = []

    def search_nearby(
        self, origin: Location, options: SearchOptions
    ) -> list[NearbyObject]:
        self.calls.append((origin, options))
        if self._error is not None:
            raise self._error
        return list(self._items)


class FakeInventoryProvider(FakeGeodataProvider):
    def __init__(
        self,
        items: Sequence[TaggedObject] = (),
        *,
        error: Exception | None = None,
        attribution: SourceAttribution | None = None,
    ) -> None:
        super().__init__(items, error=error, attribution=attribution)
        self._tagged_items = list(items)
        self.inventory_calls: list[tuple[Location, int, ObjectKind | None]] = []

    def collect_objects(
        self,
        origin: Location,
        radius_m: RadiusMeters,
        *,
        kind: ObjectKind | None = None,
    ) -> Sequence[TaggedObject]:
        self.inventory_calls.append((origin, radius_m, kind))
        if self._error is not None:
            raise self._error
        return list(self._tagged_items)


class FakeRoutingProvider:
    def __init__(
        self,
        route: Route | None = None,
        *,
        error: Exception | None = None,
        attribution: SourceAttribution | None = None,
    ) -> None:
        self._route = route
        self._error = error
        self.attribution = attribution
        self.calls: list[tuple[Location, Location, RouteOptions]] = []

    def build_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        self.calls.append((origin, destination, options))
        if self._error is not None:
            raise self._error
        assert self._route is not None
        return self._route


def make_http_response(
    status_code: int = 200,
    json_body: Any = None,
    *,
    text: str | None = None,
    method: str = "GET",
    url: str = "https://example.test/api",
) -> httpx.Response:
    """Create a synthetic httpx.Response bound to a dummy Request."""
    request = httpx.Request(method, url)
    if text is not None:
        return httpx.Response(status_code, text=text, request=request)
    return httpx.Response(status_code, json=json_body, request=request)
