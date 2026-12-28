from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from app.geodata import TransportMode, straight_line_distance_m
from app.providers.ettu.geometry import (
    bearing_to_compass_ru,
    compass_bearing_deg,
    normalize_route_ref,
)
from app.providers.ettu.models import (
    CLOCK_SKEW_WARNING_S,
    BearingSource,
    ParsedVehicle,
)

_HISTORY_TTL = timedelta(minutes=3)
_MAX_TRACKS = 2048
_MIN_MOVEMENT_M = 25
_MAX_SPEED_MPS = 30


@dataclass(frozen=True)
class _Track:
    last: ParsedVehicle
    reliable: ParsedVehicle | None


def with_bearing(
    vehicle: ParsedVehicle, bearing: float, source: BearingSource
) -> ParsedVehicle:
    return replace(
        vehicle,
        compass_bearing_deg=bearing,
        heading_ru=bearing_to_compass_ru(bearing),
        bearing_source=source,
        bearing_confirmed=source == "gps" and vehicle.velocity_kmh != 0,
    )


class VehicleHistory:
    """Keep the last fix and last reliable motion per device under provider lock."""

    def __init__(self) -> None:
        self._tracks: dict[tuple[TransportMode, str], _Track] = {}

    def expire(self, now: datetime) -> None:
        self._tracks = {
            key: track
            for key, track in self._tracks.items()
            if track.last.gps_time and now - track.last.gps_time <= _HISTORY_TTL
        }

    def observe(
        self, mode: TransportMode, vehicle: ParsedVehicle, now: datetime
    ) -> ParsedVehicle:
        stamp = vehicle.gps_time
        if (
            not vehicle.device_id or vehicle.device_id == "0" or stamp is None
            or vehicle.clock_skew_s > CLOCK_SKEW_WARNING_S
            or now - stamp > _HISTORY_TTL
        ):
            return vehicle

        key = (mode, vehicle.device_id)
        track = self._tracks.get(key)
        reliable = None
        if track and track.last.gps_time:
            last = track.last
            elapsed = (stamp - track.last.gps_time).total_seconds()
            if elapsed < 0:
                return vehicle
            same_route = normalize_route_ref(last.route) == normalize_route_ref(
                vehicle.route
            )
            if same_route:
                reliable = track.reliable
                if (
                    reliable and reliable.gps_time
                    and now - reliable.gps_time > _HISTORY_TTL
                ):
                    reliable = None
                if elapsed == 0:
                    if last.bearing_source == "history" and not reliable:
                        return vehicle
                    return replace(
                        last,
                        gps_age_s=vehicle.gps_age_s,
                        clock_skew_s=vehicle.clock_skew_s,
                    )
                distance = straight_line_distance_m(last.location, vehicle.location)
                if distance > _MAX_SPEED_MPS * elapsed + 10:
                    reliable = None
                elif not vehicle.bearing_confirmed:
                    if distance >= _MIN_MOVEMENT_M:
                        bearing = compass_bearing_deg(last.location, vehicle.location)
                        vehicle = with_bearing(vehicle, bearing, "gps")
                    elif reliable and reliable.compass_bearing_deg is not None:
                        vehicle = with_bearing(
                            vehicle, reliable.compass_bearing_deg, "history"
                        )

        if vehicle.bearing_confirmed or vehicle.bearing_source == "gps":
            reliable = vehicle
        self._tracks.pop(key, None)
        self._tracks[key] = _Track(vehicle, reliable)
        if len(self._tracks) > _MAX_TRACKS:
            self._tracks.pop(next(iter(self._tracks)))
        return vehicle
