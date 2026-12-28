import socket
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from app.agent.tools import build_live_transit_tool
from app.geodata import GeodataProviderError, Location, TransportMode
from app.providers.ettu import (
    EttuRealtimeTransitProvider,
    RawSnapshot,
    ettu_course_to_bearing,
    parse_ettu_snapshot,
)
from app.providers.ettu.client import YEKATERINBURG_TZ
from app.providers.ettu.models import RouteDirection, RouteStop
from app.providers.ettu.routes import orient_vehicle
from app.web.map_picker import render_interactive_map

TRAM = TransportMode.TRAM
START = datetime(2026, 5, 1, 12, tzinfo=YEKATERINBURG_TZ)
ORIGIN = Location(latitude=56.84, longitude=60.61)


def snapshot(seconds: int, **fields: object) -> RawSnapshot:
    now = START + timedelta(seconds=seconds)
    board = {
        "ATIME": now.strftime("%Y-%m-%d %H:%M:%S"),
        "DEV_ID": "12",
        "BOARD_NUM": "812",
        "LAT": ORIGIN.latitude,
        "LON": ORIGIN.longitude,
        "ON_ROUTE": "1",
        "ROUTE": "14",
        **fields,
    }
    return RawSnapshot({"error": {"code": 0}, "vehicles": [board]}, now)


@pytest.mark.parametrize(
    "course,expected", list(enumerate([90, 135, 180, 225, 270, 315, 0, 45]))
)
def test_course(course: int, expected: int) -> None:
    assert ettu_course_to_bearing(course * 45) == expected


@pytest.mark.parametrize(
    "fields,bearing,confirmed",
    [
        ({"COURSE": 0, "VELOCITY": 15}, 90, True),
        ({"COURSE": 0}, 90, False),
        ({"COURSE": 270, "VELOCITY": 15}, 0, True),
        ({"COURSE": 270}, None, False),
        ({"COURSE": None}, None, False),
        ({"VELOCITY": 10}, None, False),
        ({"COURSE": -1, "VELOCITY": 8}, None, False),
    ],
)
def test_course_confidence(fields: dict, bearing: int | None, confirmed: bool) -> None:
    raw = snapshot(0, **fields)
    vehicle = parse_ettu_snapshot(raw.payload, reference_time=START).vehicles[0]
    assert vehicle.compass_bearing_deg == bearing
    assert vehicle.bearing_confirmed is confirmed


def test_history_and_agent_without_osm(tmp_path: Path) -> None:
    fetch = Mock(side_effect=[
        snapshot(0, COURSE=270, VELOCITY=15),
        snapshot(10, COURSE=270, LAT=56.84002),
        snapshot(10, COURSE=270, LAT=56.84002),
        snapshot(20, COURSE=90, VELOCITY=14),
        snapshot(30, COURSE=270, ROUTE="15"),
        snapshot(40, COURSE=270, ROUTE="14"),
        snapshot(50, COURSE=0, VELOCITY=12),
        snapshot(200, COURSE=270),
        snapshot(240, COURSE=270),
    ])
    provider = EttuRealtimeTransitProvider(
        catalog_path=tmp_path / "missing", fetcher=fetch, cache_ttl_s=0
    )
    tool = build_live_transit_tool(provider)
    assert provider.get_active_snapshot(TRAM).vehicles[0].bearing_confirmed
    item = tool.func(SimpleNamespace(context=ORIGIN))["vehicles"][0]
    assert item["heading_ru"] == "на север"
    assert item["bearing_source"] == "history"
    assert not item["bearing_confirmed"]
    assert item["next_stop"] is None
    assert provider.get_active_snapshot(TRAM).vehicles[0].compass_bearing_deg == 0
    assert provider.get_active_snapshot(TRAM).vehicles[0].compass_bearing_deg == 180
    for _ in range(2):
        assert provider.get_active_snapshot(TRAM).vehicles[0].heading_ru is None
    assert provider.get_active_snapshot(TRAM).vehicles[0].bearing_confirmed
    assert provider.get_active_snapshot(TRAM).vehicles[0].bearing_source == "history"
    assert provider.get_active_snapshot(TRAM).vehicles[0].heading_ru is None
    assert fetch.call_count == 9


def test_gps_noise_displacement_and_stale_fix(tmp_path: Path) -> None:
    provider = EttuRealtimeTransitProvider(
        catalog_path=tmp_path / "missing",
        fetcher=Mock(side_effect=[
            snapshot(0), snapshot(10, LAT=56.84002),
            snapshot(20, LAT=56.8405, VELOCITY=15),
            snapshot(30, LAT=56.8401, COURSE=270),
            snapshot(400, ATIME="2026-05-01 12:00:00", COURSE=0, VELOCITY=15),
        ]),
    )
    for _ in range(2):
        assert provider.get_active_snapshot(TRAM).vehicles[0].heading_ru is None
    north = provider.get_active_snapshot(TRAM).vehicles[0]
    assert north.bearing_source == "gps" and north.compass_bearing_deg == 0
    south = provider.get_active_snapshot(TRAM).vehicles[0]
    assert south.heading_ru == "на юг" and not south.bearing_confirmed
    assert not provider.get_active_snapshot(TRAM).vehicles


def direction(names: str) -> RouteDirection:
    longitudes = {"A": 60.605, "B": 60.615, "C": 60.625}
    stops = tuple(
        RouteStop(
            name, name, Location(latitude=56.84, longitude=longitudes[name]), name.lower()
        )
        for name in names
    )
    return RouteDirection(
        names, "14", TRAM, names, f"{names[0]} → {names[-1]}", stops,
        tuple(i * 610 for i in range(len(stops))),
    )


def test_route_ambiguity_and_fallback() -> None:
    raw = parse_ettu_snapshot(snapshot(0).payload, reference_time=START).vehicles[0]
    east, west = direction("ABC"), direction("CBA")
    assert orient_vehicle(raw, (east, west)).match is None
    inferred = orient_vehicle(raw, (east,))
    assert inferred.next_stop == "B" and inferred.bearing_source == "route"
    assert not inferred.bearing_confirmed and not inferred.match.direction_confirmed


def test_direction_and_arrivals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "catalog"
    path.touch()
    routes = Mock(return_value={"14": (direction("ABC"), direction("CBA"))})
    monkeypatch.setattr("app.providers.ettu.provider.load_mode_routes", routes)
    provider = EttuRealtimeTransitProvider(
        catalog_path=path, cache_ttl_s=0,
        fetcher=Mock(side_effect=[
            snapshot(0, COURSE=0, VELOCITY=10),
            snapshot(10, COURSE=270),
            snapshot(20, COURSE=180, VELOCITY=15),
        ]),
    )
    for confirmed in (True, False):
        result = provider.get_transit_status(ORIGIN, route_number="14", stop_name="C")
        vehicle = result.vehicles[0]
        assert vehicle.direction_label == "A → C"
        assert vehicle.direction_confirmed is confirmed
        assert vehicle.target_status == "ahead" and vehicle.next_stop == "B"
        assert result.arrivals[0].eta_s == 203
    result = provider.get_transit_status(ORIGIN, route_number="14", stop_name="C")
    assert result.vehicles[0].target_status == "passed"
    assert result.vehicles[0].next_stop == "A"
    assert not result.arrivals
    routes.assert_called_once()


def test_toggle_and_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    def response(base_url: str, mode: TransportMode, *, timeout_s: float) -> RawSnapshot:
        if mode == TransportMode.BUS:
            return bus_snapshot(451)
        return snapshot(0, COURSE=0, VELOCITY=20)

    fetch = Mock(side_effect=response)
    monkeypatch.setattr("app.providers.ettu.provider.fetch_http_snapshot", fetch)
    monkeypatch.setattr("app.providers.ettu.provider.configured_sqlite_path",
                        lambda: Path("/missing-catalog"))
    app = AppTest.from_string(
        "from app.web.transit import render_transit_controls\n"
        "render_transit_controls()"
    ).run()
    app.button[0].click().run()
    assert not app.exception and fetch.call_count == 3
    assert app.toggle[0].value
    app.multiselect[0].select("14").run()
    app.toggle[0].set_value(False).run()
    assert fetch.call_count == 3
    assert app.multiselect[2].options == ["64"]
    app.multiselect[2].select("64").run()
    assert fetch.call_count == 3
    fetch.side_effect = lambda url, mode, **kw: (
        bus_snapshot(360) if mode == TransportMode.BUS else snapshot(10, ROUTE="15")
    )
    app.button[0].click().run()
    assert not app.exception and fetch.call_count == 6
    assert not app.toggle[0].value and app.multiselect[0].value == ["14"]
    assert app.multiselect[2].value == ["64"]


def test_terminus_and_reversal() -> None:
    routes = (direction("ABC"), direction("CBA"))
    stopped = snapshot(0, LON=60.625, COURSE=0)
    raw = parse_ettu_snapshot(stopped.payload, reference_time=START).vehicles[0]
    assert orient_vehicle(raw, routes).next_stop is None
    departing = snapshot(0, LON=60.625, COURSE=180, VELOCITY=12)
    raw = parse_ettu_snapshot(departing.payload, reference_time=START).vehicles[0]
    vehicle = orient_vehicle(raw, routes)
    assert vehicle.next_stop == "B" and vehicle.match.direction.ref == "14"
    assert vehicle.match.direction.direction_label == "C → A"


def test_loop_arrival(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "loop"
    path.touch()
    loop = direction("ABCA")
    monkeypatch.setattr(
        "app.providers.ettu.provider.load_mode_routes",
        lambda path, mode: {"14": (loop,)},
    )
    provider = EttuRealtimeTransitProvider(
        catalog_path=path,
        fetcher=Mock(return_value=snapshot(0, LON=60.62, COURSE=180, VELOCITY=10)),
    )
    result = provider.get_transit_status(ORIGIN, route_number="14", stop_name="B")
    assert result.vehicles[0].next_stop == "A"
    assert result.arrivals[0].stops_away == 2
    assert result.arrivals[0].eta_s > 0


def test_history_isolated_by_mode_and_device(tmp_path: Path) -> None:
    provider = EttuRealtimeTransitProvider(
        catalog_path=tmp_path / "missing",
        fetcher=Mock(side_effect=[
            snapshot(0, COURSE=0, VELOCITY=12),
            snapshot(10, COURSE=270),
            snapshot(20, COURSE=270, DEV_ID="13"),
        ]),
    )
    provider.get_active_snapshot(TRAM)
    trolley = provider.get_active_snapshot(TransportMode.TROLLEYBUS)
    assert trolley.vehicles[0].bearing_source is None
    assert provider.get_active_snapshot(TRAM).vehicles[0].bearing_source is None


def test_map_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    component = Mock(return_value=None)
    monkeypatch.setattr("app.web.map_picker._get_map_component", lambda: component)
    raw = snapshot(0, COURSE=0)
    vehicle = parse_ettu_snapshot(raw.payload, reference_time=START).vehicles[0]
    visible = [(TRAM, orient_vehicle(vehicle, (direction("ABC"),)))]
    render_interactive_map(ORIGIN, vehicles=visible)
    before = component.call_args.kwargs["data"]
    assert before["showDirection"] is True
    render_interactive_map(ORIGIN, vehicles=visible, show_direction=False)
    after = component.call_args.kwargs["data"]
    assert after == {**before, "showDirection": False}
    marker = after["vehicles"][0]
    assert marker["bearing"] == 90 and marker["speed"] == 0
    assert not marker["bearingConfirmed"] and not marker["directionConfirmed"]
    assert marker["direction"] == "A → C" and marker["nextStop"] == "B"


def bus_snapshot(course: int | None) -> RawSnapshot:
    position = {
        "pe": 1834,
        "route": "64",
        "route_id": 2,
        "latitude": ORIGIN.latitude,
        "longitude": ORIGIN.longitude,
        "course": course,
        "update_time": START.strftime("%Y-%m-%d %H:%M:%S"),
    }
    return RawSnapshot({"status": "OK", "coo": [position]}, START)


@pytest.mark.parametrize("course,expected", [(451, 91), (360, 0), (270, 270), (None, None)])
def test_bus_feed(tmp_path: Path, course: int | None, expected: int | None) -> None:
    fetch = Mock(return_value=bus_snapshot(course))
    provider = EttuRealtimeTransitProvider(
        catalog_path=tmp_path / "missing", fetcher=fetch
    )
    bus = provider.get_active_snapshot(TransportMode.BUS).vehicles[0]
    assert bus.route == "64" and bus.board_num == "1834"
    assert bus.compass_bearing_deg == expected and bus.velocity_kmh is None
    result = build_live_transit_tool(provider).func(
        SimpleNamespace(context=ORIGIN), mode="bus", route_number="64"
    )
    assert result["vehicles"][0]["velocity_kmh"] is None
    assert "стоит" not in result["vehicles"][0]["position_description"]
    assert fetch.call_count == 1


def test_bus_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    get = Mock()
    get.return_value.json.return_value = {"status": "ERROR", "coo": []}
    get.return_value.headers = {}
    monkeypatch.setattr("httpx.get", get)
    provider = EttuRealtimeTransitProvider(
        base_url="https://example.org", catalog_path=tmp_path / "missing"
    )
    with pytest.raises(GeodataProviderError):
        provider.get_active_snapshot(TransportMode.BUS)
    assert get.call_args.args == ("https://example.org/api/bus/coo.php",)
    assert get.call_args.kwargs["params"] is None


def test_transit_failure_details(monkeypatch: pytest.MonkeyPatch) -> None:
    def failed_request(url: str, **kwargs: object) -> httpx.Response:
        if "tram" in url:
            raise httpx.ConnectError("private") from socket.gaierror("private")
        if "troll" in url:
            raise httpx.ReadTimeout("private")
        return httpx.Response(503, request=httpx.Request("GET", url))

    get = Mock(side_effect=failed_request)
    monkeypatch.setattr(httpx, "get", get)
    app = AppTest.from_string(
        "from app.web.transit import render_transit_controls\n"
        "render_transit_controls()"
    ).run()
    app.button[0].click().run()
    app.toggle[0].set_value(False).run()
    assert not app.exception and get.call_count == 3
    warnings = [item.value for item in app.warning]
    assert "DNS" in warnings[0]
    assert "время ожидания" in warnings[1]
    assert "HTTP 503" in warnings[2]
    assert "private" not in str(warnings)
