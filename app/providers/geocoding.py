from threading import Lock
from time import monotonic, sleep

import httpx
from pydantic import AliasChoices, Field

from app.geodata import GeodataProviderError, Location

DEFAULT_NOMINATIM_URL = "https://nominatim.openstreetmap.org"
GEOAPIFY_URL = "https://api.geoapify.com/v1/geocode/search"
_LIMIT = 5
_nominatim_lock = Lock()
_next_request = 0.0


class AddressMatch(Location):
    address: str = Field(
        min_length=1, validation_alias=AliasChoices("display_name", "formatted")
    )


class RateLimitError(GeodataProviderError):
    pass


class GeocodingHTTPError(GeodataProviderError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"Geocoding service returned HTTP {status_code}.")


def local_nominatim_ready(base_url: str) -> bool:
    try:
        response = httpx.get(f"{base_url}/status", timeout=2.0, trust_env=False)
        return response.status_code == 200 and response.text.strip() == "OK"
    except (httpx.HTTPError, httpx.InvalidURL):
        return False


def _request(
    url: str, params: dict[str, str], *, local: bool = False
) -> list[AddressMatch]:
    try:
        response = httpx.get(
            url,
            params=params,
            headers={"User-Agent": "LatLonScout/1.0 (Streamlit address search)"},
            timeout=10.0,
            trust_env=not local,
        )
        if response.status_code == 429:
            raise RateLimitError("Geocoding rate limit exceeded.")
        if not response.is_success:
            raise GeocodingHTTPError(response.status_code)
        payload = response.json()
        rows = payload["results"] if url == GEOAPIFY_URL else payload
        if not isinstance(rows, list):
            raise TypeError("Expected a list of addresses.")
        return [AddressMatch.model_validate(row) for row in rows[:_LIMIT]]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, httpx.InvalidURL):
        raise GeodataProviderError("Address lookup failed.") from None


def search_nominatim(query: str, base_url: str) -> list[AddressMatch]:
    global _next_request
    url = f"{base_url.rstrip('/')}/search"
    params = {
        "q": query,
        "format": "jsonv2",
        "accept-language": "ru",
        "limit": str(_LIMIT),
    }
    try:
        endpoint = httpx.URL(url)
    except httpx.InvalidURL:
        raise GeodataProviderError("Invalid Nominatim URL.") from None
    if endpoint.host != "nominatim.openstreetmap.org":
        return _request(url, params, local=True)

    # Share the public endpoint's limit across Streamlit sessions.
    with _nominatim_lock:
        sleep(max(0.0, _next_request - monotonic()))
        _next_request = monotonic() + 1.0
        return _request(url, params)


def search_geoapify(query: str, api_key: str) -> list[AddressMatch]:
    return _request(
        GEOAPIFY_URL,
        {
            "text": query,
            "format": "json",
            "lang": "ru",
            "limit": str(_LIMIT),
            "apiKey": api_key,
        },
    )
