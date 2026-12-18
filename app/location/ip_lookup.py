from __future__ import annotations

import asyncio
import ipaddress
import os
from collections.abc import Mapping
from typing import Any

import httpx

from app.location.device import (
    DeviceLocation,
    GeolocationResult,
    LocationSource,
    finite_float,
    parse_browser_geolocation,
)

DEFAULT_IP_GEOLOCATION_URL = "https://ipwho.is"


def extract_client_ip(
    *,
    headers: Mapping[str, str] | None,
    ip_address: str | None,
) -> str | None:
    """Extract the client's IP address from request headers or peer socket."""
    if headers:
        forwarded_for = _header_ci(headers, "x-forwarded-for")
        if forwarded_for:
            first = forwarded_for.split(",", 1)[0].strip()
            if _is_valid_ip(first):
                return first
        real_ip = _header_ci(headers, "x-real-ip")
        if real_ip and _is_valid_ip(real_ip.strip()):
            return real_ip.strip()
    if ip_address and _is_valid_ip(ip_address.strip()):
        return ip_address.strip()
    return None


def is_public_ip(ip_text: str | None) -> bool:
    """Return True when the given string is a globally routable IP address."""
    if not ip_text:
        return False
    try:
        parsed = ipaddress.ip_address(ip_text.strip())
    except ValueError:
        return False
    return parsed.is_global


async def fetch_location_by_ip(
    client_ip: str | None = None,
    *,
    base_url: str | None = None,
    timeout_s: float = 5.0,
) -> GeolocationResult:
    """Resolve approximate device location by public IP via an HTTPS GeoIP service."""
    endpoint = _build_ip_url(client_ip, base_url=base_url)
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            response = await client.get(endpoint)
    except httpx.TimeoutException:
        return GeolocationResult(error_code="ip_timeout")
    except httpx.RequestError:
        return GeolocationResult(error_code="ip_unavailable")

    return _parse_ip_response(response)


def get_location_by_ip(
    client_ip: str | None = None,
    *,
    base_url: str | None = None,
    timeout_s: float = 5.0,
) -> GeolocationResult:
    """Synchronous wrapper around fetch_location_by_ip for sync callers."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(
            fetch_location_by_ip(
                client_ip, base_url=base_url, timeout_s=timeout_s
            )
        )
    endpoint = _build_ip_url(client_ip, base_url=base_url)
    try:
        response = httpx.get(endpoint, timeout=timeout_s)
    except httpx.TimeoutException:
        return GeolocationResult(error_code="ip_timeout")
    except httpx.RequestError:
        return GeolocationResult(error_code="ip_unavailable")
    return _parse_ip_response(response)


def resolve_user_location(
    browser_payload: Any = None,
    *,
    client_ip: str | None = None,
    allow_ip_fallback: bool = True,
) -> GeolocationResult | None:
    """Resolve device location using browser GPS first and IP lookup as fallback."""
    browser_result = parse_browser_geolocation(browser_payload)
    if browser_result is not None and browser_result.location is not None:
        return browser_result

    if not allow_ip_fallback:
        return browser_result

    if browser_result is None and browser_payload is None:
        return None

    ip_result = get_location_by_ip(client_ip)
    if ip_result.location is not None:
        return GeolocationResult(
            location=ip_result.location,
            fallback_from_error=browser_result.error_code if browser_result else None,
        )
    return GeolocationResult(
        error_code=(
            browser_result.error_code
            if browser_result and browser_result.error_code
            else ip_result.error_code
        )
    )


def _build_ip_url(client_ip: str | None, *, base_url: str | None) -> str:
    root = (
        base_url
        or os.getenv("IP_GEOLOCATION_URL")
        or DEFAULT_IP_GEOLOCATION_URL
    ).rstrip("/")
    if is_public_ip(client_ip):
        return f"{root}/{client_ip}"
    return f"{root}/"


def _parse_ip_response(response: httpx.Response) -> GeolocationResult:
    if not response.is_success:
        return GeolocationResult(error_code="ip_unavailable")
    try:
        payload = response.json()
    except ValueError:
        return GeolocationResult(error_code="ip_invalid_response")

    if not isinstance(payload, dict) or payload.get("success") is False:
        return GeolocationResult(error_code="ip_lookup_failed")

    lat = finite_float(payload.get("latitude"))
    lon = finite_float(payload.get("longitude"))
    if (
        lat is None
        or lon is None
        or not (-90.0 <= lat <= 90.0)
        or not (-180.0 <= lon <= 180.0)
    ):
        return GeolocationResult(error_code="ip_invalid_response")

    return GeolocationResult(
        location=DeviceLocation(
            latitude=round(lat, 6),
            longitude=round(lon, 6),
            source=LocationSource.IP,
            city=_optional_str(payload.get("city")),
            country=_optional_str(payload.get("country")),
        )
    )


def _is_valid_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _header_ci(headers: Mapping[str, str], target: str) -> str | None:
    target_lower = target.lower()
    for key, value in headers.items():
        if key.lower() == target_lower:
            return value
    return None


def _optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None
