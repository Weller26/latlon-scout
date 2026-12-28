from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.geodata import Location, SourceAttribution, TransportMode

DEFAULT_ETTU_BASE_URL = "http://map.ettu.ru"
DEFAULT_ETTU_CACHE_TTL_S = 10.0
ETTU_CITY_NAME_RU = "Екатеринбург"
ETTU_SERVICE_SCOPE = (
    "Live public transit tracking via ETTU is available only for buses, trams and "
    "trolleybuses in Yekaterinburg."
)
ETTU_ATTRIBUTION = SourceAttribution(
    "ETTU (Екатеринбург)", "http://map.ettu.ru/api/map/map.php"
)

ENDPOINT_BY_MODE: dict[TransportMode, str] = {
    TransportMode.TRAM: "/api/v2/tram/boards/",
    TransportMode.TROLLEYBUS: "/api/v2/troll/boards/",
    TransportMode.BUS: "/api/bus/coo.php",
}
MODE_SPEED_MPS: dict[TransportMode, float] = {
    TransportMode.TRAM: 5.0,
    TransportMode.TROLLEYBUS: 5.5,
    TransportMode.BUS: 5.5,
}
MODE_LABEL_RU: dict[TransportMode, str] = {
    TransportMode.TRAM: "Трамвай",
    TransportMode.TROLLEYBUS: "Троллейбус",
    TransportMode.BUS: "Автобус",
}

DWELL_PER_STOP_S = 20
MAX_MATCH_DISTANCE_M = 250.0
CONFIRMED_BEARING_DIFF_DEG = 60.0
MAX_FALLBACK_BEARING_DIFF_DEG = 135.0
MAX_VEHICLE_AGE_S = 300
AT_STOP_DISTANCE_M = 60
AT_STOP_T_THRESHOLD = 0.15
CLOCK_SKEW_WARNING_S = 30
MAX_CACHE_TTL_S = 300.0

BearingSource = Literal["course", "gps", "history", "route"]
LiveTransitMode = Literal["tram", "trolleybus", "bus"]


class BusPosition(BaseModel):
    pe: int
    route: str
    latitude: float
    longitude: float
    course: float | None = None
    update_time: str


class BusSnapshot(BaseModel):
    status: Literal["OK"]
    coo: list[BusPosition]


class EttuErrorPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: int
    msg: str = ""


class EttuVehiclePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    ATIME: str
    DEV_ID: str = ""
    LAT: float
    LON: float
    ROUTE: str = ""
    COURSE: float | None = None
    VELOCITY: float = 0.0
    ON_ROUTE: str = "0"
    LAYER: str = ""
    BOARD_ID: str = ""
    BOARD_NUM: str = ""
    DEPOT: str = ""


class EttuResponsePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    error: EttuErrorPayload
    vehicles: list[EttuVehiclePayload] = Field(default_factory=list)


class RealtimeVehicle(BaseModel):
    """Normalized live vehicle position enriched with direction and route context."""

    board_num: str
    route: str
    mode: TransportMode
    location: Location
    velocity_kmh: float | None = Field(ge=0)
    compass_bearing_deg: float | None = None
    heading_ru: str | None = None
    bearing_source: BearingSource | None = None
    bearing_confirmed: bool = False
    next_stop: str | None = None
    target_status: Literal["ahead", "at_stop", "passed"] | None = None
    toward_center: bool | None = None
    direction_label: str | None = None
    direction_confirmed: bool = False
    position_description: str
    distance_from_user_m: int = Field(ge=0)
    gps_age_s: int = Field(ge=0)
    atime_local: str
    on_route: bool
    depot: str | None = None
    clock_skew_s: int = 0


class VehicleArrival(BaseModel):
    """Estimated arrival of a live vehicle at a target stop."""

    vehicle: RealtimeVehicle
    target_stop_name: str
    stops_away: int = Field(ge=0)
    distance_along_route_m: int = Field(ge=0)
    eta_s: int = Field(ge=0)


class TransitArrivalsResult(BaseModel):
    """Structured result for live Yekaterinburg transit lookup and arrival estimates."""

    provider: str = "ettu_ekb"
    city: str = ETTU_CITY_NAME_RU
    service_scope: str = ETTU_SERVICE_SCOPE
    mode: TransportMode
    route: str | None = None
    target_stop_name: str | None = None
    target_stop_location: Location | None = None
    observed_at: str
    arrivals: list[VehicleArrival] = Field(default_factory=list)
    vehicles: list[RealtimeVehicle] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    attribution: SourceAttribution = ETTU_ATTRIBUTION


@dataclass(frozen=True)
class RouteStop:
    stop_id: str
    name: str
    location: Location
    normalized_name: str


@dataclass(frozen=True)
class RouteDirection:
    relation_id: str
    ref: str
    mode: TransportMode
    name: str
    direction_label: str
    stops: tuple[RouteStop, ...]
    cumulative_dist_m: tuple[int, ...]


@dataclass(frozen=True)
class SegmentMatch:
    direction: RouteDirection
    seg_idx: int
    t: float
    dist_to_route_m: float
    seg_bearing_deg: float
    bearing_diff_deg: float | None
    direction_confirmed: bool


@dataclass(frozen=True)
class ParsedVehicle:
    board_num: str
    route: str
    location: Location
    velocity_kmh: float | None
    compass_bearing_deg: float | None
    heading_ru: str | None
    on_route: bool
    atime_local: str
    gps_age_s: int
    clock_skew_s: int
    depot: str | None
    device_id: str = ""
    gps_time: datetime | None = None
    bearing_source: BearingSource | None = None
    bearing_confirmed: bool = False
    match: SegmentMatch | None = None
    next_stop: str | None = None


@dataclass(frozen=True)
class ParsedSnapshot:
    observed_at: datetime
    vehicles: tuple[ParsedVehicle, ...]


@dataclass(frozen=True)
class RawSnapshot:
    payload: dict
    reference_time: datetime


SnapshotFetcher = Callable[[TransportMode], RawSnapshot]
