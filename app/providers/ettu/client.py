from __future__ import annotations

import logging
import math
import os
import socket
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
    BusSnapshot,
    EttuResponsePayload,
    EttuVehiclePayload,
    ParsedSnapshot,
    ParsedVehicle,
    RawSnapshot,
)

logger = logging.getLogger(__name__)

YEKATERINBURG_TZ = ZoneInfo("Asia/Yekaterinburg")
_USER_AGENT = "LatLon-Scout/0.1"


class EttuError(GeodataProviderError):
    """Expose only controlled diagnostics, never raw HTTP errors or responses."""

    def __init__(self, message: str, detail_ru: str) -> None:
        super().__init__(message)
        self.detail_ru = detail_ru


def _connection_error(error: httpx.RequestError) -> EttuError:
    # HTTPX wraps socket errors via httpcore.
    cause: BaseException | None = error
    for _ in range(5):
        if cause is None:
            break
        if isinstance(cause, socket.gaierror):
            return EttuError(
                "ETTU DNS resolution failed.", "DNS не смог определить адрес сервера"
            )
        if isinstance(cause, ConnectionRefusedError):
            return EttuError(
                "ETTU connection refused.", "сервер отклонил подключение"
            )
        cause = cause.__cause__ or cause.__context__
    if isinstance(error, httpx.ProxyError):
        return EttuError("ETTU proxy error.", "ошибка подключения через прокси")
    kind = type(error).__name__
    return EttuError(f"ETTU request failed ({kind}).", f"ошибка сети ({kind})")


def parse_ettu_snapshot(
    payload: dict,
    *,
    reference_time: datetime | None = None,
    mode: TransportMode = TransportMode.TRAM,
) -> ParsedSnapshot:
    """Validate and normalize an ETTU boards JSON payload."""
    try:
        if mode == TransportMode.BUS:
            buses = BusSnapshot.model_validate(payload)
            boards = [
                EttuVehiclePayload(
                    ATIME=bus.update_time,
                    DEV_ID=str(bus.pe),
                    LAT=bus.latitude,
                    LON=bus.longitude,
                    ROUTE=bus.route,
                    COURSE=bus.course,
                    ON_ROUTE="1",
                )
                for bus in buses.coo
            ]
        else:
            parsed = EttuResponsePayload.model_validate(payload)
            if parsed.error.code != 0:
                raise EttuError(
                    f"The ETTU API returned error code {parsed.error.code}.",
                    f"код ошибки ЕТТУ {parsed.error.code}",
                )
            boards = parsed.vehicles
    except ValidationError as exc:
        raise EttuError(
            "The ETTU API returned an invalid vehicle payload.",
            "неожиданный формат данных транспорта",
        ) from exc

    observed_at = (reference_time or datetime.now(UTC)).astimezone(UTC)
    vehicles: list[ParsedVehicle] = []
    for raw in boards:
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

        course = raw.COURSE
        compass_bearing = None
        if mode == TransportMode.BUS:
            # coo.php provides compass angles (some exceed 360), but no speed.
            velocity_kmh = None
            if course is not None and math.isfinite(course) and course >= 0:
                compass_bearing = course % 360
        else:
            velocity_kmh = max(0.0, raw.VELOCITY)
            # A stopped board may report 270 as a placeholder for a missing fix.
            if (
                course is not None and 0 <= course < 360
                and (velocity_kmh > 0 or course != 270)
            ):
                compass_bearing = ettu_course_to_bearing(course)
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
                device_id=raw.DEV_ID.strip(),
                gps_time=atime_local_dt,
                compass_bearing_deg=compass_bearing,
                bearing_source="course" if compass_bearing is not None else None,
                bearing_confirmed=compass_bearing is not None and bool(velocity_kmh),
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
    return fetch_ettu_json(base_url, ENDPOINT_BY_MODE[mode], timeout_s=timeout_s)


def fetch_ettu_json(
    base_url: str, path: str, *, timeout_s: float
) -> RawSnapshot:
    params = None
    if path.startswith("/api/v2/"):
        params = {"apiKey": "111"}
        if path.endswith("/boards/"):
            params["order"] = "1"
    url = base_url + path
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{base_url}/api/map/map.php",
    }
    try:
        response = httpx.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout_s,
        )
        response.raise_for_status()
    except httpx.TimeoutException:
        raise EttuError(
            "The ETTU API timed out.", "истекло время ожидания ответа"
        ) from None
    except httpx.HTTPStatusError as exc:
        raise EttuError(
            f"The ETTU API returned HTTP {exc.response.status_code}.",
            f"сервер вернул HTTP {exc.response.status_code}",
        ) from None
    except (httpx.InvalidURL, httpx.UnsupportedProtocol):
        raise EttuError(
            "The ETTU base URL is invalid.", "неверный адрес в ETTU_BASE_URL"
        ) from None
    except httpx.RequestError as exc:
        raise _connection_error(exc) from None

    try:
        payload = response.json()
    except ValueError:
        raise EttuError(
            "The ETTU API returned invalid JSON.", "сервер вернул некорректный JSON"
        ) from None
    if not isinstance(payload, dict):
        raise EttuError(
            "The ETTU API response is not a JSON object.",
            "неожиданная структура JSON",
        )

    reference_time = _parse_http_date(response.headers.get("Date"))
    logger.debug("Fetched ETTU data path=%s", path)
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
