import pytest

from app.geodata import (
    Location,
    ObjectKind,
    PlaceCategory,
    SearchOptions,
    TransportMode,
    UnsupportedGeodataFilter,
)
from app.providers.osm import (
    OsmObject,
    filter_osm_objects,
    is_organization,
    object_kind,
    transport_modes,
    validate_osm_kind,
)


def test_validate_osm_kind_accepts_supported_and_none() -> None:
    validate_osm_kind(None, source_name="test")
    validate_osm_kind(ObjectKind.ORGANIZATION, source_name="test")
    validate_osm_kind(ObjectKind.STOP, source_name="test")


def test_validate_osm_kind_rejects_unsupported() -> None:
    with pytest.raises(UnsupportedGeodataFilter):
        validate_osm_kind(ObjectKind.BUILDING, source_name="test")


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ({"amenity": "pharmacy"}, True),
        ({"shop": "bakery"}, True),
        ({"shop": "vacant"}, False),
        ({"office": "no"}, False),
        ({"natural": "tree"}, False),
    ],
)
def test_is_organization(tags: dict[str, str], expected: bool) -> None:
    assert is_organization(tags) is expected


def test_object_kind_prioritizes_explicit_mapping() -> None:
    assert object_kind({"highway": "bus_stop"}) == ObjectKind.STOP
    assert object_kind({"leisure": "park"}) == ObjectKind.PARK
    assert object_kind({"amenity": "cafe"}) == ObjectKind.ORGANIZATION
    assert object_kind({"natural": "rock"}) is None


def test_transport_modes_detection() -> None:
    assert transport_modes({"railway": "tram_stop"}) == [TransportMode.TRAM]
    assert transport_modes({"highway": "bus_stop"}) == [TransportMode.BUS]
    assert transport_modes({"highway": "bus_stop", "bus": "no"}) == []
    assert transport_modes({"railway": "subway_entrance"}) == [TransportMode.SUBWAY]
    assert transport_modes({"railway": "station"}) == [TransportMode.TRAIN]


def test_osm_object_from_tags_builds_name_and_address(ekb_origin: Location) -> None:
    obj = OsmObject.from_tags(
        "osm:node:42",
        {
            "amenity": "pharmacy",
            "name:ru": "Живика",
            "addr:street": "пр. Ленина",
            "addr:housenumber": "10",
        },
        ekb_origin,
        150,
    )
    assert obj.name == "Живика"
    assert obj.address == "пр. Ленина 10"
    assert obj.straight_line_distance_m == 150


class TestFilterOsmObjects:
    def test_requires_at_least_one_filter(self) -> None:
        with pytest.raises(ValueError, match="Provide a search query"):
            filter_osm_objects([], SearchOptions())

    def test_filters_by_category_and_limit(self, ekb_origin: Location) -> None:
        items = [
            OsmObject.from_tags(
                "1", {"amenity": "pharmacy", "name": "A"}, ekb_origin, 100
            ),
            OsmObject.from_tags(
                "2", {"amenity": "cafe", "name": "B"}, ekb_origin, 110
            ),
            OsmObject.from_tags(
                "3", {"healthcare": "pharmacy", "name": "C"}, ekb_origin, 120
            ),
        ]
        matches = filter_osm_objects(
            items, SearchOptions(category=PlaceCategory.PHARMACY, limit=1)
        )
        assert [m.id for m in matches] == ["1"]

    def test_filters_by_query_case_insensitive_in_brand(
        self, ekb_origin: Location
    ) -> None:
        items = [
            OsmObject.from_tags(
                "1", {"amenity": "cafe", "brand": "Simple Coffee"}, ekb_origin, 50
            ),
            OsmObject.from_tags(
                "2", {"amenity": "cafe", "name": "Чайная"}, ekb_origin, 60
            ),
        ]
        matches = filter_osm_objects(items, SearchOptions(query="simple"))
        assert [m.id for m in matches] == ["1"]

    def test_filters_by_transport_mode_excludes_stop_position(
        self, ekb_origin: Location
    ) -> None:
        items = [
            OsmObject.from_tags(
                "1",
                {"railway": "tram_stop"},
                ekb_origin,
                50,
                kind=ObjectKind.STOP_POSITION,
            ),
            OsmObject.from_tags(
                "2",
                {"railway": "tram_stop"},
                ekb_origin,
                60,
                kind=ObjectKind.STOP,
            ),
        ]
        matches = filter_osm_objects(
            items, SearchOptions(transport_mode=TransportMode.TRAM)
        )
        assert [m.id for m in matches] == ["2"]
