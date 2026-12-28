import math
from collections.abc import Sequence
from enum import StrEnum
from typing import Annotated, NamedTuple, Protocol, runtime_checkable

from pydantic import AliasChoices, BaseModel, Field, StringConstraints

DEFAULT_RADIUS_M = 1000
DEFAULT_LIMIT = 5
EARTH_RADIUS_M = 6_371_008.8
RadiusMeters = Annotated[int, Field(ge=1, le=50_000, description="Search radius in meters")]
ResultLimit = Annotated[int, Field(ge=1, le=50, description="Maximum number of results")]
SearchQuery = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class ObjectKind(StrEnum):
    ORGANIZATION = "organization"
    STOP = "stop"
    STOP_POSITION = "stop_position"
    STATION = "station"
    ENTRANCE = "entrance"
    PARKING = "parking"
    PARK = "park"
    TOILETS = "toilets"
    BUILDING = "building"
    STREET = "street"
    ATTRACTION = "attraction"


class TransportMode(StrEnum):
    BUS = "bus"
    TROLLEYBUS = "trolleybus"
    TRAM = "tram"
    SUBWAY = "subway"
    TRAIN = "train"
    LIGHT_RAIL = "light_rail"


class RouteMode(StrEnum):
    WALKING = "walking"
    DRIVING = "driving"
    CYCLING = "cycling"
    PUBLIC_TRANSIT = "public_transit"


class PlaceCategory(StrEnum):
    PHARMACY = "pharmacy"
    CAFE = "cafe"
    RESTAURANT = "restaurant"
    FAST_FOOD = "fast_food"
    BAR = "bar"
    BAKERY = "bakery"
    SUPERMARKET = "supermarket"
    BOOKSTORE = "bookstore"
    BANK = "bank"
    HOSPITAL = "hospital"
    CLINIC = "clinic"
    HOTEL = "hotel"
    MUSEUM = "museum"
    LIBRARY = "library"
    FITNESS_CENTRE = "fitness_centre"


class Location(BaseModel, frozen=True):
    latitude: float = Field(ge=-90, le=90, validation_alias=AliasChoices("latitude", "lat"))
    longitude: float = Field(ge=-180, le=180, validation_alias=AliasChoices("longitude", "lon"))


class SearchOptions(BaseModel):
    query: SearchQuery | None = None
    kind: ObjectKind | None = None
    category: PlaceCategory | None = None
    transport_mode: TransportMode | None = None
    radius_m: RadiusMeters = DEFAULT_RADIUS_M
    limit: ResultLimit = DEFAULT_LIMIT


class NearbyObject(BaseModel):
    id: str
    name: str | None
    kind: ObjectKind | None
    address: str | None
    location: Location | None
    straight_line_distance_m: int | None


class TaggedObject(NearbyObject):
    tags: dict[str, str] = Field(default_factory=dict)
    transport_modes: list[TransportMode] = Field(default_factory=list)
    park_ids: list[str] = Field(default_factory=list)


class SourceAttribution(NamedTuple):
    text: str
    url: str


class RouteOptions(BaseModel):
    mode: RouteMode = RouteMode.WALKING
    destination_name: str | None = None
    engine: str | None = None


class RouteStep(BaseModel):
    instruction: str
    distance_m: int = Field(ge=0)
    duration_s: int = Field(ge=0)
    street_name: str | None = None
    maneuver_type: str | None = None
    transport_mode: str | None = None
    route_name: str | None = None
    from_stop: str | None = None
    to_stop: str | None = None
    stop_count: int | None = None
    location: Location | None = None


class TransitAlternative(BaseModel):
    summary: str
    total_duration_s: int = Field(ge=0)
    walking_distance_m: int = Field(ge=0)
    steps: list[RouteStep]
    geometry: list[Location] = Field(default_factory=list)
    schematic_edges: list[int] = Field(default_factory=list)


class Route(BaseModel):
    provider: str
    mode: RouteMode
    origin: Location
    destination: Location
    destination_name: str | None = None
    total_distance_m: int = Field(ge=0)
    total_duration_s: int = Field(ge=0)
    summary: str
    steps: list[RouteStep] = Field(default_factory=list)
    alternatives: list[TransitAlternative] = Field(default_factory=list)
    geometry: list[Location] = Field(default_factory=list)
    schematic_edges: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    attribution: SourceAttribution | None = None


class GeodataProvider(Protocol):
    """Provider for the application's nearby search."""

    def search_nearby(
        self, origin: Location, options: SearchOptions
    ) -> list[NearbyObject]:
        """Return nearby places in the provider's result order."""
        ...


@runtime_checkable
class ObjectInventoryProvider(Protocol):
    @property
    def attribution(self) -> SourceAttribution | None: ...

    def collect_objects(
        self, origin: Location, radius_m: RadiusMeters,
        *, kind: ObjectKind | None = None,
    ) -> Sequence[TaggedObject]: ...


@runtime_checkable
class RoutingProvider(Protocol):
    """Provider for building routes between two locations."""

    @property
    def attribution(self) -> SourceAttribution | None: ...

    def build_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        """Build a route from origin to destination."""
        ...


class GeodataProviderError(RuntimeError):
    """A place search failed at the configured provider."""


class UnsupportedGeodataFilter(GeodataProviderError):
    """The selected source does not support a requested filter."""


def straight_line_distance_m(origin: Location, destination: Location) -> int:
    """Estimate the distance between two points using the haversine formula."""
    lat1 = math.radians(origin.latitude)
    lat2 = math.radians(destination.latitude)
    delta_lon = math.radians(destination.longitude - origin.longitude)
    haversine = math.sin((lat2 - lat1) / 2) ** 2
    haversine += math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    return round(2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, haversine))))


def format_distance(meters: int) -> str:
    """Format a distance in meters as a readable Russian label."""
    if meters < 1000:
        return f"{meters} м"
    km = meters / 1000
    if km >= 10:
        return f"{km:.1f} км"
    return f"{km:.2f}".rstrip("0").rstrip(".") + " км"


def format_duration(seconds: int) -> str:
    """Format a duration in seconds as a readable Russian label."""
    if seconds < 60:
        return f"{seconds} сек"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} мин"
    hours, rem = divmod(minutes, 60)
    return f"{hours} ч {rem} мин" if rem else f"{hours} ч"
