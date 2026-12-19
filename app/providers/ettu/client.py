from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import httpx
from pydantic import ValidationError

from app.geodata import GeodataProviderError, Location, TransportMode
from app.providers.ettu.geometry import (
    bearing_to_compass_ru,
    ettu_course_to_bearing,
)
from app.providers.ettu.models import (
    DEFAULT_ETTU_CACHE_TTL_S,
    ENDPOINT_BY_MODE,
    MAX_CACHE_TTL_S,
    EttuResponsePayload,
    ParsedSnapshot,
    ParsedVehicle,
    RawSnapshot,
)

logger = logging.getLogger(__name__)

YEKATERINBURG_TZ = ZoneInfo("Asia/Yekaterinburg")
_USER_AGENT = "LatLon-Scout/0.1"


def parse_ettu_snapshot(
    payload: dict,
    *,
    reference_time: datetime | None = None,
) -> ParsedSnapshot:
    """Validate and normalize an ETTU boards JSON payload."""
    try:
        parsed = EttuResponsePayload.model_validate(payload)
    except ValidationError as exc:
        raise GeodataProviderError(
            "The ETTU API returned an invalid vehicle payload."
        ) from exc

    if parsed.error.code != 0:
        raise GeodataProviderError(
            f"The ETTU API returned error code {parsed.error.code}."
        )

    observed_at = (reference_time or datetime.now(UTC)).astimezone(UTC)
    vehicles: list[ParsedVehicle] = []
    for raw in parsed.vehicles:
        try:
            location = Location(latitude=raw.LAT, longitude=raw.LON)
            atime_local_dt = datetime.strptime(
                raw.ATIME.strip(), "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=YEKATERINBURG_TZ)
        except ValueError:
            continue

        raw_age_s = round(
            (observed_at - atime_local_dt.astimezone(UTC)).total_seconds()
        )
        gps_age_s = max(0, raw_age_s)
        clock_skew_s = abs(raw_age_s) if raw_age_s < 0 else 0

        velocity_kmh = max(0.0, raw.VELOCITY)
        # ETTU commonly reports a sentinel COURSE of 270 when stationary.
        compass_bearing = (
            ettu_course_to_bearing(raw.COURSE) if velocity_kmh > 0 else None
        )
        heading_ru = (
            bearing_to_compass_ru(compass_bearing)
            if compass_bearing is not None
            else None
        )
        vehicles.append(
            ParsedVehicle(
                board_num=raw.BOARD_NUM.strip() or raw.BOARD_ID.strip() or raw.DEV_ID,
                route=raw.ROUTE.strip(),
                location=location,
                velocity_kmh=velocity_kmh,
                compass_bearing_deg=(
                    round(compass_bearing, 1) if compass_bearing is not None else None
                ),
                heading_ru=heading_ru,
                on_route=raw.ON_ROUTE.strip() == "1",
                atime_local=raw.ATIME.strip(),
                gps_age_s=gps_age_s,
                clock_skew_s=clock_skew_s,
                depot=raw.DEPOT.strip() or None,
            )
        )
    return ParsedSnapshot(observed_at=observed_at, vehicles=tuple(vehicles))


def fetch_http_snapshot(
    base_url: str, mode: TransportMode, *, timeout_s: float
) -> RawSnapshot:
    """Fetch live vehicle boards from the open ETTU HTTP endpoint."""
    endpoint_mode = ENDPOINT_BY_MODE[mode]
    url = f"{base_url}/api/v2/{endpoint_mode}/boards/"
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{base_url}/api/map/map.php",
    }
    try:
        response = httpx.get(
            url,
            params={"apiKey": "111", "order": "1"},
            headers=headers,
            timeout=timeout_s,
        )
        response.raise_for_status()
    except httpx.TimeoutException:
        raise GeodataProviderError("The ETTU API timed out.") from None
    except httpx.HTTPStatusError as exc:
        raise GeodataProviderError(
            f"The ETTU API returned HTTP {exc.response.status_code}."
        ) from None
    except httpx.InvalidURL:
        raise GeodataProviderError("The ETTU base URL is invalid.") from None
    except httpx.RequestError:
        raise GeodataProviderError("Could not reach the ETTU API.") from None

    try:
        payload = response.json()
    except ValueError:
        raise GeodataProviderError("The ETTU API returned invalid JSON.") from None
    if not isinstance(payload, dict):
        raise GeodataProviderError("The ETTU API response is not a JSON object.")

    reference_time = _parse_http_date(response.headers.get("Date"))
    logger.debug("Fetched ETTU HTTP snapshot mode=%s", mode.value)
    return RawSnapshot(payload=payload, reference_time=reference_time)


def resolve_cache_ttl(explicit: float | None) -> float:
    """Resolve snapshot cache TTL in seconds from explicit value or env."""
    if explicit is not None:
        return max(0.0, min(explicit, MAX_CACHE_TTL_S))
    raw = os.getenv("ETTU_CACHE_TTL_S", "").strip()
    if not raw:
        return DEFAULT_ETTU_CACHE_TTL_S
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_ETTU_CACHE_TTL_S
    return max(0.0, min(parsed, MAX_CACHE_TTL_S))


def _parse_http_date(header_value: str | None) -> datetime:
    if not header_value:
        return datetime.now(UTC)
    try:
        parsed = parsedate_to_datetime(header_value)
    except (TypeError, ValueError):
        return datetime.now(UTC)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)
