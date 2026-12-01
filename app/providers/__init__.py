import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.geodata import GeodataProvider
from app.providers.geojson import GeoJsonObjectsProvider
from app.providers.osm_sqlite import SqliteObjectsProvider, configured_sqlite_path
from app.providers.overpass import DEFAULT_OVERPASS_URL, OverpassObjectsProvider
from app.providers.two_gis import TwoGISPlacesProvider

type Confirmation = Callable[[], bool]
type ProviderFactory = Callable[[Path | None, Confirmation | None], GeodataProvider]


@dataclass(frozen=True)
class _ProviderSpec:
    create: ProviderFactory
    family: str = "osm"


def _geojson_provider() -> GeoJsonObjectsProvider:
    path = os.getenv("OSM_GEOJSON_PATH")
    if not path:
        raise ValueError("Set OSM_GEOJSON_PATH to use the osm_geojson provider.")
    return GeoJsonObjectsProvider(Path(path))


_PROVIDERS = {
    "osm_sqlite": _ProviderSpec(lambda catalog, _: SqliteObjectsProvider(
        catalog if catalog is not None else configured_sqlite_path()
    )),
    "osm_geojson": _ProviderSpec(lambda _catalog, _confirm: _geojson_provider()),
    "overpass": _ProviderSpec(lambda _catalog, _confirm: OverpassObjectsProvider(
        os.getenv("OVERPASS_URL") or DEFAULT_OVERPASS_URL
    )),
    "2gis": _ProviderSpec(lambda _, confirm: TwoGISPlacesProvider(
        os.getenv("2GIS_API_KEY", ""), confirm_request=confirm
    ), family="2gis"),
}
PROVIDER_CHOICES = ("osm", *_PROVIDERS)


def is_osm_provider(name: str) -> bool:
    spec = _PROVIDERS.get(name)
    return name == "osm" or (spec is not None and spec.family == "osm")


def resolve_provider(name: str) -> str:
    """Resolve the OpenStreetMap family to the configured data provider."""
    if name != "osm":
        return name
    if os.getenv("OSM_SQLITE_PATH"):
        return "osm_sqlite"
    if os.getenv("OSM_GEOJSON_PATH"):
        return "osm_geojson"
    if configured_sqlite_path().is_file():
        return "osm_sqlite"
    return "overpass"


def build_provider(
    name: str, *, catalog: Path | None = None,
    confirm_two_gis: Confirmation | None = None,
) -> GeodataProvider:
    spec = _PROVIDERS.get(resolve_provider(name))
    if spec is None:
        raise ValueError(f"Unsupported data provider: {name}.")
    return spec.create(catalog, confirm_two_gis)
