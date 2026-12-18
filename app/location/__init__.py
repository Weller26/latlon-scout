"""User and device geolocation package (browser Geolocation API + IP fallback)."""

from app.location.browser import request_device_location
from app.location.device import (
    DeviceLocation,
    GeolocationResult,
    LocationSource,
    parse_browser_geolocation,
)
from app.location.ip_lookup import (
    extract_client_ip,
    fetch_location_by_ip,
    get_location_by_ip,
    is_public_ip,
    resolve_user_location,
)

__all__ = [
    "DeviceLocation",
    "GeolocationResult",
    "LocationSource",
    "extract_client_ip",
    "fetch_location_by_ip",
    "get_location_by_ip",
    "is_public_ip",
    "parse_browser_geolocation",
    "request_device_location",
    "resolve_user_location",
]
