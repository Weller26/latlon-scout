from types import SimpleNamespace
from unittest.mock import MagicMock

from app.agent.tools import (
    build_collect_objects_tool,
    build_find_nearby_tool,
    build_live_transit_tool,
    build_route_tool,
    build_tools,
)
from app.geodata import (
    GeodataProviderError,
    Location,
    NearbyObject,
    ObjectKind,
    Route,
    SourceAttribution,
    TaggedObject,
    TransportMode,
    UnsupportedGeodataFilter,
)
from app.providers.ettu.models import (
    RealtimeVehicle,
    TransitArrivalsResult,
    VehicleArrival,
)
from tests.conftest import (
    FakeGeodataProvider,
    FakeInventoryProvider,
    FakeRoutingProvider,
)


def _runtime(context: Location | None) -> SimpleNamespace:
    return SimpleNamespace(context=context)


def test_find_nearby_tool_requires_location(sample_place: NearbyObject) -> None:
    tool = build_find_nearby_tool(FakeGeodataProvider([sample_place]), "osm_sqlite")
    result = tool.func(runtime=_runtime(None), query="аптека")
    assert "location is missing" in result["error"]


def test_find_nearby_tool_returns_objects_and_attribution(
    ekb_origin: Location,
    sample_place: NearbyObject,
    sample_attribution: SourceAttribution,
) -> None:
    provider = FakeGeodataProvider([sample_place], attribution=sample_attribution)
    tool = build_find_nearby_tool(provider, "osm_sqlite")
    result = tool.func(runtime=_runtime(ekb_origin), query="аптека")
    assert result["provider"] == "osm_sqlite"
    assert result["attribution"] == sample_attribution.text
    assert result["objects"][0]["id"] == sample_place.id


def test_find_nearby_tool_maps_unsupported_filter_error_code(
    ekb_origin: Location,
) -> None:
    provider = FakeGeodataProvider(error=UnsupportedGeodataFilter("no mode"))
    tool = build_find_nearby_tool(provider, "2gis")
    result = tool.func(runtime=_runtime(ekb_origin), query="кафе")
    assert result["error_code"] == "unsupported_filter"
    assert result["provider"] == "2gis"


def test_collect_objects_tool_success_and_missing_location(
    ekb_origin: Location,
    sample_tagged_object: TaggedObject,
    sample_attribution: SourceAttribution,
) -> None:
    provider = FakeInventoryProvider(
        [sample_tagged_object], attribution=sample_attribution
    )
    tool = build_collect_objects_tool(provider, "osm_sqlite")
    assert "error" in tool.func(runtime=_runtime(None))

    result = tool.func(
        runtime=_runtime(ekb_origin), radius_m=500, kind=ObjectKind.PARK
    )
    assert result["count"] == 1
    assert result["objects"][0]["id"] == sample_tagged_object.id


def test_route_tool_formats_route_and_handles_error(
    ekb_origin: Location, ekb_dest: Location, sample_route: Route
) -> None:
    tool = build_route_tool(FakeRoutingProvider(sample_route), "osrm")
    result = tool.func(
        runtime=_runtime(ekb_origin),
        destination_lat=ekb_dest.latitude,
        destination_lon=ekb_dest.longitude,
        destination_name="Тестовая точка",
    )
    assert result["total_distance_text"] == "850 м"
    assert result["total_duration_text"] == "10 мин"
    assert result["steps"][0]["step"] == 1

    failing = build_route_tool(
        FakeRoutingProvider(error=GeodataProviderError("down")), "osrm"
    )
    error = failing.func(
        runtime=_runtime(ekb_origin),
        destination_lat=ekb_dest.latitude,
        destination_lon=ekb_dest.longitude,
    )
    assert error == {"provider": "osrm", "error": "down"}


def test_live_transit_tool_formats_eta_and_unsupported_city(
    ekb_origin: Location,
) -> None:
    vehicle = RealtimeVehicle(
        board_num="101",
        route="18",
        mode=TransportMode.TRAM,
        location=ekb_origin,
        velocity_kmh=0.0,
        position_description="У остановки Металлургов",
        distance_from_user_m=50,
        gps_age_s=5,
        atime_local="12:00:00",
        on_route=True,
    )
    provider = MagicMock()
    provider.get_transit_status.return_value = TransitArrivalsResult(
        mode=TransportMode.TRAM,
        route="18",
        observed_at="2026-12-22T12:00:00+05:00",
        arrivals=[
            VehicleArrival(
                vehicle=vehicle,
                target_stop_name="Металлургов",
                stops_away=0,
                distance_along_route_m=10,
                eta_s=0,
            )
        ],
        vehicles=[vehicle],
    )
    tool = build_live_transit_tool(provider)
    result = tool.func(runtime=_runtime(ekb_origin), mode="tram", route_number="18")
    assert result["arrivals"][0]["eta_text"] == "уже на остановке"

    provider.get_transit_status.side_effect = GeodataProviderError(
        "ETTU live transit works only for Yekaterinburg."
    )
    err = tool.func(runtime=_runtime(ekb_origin), mode="tram")
    assert err["error_code"] == "unsupported_city"


def test_build_tools_includes_only_available_capabilities(
    sample_place: NearbyObject,
    sample_tagged_object: TaggedObject,
    sample_route: Route,
) -> None:
    basic = build_tools(FakeGeodataProvider([sample_place]), "2gis")
    assert [t.name for t in basic] == ["find_nearby"]

    full = build_tools(
        FakeInventoryProvider([sample_tagged_object]),
        "osm_sqlite",
        routing_provider=FakeRoutingProvider(sample_route),
        live_transit_provider=MagicMock(),
    )
    assert [t.name for t in full] == [
        "find_nearby",
        "collect_nearby_objects",
        "build_route",
        "get_ekb_live_transit",
    ]
