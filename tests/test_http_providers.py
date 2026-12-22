import httpx
import pytest

from app.geodata import (
    GeodataProviderError,
    Location,
    ObjectKind,
    PlaceCategory,
    RouteMode,
    RouteOptions,
    SearchOptions,
    TransportMode,
    UnsupportedGeodataFilter,
)
from app.providers.osrm import OsrmRoutingProvider
from app.providers.overpass import OverpassObjectsProvider
from app.providers.two_gis import TwoGISPlacesProvider
from app.providers.two_gis_routing import TwoGISRoutingProvider
from app.providers.valhalla import ValhallaRoutingProvider, decode_polyline
from tests.conftest import make_http_response


class TestTwoGISPlacesProvider:
    def test_rejects_unsupported_kind_and_transport_mode(
        self, ekb_origin: Location
    ) -> None:
        provider = TwoGISPlacesProvider("fake-key", confirm_request=lambda: True)
        with pytest.raises(UnsupportedGeodataFilter):
            provider.search_nearby(ekb_origin, SearchOptions(kind=ObjectKind.PARK))
        with pytest.raises(UnsupportedGeodataFilter):
            provider.search_nearby(
                ekb_origin,
                SearchOptions(kind=ObjectKind.STOP, transport_mode=TransportMode.TRAM),
            )

    def test_validates_query_radius_and_key(self, ekb_origin: Location) -> None:
        provider = TwoGISPlacesProvider("fake-key", confirm_request=lambda: True)
        with pytest.raises(ValueError, match="Provide a search query"):
            provider.search_nearby(ekb_origin, SearchOptions())
        with pytest.raises(ValueError, match="limited to a radius of 2000"):
            provider.search_nearby(
                ekb_origin, SearchOptions(kind=ObjectKind.PARKING, radius_m=2500)
            )

        no_key = TwoGISPlacesProvider("", confirm_request=lambda: True)
        with pytest.raises(GeodataProviderError, match="2GIS_API_KEY"):
            no_key.search_nearby(ekb_origin, SearchOptions(query="аптека"))

    def test_requires_confirmation_before_request(
        self, ekb_origin: Location
    ) -> None:
        provider = TwoGISPlacesProvider("fake-key", confirm_request=lambda: False)
        with pytest.raises(GeodataProviderError, match="not confirmed"):
            provider.search_nearby(ekb_origin, SearchOptions(query="кафе"))

    def test_maps_items_and_filters_by_radius(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        captured: dict = {}

        def fake_get(url: str, *, params: dict, timeout: float) -> httpx.Response:
            captured["url"] = url
            captured["params"] = params
            return make_http_response(
                200,
                {
                    "meta": {"code": 200},
                    "result": {
                        "items": [
                            {
                                "id": "1",
                                "name": "Близкая аптека",
                                "type": "branch",
                                "address_name": "Ленина 1",
                                "point": {
                                    "lat": ekb_origin.latitude,
                                    "lon": ekb_origin.longitude,
                                },
                            },
                            {
                                "id": "2",
                                "name": "Далёкая аптека",
                                "type": "branch",
                                "point": {"lat": 57.0, "lon": 60.6},
                            },
                        ]
                    },
                },
            )

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = TwoGISPlacesProvider("fake-key", confirm_request=lambda: True)
        results = provider.search_nearby(
            ekb_origin, SearchOptions(category=PlaceCategory.PHARMACY, radius_m=500)
        )
        assert captured["params"]["q"] == "аптека"
        assert [item.id for item in results] == ["1"]
        assert results[0].kind == ObjectKind.ORGANIZATION

    def test_handles_meta_404_as_empty_list(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        monkeypatch.setattr(
            httpx,
            "get",
            lambda *a, **kw: make_http_response(200, {"meta": {"code": 404}}),
        )
        provider = TwoGISPlacesProvider("fake-key", confirm_request=lambda: True)
        assert provider.search_nearby(ekb_origin, SearchOptions(query="нет")) == []

    def test_handles_network_and_meta_errors(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        provider = TwoGISPlacesProvider("fake-key", confirm_request=lambda: True)

        def fail(*args, **kwargs):
            raise httpx.ConnectError("boom")

        monkeypatch.setattr(httpx, "get", fail)
        with pytest.raises(GeodataProviderError, match="Could not reach"):
            provider.search_nearby(ekb_origin, SearchOptions(query="кафе"))

        monkeypatch.setattr(
            httpx,
            "get",
            lambda *a, **kw: make_http_response(200, {"meta": {"code": 403}}),
        )
        with pytest.raises(GeodataProviderError, match="error 403"):
            provider.search_nearby(ekb_origin, SearchOptions(query="кафе"))


class TestTwoGISRoutingProvider:
    def test_requires_key_and_confirmation(
        self, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        with pytest.raises(GeodataProviderError, match="2GIS_API_KEY"):
            TwoGISRoutingProvider("").build_route(ekb_origin, ekb_dest, RouteOptions())
        with pytest.raises(GeodataProviderError, match="not confirmed"):
            TwoGISRoutingProvider(
                "fake-key", confirm_request=lambda: False
            ).build_route(ekb_origin, ekb_dest, RouteOptions())

    def test_builds_global_driving_route_with_wkt_geometry(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        captured: dict = {}

        def fake_post(url: str, *, params: dict, json: dict, timeout: float):
            captured["json"] = json
            return make_http_response(
                200,
                {
                    "status": "OK",
                    "result": [
                        {
                            "total_distance": 1200,
                            "total_duration": 300,
                            "maneuvers": [
                                {
                                    "type": "start",
                                    "comment": "Начните движение",
                                    "outcoming_path": {
                                        "distance": 1200,
                                        "duration": 300,
                                        "names": ["пр. Ленина"],
                                        "geometry": [
                                            {"selection": "LINESTRING(60.6057 56.8389, 60.6528 56.8431)"}
                                        ],
                                    },
                                }
                            ],
                        }
                    ],
                },
                method="POST",
                url=url,
            )

        monkeypatch.setattr(httpx, "post", fake_post)
        provider = TwoGISRoutingProvider("fake-key", confirm_request=lambda: True)
        route = provider.build_route(
            ekb_origin, ekb_dest, RouteOptions(mode=RouteMode.DRIVING)
        )
        assert captured["json"]["traffic_mode"] == "jam"
        assert route.provider == "2gis"
        assert route.total_distance_m == 1200
        assert len(route.geometry) == 2
        assert route.summary == "пр. Ленина"

    def test_builds_public_transit_route(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        monkeypatch.setattr(
            httpx,
            "post",
            lambda url, **kw: make_http_response(
                200,
                [
                    {
                        "total_distance": 2500,
                        "total_duration": 900,
                        "movements": [
                            {
                                "type": "tram",
                                "distance": 2000,
                                "moving_duration": 600,
                                "waiting_duration": 180,
                                "routes": [{"name": "Трамвай 18"}],
                                "platforms": [
                                    {"name": "Ост. А", "lat": 56.83, "lon": 60.60},
                                    {"name": "Ост. Б", "lat": 56.84, "lon": 60.65},
                                ],
                            }
                        ],
                    }
                ],
                method="POST",
                url=url,
            ),
        )
        provider = TwoGISRoutingProvider("fake-key", confirm_request=lambda: True)
        route = provider.build_route(
            ekb_origin, ekb_dest, RouteOptions(mode=RouteMode.PUBLIC_TRANSIT)
        )
        assert route.mode == RouteMode.PUBLIC_TRANSIT
        assert route.summary == "Трамвай 18"
        assert route.steps[0].from_stop == "Ост. А"
        assert route.steps[0].to_stop == "Ост. Б"
        assert route.steps[0].duration_s == 780


class TestOsrmRoutingProvider:
    def test_rejects_public_transit(
        self, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        provider = OsrmRoutingProvider()
        with pytest.raises(UnsupportedGeodataFilter):
            provider.build_route(
                ekb_origin, ekb_dest, RouteOptions(mode=RouteMode.PUBLIC_TRANSIT)
            )

    def test_maps_route_and_uses_custom_base_url(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        captured: dict = {}

        def fake_get(url: str, *, params: dict, headers: dict, timeout: float):
            captured["url"] = url
            return make_http_response(
                200,
                {
                    "code": "Ok",
                    "routes": [
                        {
                            "distance": 500.4,
                            "duration": 360.2,
                            "geometry": {
                                "type": "LineString",
                                "coordinates": [
                                    [60.6057, 56.8389],
                                    [60.6528, 56.8431],
                                ],
                            },
                            "legs": [
                                {
                                    "distance": 500.4,
                                    "duration": 360.2,
                                    "summary": "ул. Ленина",
                                    "steps": [
                                        {
                                            "distance": 500.4,
                                            "duration": 360.2,
                                            "name": "ул. Ленина",
                                            "maneuver": {
                                                "type": "depart",
                                                "location": [60.6057, 56.8389],
                                            },
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
                url=url,
            )

        monkeypatch.setattr(httpx, "get", fake_get)
        provider = OsrmRoutingProvider(base_url="https://osrm.example.test/")
        route = provider.build_route(ekb_origin, ekb_dest, RouteOptions())
        assert captured["url"].startswith("https://osrm.example.test/route/v1/foot/")
        assert route.provider == "osrm"
        assert route.total_distance_m == 500
        assert route.steps[0].instruction == "Идите по «ул. Ленина»."

    def test_handles_timeout_and_non_ok_code(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        provider = OsrmRoutingProvider()

        def timeout(*args, **kwargs):
            raise httpx.ReadTimeout("timeout")

        monkeypatch.setattr(httpx, "get", timeout)
        with pytest.raises(GeodataProviderError, match="timed out"):
            provider.build_route(ekb_origin, ekb_dest, RouteOptions())

        monkeypatch.setattr(
            httpx,
            "get",
            lambda url, **kw: make_http_response(
                200, {"code": "NoRoute", "message": "Impossible route"}, url=url
            ),
        )
        with pytest.raises(GeodataProviderError, match="Impossible route"):
            provider.build_route(ekb_origin, ekb_dest, RouteOptions())


class TestValhallaRoutingProvider:
    def test_decode_polyline_origin(self) -> None:
        # Encoded (0.0, 0.0) with precision 6 is "??"
        points = decode_polyline("??", precision=6)
        assert len(points) == 1
        assert points[0].latitude == 0.0
        assert points[0].longitude == 0.0

    def test_rejects_public_transit(
        self, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        with pytest.raises(UnsupportedGeodataFilter):
            ValhallaRoutingProvider().build_route(
                ekb_origin, ekb_dest, RouteOptions(mode=RouteMode.PUBLIC_TRANSIT)
            )

    def test_maps_response_and_handles_http_error(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        provider = ValhallaRoutingProvider(endpoint="https://valhalla.example.test/route")
        monkeypatch.setattr(
            httpx,
            "post",
            lambda url, **kw: make_http_response(
                200,
                {
                    "trip": {
                        "summary": {"length": 1.5, "time": 900},
                        "legs": [
                            {
                                "summary": {"length": 1.5, "time": 900},
                                "shape": "??",
                                "maneuvers": [
                                    {
                                        "type": 1,
                                        "instruction": "Идите на север.",
                                        "street_names": ["ул. Мира"],
                                        "time": 900,
                                        "length": 1.5,
                                        "begin_shape_index": 0,
                                    }
                                ],
                            }
                        ],
                    }
                },
                method="POST",
                url=url,
            ),
        )
        route = provider.build_route(ekb_origin, ekb_dest, RouteOptions())
        assert route.provider == "valhalla"
        assert route.total_distance_m == 1500
        assert route.summary == "ул. Мира"

        monkeypatch.setattr(
            httpx,
            "post",
            lambda url, **kw: make_http_response(
                400, {"error": "No path found"}, method="POST", url=url
            ),
        )
        with pytest.raises(GeodataProviderError, match="No path found"):
            provider.build_route(ekb_origin, ekb_dest, RouteOptions())


class TestOverpassObjectsProvider:
    def test_rejects_non_organization_queries(self, ekb_origin: Location) -> None:
        provider = OverpassObjectsProvider()
        with pytest.raises(UnsupportedGeodataFilter):
            provider.search_nearby(ekb_origin, SearchOptions(kind=ObjectKind.PARK))
        with pytest.raises(UnsupportedGeodataFilter):
            provider.collect_objects(ekb_origin, 500, kind=ObjectKind.PARK)

    def test_maps_sorts_and_handles_remark(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        provider = OverpassObjectsProvider()
        monkeypatch.setattr(
            httpx,
            "post",
            lambda url, **kw: make_http_response(
                200,
                {
                    "elements": [
                        {
                            "type": "node",
                            "id": 10,
                            "lat": ekb_origin.latitude + 0.002,
                            "lon": ekb_origin.longitude,
                            "tags": {"amenity": "cafe", "name": "Дальнее"},
                        },
                        {
                            "type": "way",
                            "id": 20,
                            "center": {
                                "lat": ekb_origin.latitude,
                                "lon": ekb_origin.longitude,
                            },
                            "tags": {"amenity": "cafe", "name": "Ближнее"},
                        },
                    ]
                },
                method="POST",
                url=url,
            ),
        )
        results = provider.search_nearby(
            ekb_origin, SearchOptions(category=PlaceCategory.CAFE)
        )
        assert [item.id for item in results] == ["osm:way:20", "osm:node:10"]

        monkeypatch.setattr(
            httpx,
            "post",
            lambda url, **kw: make_http_response(
                200, {"remark": "runtime error: timeout", "elements": []}, method="POST", url=url
            ),
        )
        with pytest.raises(GeodataProviderError, match="incomplete result"):
            provider.collect_objects(ekb_origin, 500, kind=ObjectKind.ORGANIZATION)
