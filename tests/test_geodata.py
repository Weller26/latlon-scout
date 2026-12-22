import pytest
from pydantic import ValidationError

from app.geodata import (
    Location,
    SearchOptions,
    format_distance,
    format_duration,
    straight_line_distance_m,
)


class TestLocation:
    def test_accepts_latitude_and_longitude(self) -> None:
        loc = Location(latitude=56.8, longitude=60.6)
        assert loc.latitude == 56.8
        assert loc.longitude == 60.6

    def test_accepts_lat_and_lon_aliases(self) -> None:
        loc = Location.model_validate({"lat": 56.8, "lon": 60.6})
        assert loc.latitude == 56.8
        assert loc.longitude == 60.6

    @pytest.mark.parametrize(
        ("lat", "lon"),
        [(-90.1, 0), (90.1, 0), (0, -180.1), (0, 180.1)],
    )
    def test_rejects_out_of_range_coordinates(self, lat: float, lon: float) -> None:
        with pytest.raises(ValidationError):
            Location(latitude=lat, longitude=lon)


class TestSearchOptions:
    def test_strips_query_and_applies_defaults(self) -> None:
        options = SearchOptions(query="  аптека  ")
        assert options.query == "аптека"
        assert options.radius_m == 1000
        assert options.limit == 5

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"query": "   "},
            {"radius_m": 0},
            {"radius_m": 50_001},
            {"limit": 0},
            {"limit": 51},
        ],
    )
    def test_rejects_invalid_options(self, kwargs: dict) -> None:
        with pytest.raises(ValidationError):
            SearchOptions(**kwargs)


def test_straight_line_distance_same_point(ekb_origin: Location) -> None:
    assert straight_line_distance_m(ekb_origin, ekb_origin) == 0


def test_straight_line_distance_known_span(
    ekb_origin: Location, ekb_dest: Location
) -> None:
    distance = straight_line_distance_m(ekb_origin, ekb_dest)
    assert 2850 <= distance <= 2950


@pytest.mark.parametrize(
    ("meters", "expected"),
    [
        (0, "0 м"),
        (350, "350 м"),
        (1000, "1 км"),
        (1250, "1.25 км"),
        (1500, "1.5 км"),
        (12345, "12.3 км"),
    ],
)
def test_format_distance(meters: int, expected: str) -> None:
    assert format_distance(meters) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0 сек"),
        (45, "45 сек"),
        (60, "1 мин"),
        (125, "2 мин"),
        (3600, "1 ч"),
        (3900, "1 ч 5 мин"),
    ],
)
def test_format_duration(seconds: int, expected: str) -> None:
    assert format_duration(seconds) == expected
