from collections.abc import Iterable

from pydantic import TypeAdapter

from app.geodata import (
    Location,
    NearbyObject,
    ObjectKind,
    PlaceCategory,
    RadiusMeters,
    SearchOptions,
    SourceAttribution,
    TaggedObject,
    TransportMode,
    UnsupportedGeodataFilter,
)

OSM_ATTRIBUTION = SourceAttribution(
    "© OpenStreetMap contributors", "https://www.openstreetmap.org/copyright"
)

ORGANIZATION_TAG_VALUES = {
    "amenity": (
        "arts_centre", "bank", "bar", "biergarten", "cafe", "casino", "childcare",
        "cinema", "clinic", "college", "community_centre", "conference_centre",
        "courthouse", "dancing_school", "dentist", "doctors", "driving_school",
        "fast_food", "fire_station", "food_court", "fuel", "gambling", "hospital",
        "ice_cream", "internet_cafe", "kindergarten", "language_school", "library",
        "marketplace", "music_school", "nightclub", "nursing_home", "pharmacy",
        "place_of_worship", "police", "post_office", "pub", "restaurant", "school",
        "social_centre", "social_facility", "theatre", "townhall", "university",
        "veterinary",
    ),
    "tourism": (
        "apartment", "camp_site", "chalet", "gallery", "guest_house", "hostel",
        "hotel", "motel", "museum",
    ),
    "leisure": ("dance", "fitness_centre", "sports_centre", "water_park"),
}
EXCLUDED_ORGANIZATION_TAG_VALUES = {
    "shop": ("no", "vacant", "closed", "disused"),
    "office": ("no",),
    "craft": ("no",),
    "healthcare": ("no",),
    "club": ("no",),
}
OSM_RADIUS = TypeAdapter(RadiusMeters)
OBJECT_TAG_KINDS = {
    ("public_transport", "stop_position"): ObjectKind.STOP_POSITION,
    ("public_transport", "platform"): ObjectKind.STOP,
    ("highway", "bus_stop"): ObjectKind.STOP,
    ("railway", "tram_stop"): ObjectKind.STOP,
    ("railway", "platform"): ObjectKind.STOP,
    ("railway", "subway_entrance"): ObjectKind.ENTRANCE,
    ("public_transport", "station"): ObjectKind.STATION,
    ("railway", "station"): ObjectKind.STATION,
    ("railway", "halt"): ObjectKind.STATION,
    ("amenity", "bus_station"): ObjectKind.STATION,
    ("amenity", "parking"): ObjectKind.PARKING,
    ("amenity", "toilets"): ObjectKind.TOILETS,
    ("leisure", "park"): ObjectKind.PARK,
    ("tourism", "attraction"): ObjectKind.ATTRACTION,
}
PARK_GATE_VALUES = ("gate", "lift_gate", "swing_gate", "kissing_gate")
OSM_OBJECT_KINDS = frozenset({
    ObjectKind.ORGANIZATION, ObjectKind.BUILDING, *OBJECT_TAG_KINDS.values(),
})
_CATEGORY_TAGS = {
    PlaceCategory.PHARMACY: (
        ("amenity", "pharmacy"), ("healthcare", "pharmacy")
    ),
    PlaceCategory.CAFE: (("amenity", "cafe"),),
    PlaceCategory.RESTAURANT: (("amenity", "restaurant"),),
    PlaceCategory.FAST_FOOD: (("amenity", "fast_food"),),
    PlaceCategory.BAR: (("amenity", "bar"), ("amenity", "pub")),
    PlaceCategory.BAKERY: (("shop", "bakery"), ("craft", "bakery")),
    PlaceCategory.SUPERMARKET: (("shop", "supermarket"),),
    PlaceCategory.BOOKSTORE: (("shop", "books"),),
    PlaceCategory.BANK: (("amenity", "bank"),),
    PlaceCategory.HOSPITAL: (
        ("amenity", "hospital"), ("healthcare", "hospital")
    ),
    PlaceCategory.CLINIC: (("amenity", "clinic"), ("healthcare", "clinic")),
    PlaceCategory.HOTEL: (("tourism", "hotel"),),
    PlaceCategory.MUSEUM: (("tourism", "museum"),),
    PlaceCategory.LIBRARY: (("amenity", "library"),),
    PlaceCategory.FITNESS_CENTRE: (("leisure", "fitness_centre"),),
}
_TEXT_TAGS = ("name:ru", "name:en", "alt_name", "brand", "operator")


def validate_osm_kind(kind: ObjectKind | None, *, source_name: str) -> None:
    if kind is not None and kind not in OSM_OBJECT_KINDS:
        raise UnsupportedGeodataFilter(
            f"The OSM {source_name} catalog does not support kind '{kind}'."
        )


def filter_osm_objects(
    objects: Iterable[TaggedObject], options: SearchOptions
) -> list[NearbyObject]:
    """Apply OSM search filters to a distance-ordered inventory."""
    if not (options.query or options.kind or options.category
            or options.transport_mode):
        raise ValueError(
            "Provide a search query, place type, category or transport mode."
        )

    category_tags = _CATEGORY_TAGS[options.category] if options.category else ()
    query = options.query.casefold() if options.query else None
    matches: list[NearbyObject] = []
    for item in objects:
        if options.transport_mode:
            if options.transport_mode not in item.transport_modes:
                continue
            if options.kind is None and item.kind not in (
                ObjectKind.STOP, ObjectKind.STATION, ObjectKind.ENTRANCE
            ):
                continue
        if category_tags and not any(
            item.tags.get(key) == value for key, value in category_tags
        ):
            continue
        if query and not any(
            value is not None and query in value.casefold()
            for value in (
                item.name, item.address,
                *(item.tags.get(key) for key in _TEXT_TAGS),
            )
        ):
            continue
        matches.append(item)
        if len(matches) == options.limit:
            break
    return matches


def is_organization(tags: dict[str, str]) -> bool:
    return any(
        tags.get(key) in values
        for key, values in ORGANIZATION_TAG_VALUES.items()
    ) or any(
        key in tags and tags[key] not in values
        for key, values in EXCLUDED_ORGANIZATION_TAG_VALUES.items()
    )


def object_kind(tags: dict[str, str]) -> ObjectKind | None:
    for (key, value), kind in OBJECT_TAG_KINDS.items():
        if tags.get(key) == value:
            return kind
    if is_organization(tags):
        return ObjectKind.ORGANIZATION
    if tags.get("building") not in (None, "no") and (
        tags.get("name") or tags.get("name:ru") or tags.get("addr:full")
        or (tags.get("addr:housenumber") and tags.get("addr:street"))
    ):
        return ObjectKind.BUILDING
    return None


def transport_modes(tags: dict[str, str]) -> list[TransportMode]:
    modes = {mode for mode in TransportMode if tags.get(mode) == "yes"}
    if tags.get("railway") == "tram_stop":
        modes.add(TransportMode.TRAM)
    if tags.get("bus") != "no" and (
        tags.get("highway") == "bus_stop"
        or tags.get("amenity") == "bus_station"
    ):
        modes.add(TransportMode.BUS)
    if (tags.get("railway") == "subway_entrance"
            or tags.get("station") == "subway"):
        modes.add(TransportMode.SUBWAY)
    if tags.get("station") == "light_rail":
        modes.add(TransportMode.LIGHT_RAIL)
    if not modes and tags.get("railway") in {"station", "halt"}:
        modes.add(TransportMode.TRAIN)
    return sorted(modes)


class OsmObject(TaggedObject):
    @classmethod
    def from_tags(
        cls,
        object_id: str,
        tags: dict[str, str],
        location: Location | None,
        distance_m: int | None = None,
        *,
        kind: ObjectKind = ObjectKind.ORGANIZATION,
    ) -> "OsmObject":
        address = " ".join(
            value
            for value in (
                tags.get("addr:street") or tags.get("addr:place"),
                tags.get("addr:housenumber"),
            )
            if value
        )
        return cls(
            id=object_id,
            name=(
                tags.get("name")
                or tags.get("name:ru")
                or tags.get("brand")
                or tags.get("operator")
            ),
            kind=kind,
            address=tags.get("addr:full") or address or None,
            location=location,
            straight_line_distance_m=distance_m,
            tags=tags,
            transport_modes=transport_modes(tags),
        )
