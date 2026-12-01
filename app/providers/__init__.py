import os
from collections.abc import Callable
from pathlib import Path

from app.geodata import GeodataProvider, ObjectInventoryProvider
from app.providers.geojson import GeoJsonOrganizationsProvider
from app.providers.osm_sqlite import (
    SqliteObjectsProvider,
    configured_sqlite_path,
)
from app.providers.overpass import (
    DEFAULT_OVERPASS_URL,
    OverpassOrganizationsProvider,
)
from app.providers.two_gis import TwoGISPlacesProvider


def _build_two_gis_provider(
    confirm_request: Callable[[], bool] | None = None,
) -> TwoGISPlacesProvider:
    return TwoGISPlacesProvider(
        os.getenv("2GIS_API_KEY", ""), confirm_request=confirm_request
    )


def _build_sqlite_provider() -> SqliteObjectsProvider:
    return SqliteObjectsProvider(configured_sqlite_path())


def _build_geojson_provider() -> GeoJsonOrganizationsProvider:
    path = os.getenv("OSM_GEOJSON_PATH")
    if not path:
        raise ValueError(
            "Set OSM_GEOJSON_PATH to use the osm_geojson provider."
        )
    return GeoJsonOrganizationsProvider(Path(path))


def build_overpass_provider() -> OverpassOrganizationsProvider:
    return OverpassOrganizationsProvider(
        os.getenv("OVERPASS_URL") or DEFAULT_OVERPASS_URL
    )


def _auto_osm_provider_name() -> str:
    if os.getenv("OSM_SQLITE_PATH"):
        return "osm_sqlite"
    if os.getenv("OSM_GEOJSON_PATH"):
        return "osm_geojson"
    if configured_sqlite_path().is_file():
        return "osm_sqlite"
    return "overpass"


def _build_auto_inventory() -> ObjectInventoryProvider:
    return _INVENTORY_PROVIDERS[_auto_osm_provider_name()]()


_GEODATA_PROVIDERS = {
    "2gis": _build_two_gis_provider,
    "osm_sqlite": _build_sqlite_provider,
    "osm_geojson": _build_geojson_provider,
    "overpass": build_overpass_provider,
}
_INVENTORY_PROVIDERS = {
    "auto": _build_auto_inventory,
    "osm_sqlite": _build_sqlite_provider,
    "osm_geojson": _build_geojson_provider,
    "overpass": build_overpass_provider,
}
GEODATA_PROVIDER_CHOICES = (*_GEODATA_PROVIDERS, "osm", "none")
INVENTORY_PROVIDER_CHOICES = (*_INVENTORY_PROVIDERS, "none")
ASK_PROVIDER_CHOICES = (
    "osm", "auto", "osm_sqlite", "osm_geojson", "overpass", "2gis",
)


def resolve_ask_provider(name: str) -> str:
    """Resolve the OSM alias to the catalog that this invocation will use."""
    return _auto_osm_provider_name() if name == "osm" else name


def build_ask_providers(
    name: str,
    confirm_two_gis: Callable[[], bool],
) -> tuple[GeodataProvider | None, ObjectInventoryProvider | None]:
    """Use one source for every capability available to the agent."""
    if name == "2gis":
        return _build_two_gis_provider(confirm_two_gis), None
    if name == "overpass":
        provider = build_overpass_provider()
        return provider, provider
    if name == "osm_sqlite":
        provider = _build_sqlite_provider()
    elif name == "osm_geojson":
        provider = _build_geojson_provider()
    else:
        raise ValueError(f"Unsupported data provider: {name}.")
    return provider, provider


def build_geodata_provider(
    name: str | None = None,
    *,
    confirm_two_gis: Callable[[], bool] | None = None,
) -> GeodataProvider | None:
    """Select the source for nearby search."""
    if name is None:
        configured = os.getenv("PLACES_PROVIDER", "osm")
        # A legacy default cannot authorize a 2GIS search.
        name = "osm" if configured == "2gis" else configured
    if name == "osm":
        name = _auto_osm_provider_name()
    if name == "none":
        return None
    if name == "2gis":
        return _build_two_gis_provider(confirm_two_gis)
    factory = _GEODATA_PROVIDERS.get(name)
    if factory is None:
        supported = ", ".join(GEODATA_PROVIDER_CHOICES)
        raise ValueError(
            f"Unsupported PLACES_PROVIDER. Choose from: {supported}."
        )
    return factory()


def build_objects_provider(
    name: str | None = None,
) -> ObjectInventoryProvider | None:
    """Select the source for object inventory."""
    if name is None:
        name = os.getenv("INVENTORY_PROVIDER", "auto")
    if name == "none":
        return None
    factory = _INVENTORY_PROVIDERS.get(name)
    if factory is None:
        supported = ", ".join(INVENTORY_PROVIDER_CHOICES)
        raise ValueError(
            f"Unsupported INVENTORY_PROVIDER. Choose from: {supported}."
        )
    return factory()


build_organizations_provider = build_objects_provider
