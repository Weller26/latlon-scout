import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from app.geodata import (
    GeodataProvider,
    GeodataProviderError,
    Location,
    Route,
    RouteMode,
    RouteOptions,
    RoutingProvider,
    UnsupportedGeodataFilter,
)
from app.providers.ettu import EttuRealtimeTransitProvider
from app.providers.geojson import GeoJsonObjectsProvider
from app.providers.osm import OSM_ATTRIBUTION
from app.providers.osm_sqlite import SqliteObjectsProvider, configured_sqlite_path
from app.providers.osm_transit import OsmTransitRoutingProvider
from app.providers.osrm import OsrmRoutingProvider
from app.providers.overpass import DEFAULT_OVERPASS_URL, OverpassObjectsProvider
from app.providers.two_gis import TwoGISPlacesProvider
from app.providers.two_gis_routing import TwoGISRoutingProvider
from app.providers.valhalla import ValhallaRoutingProvider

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
DATA_SOURCE_LABELS: dict[str, str] = {
    "osm": "OpenStreetMap",
    "2gis": "2GIS",
}
_OSM_DATA_PROVIDER_ALIASES: dict[str, str] = {
    "osm_sqlite": "osm_sqlite",
    "sqlite": "osm_sqlite",
    "osm_geojson": "osm_geojson",
    "geojson": "osm_geojson",
    "overpass": "overpass",
}


def is_osm_provider(name: str) -> bool:
    spec = _PROVIDERS.get(name)
    return name == "osm" or (spec is not None and spec.family == "osm")


def format_provider_label(name: str | None) -> str:
    """Format an internal provider identifier as a user-facing source name."""
    if not name:
        return "—"
    normalized = name.strip().lower()
    if is_osm_provider(normalized) or normalized in {
        "osrm",
        "valhalla",
        "osm_transit",
    }:
        return DATA_SOURCE_LABELS["osm"]
    return DATA_SOURCE_LABELS.get(normalized, name)


def resolve_provider(name: str) -> str:
    """Resolve the OpenStreetMap family to the configured data provider."""
    if name != "osm":
        return name
    configured = os.getenv("OSM_DATA_PROVIDER", "").strip().lower()
    if configured and configured != "auto":
        resolved = _OSM_DATA_PROVIDER_ALIASES.get(configured)
        if resolved is None:
            raise ValueError(
                f"Unsupported OSM_DATA_PROVIDER value: '{configured}'. "
                "Use auto, osm_sqlite, osm_geojson, or overpass."
            )
        return resolved
    if os.getenv("OSM_SQLITE_PATH"):
        return "osm_sqlite"
    if os.getenv("OSM_GEOJSON_PATH"):
        return "osm_geojson"
    if configured_sqlite_path().is_file():
        return "osm_sqlite"
    return "overpass"


def build_provider(
    name: str,
    *,
    catalog: Path | None = None,
    confirm_two_gis: Confirmation | None = None,
    two_gis_api_key: str | None = None,
) -> GeodataProvider:
    resolved = resolve_provider(name)
    if resolved == "2gis":
        api_key = (
            two_gis_api_key
            if two_gis_api_key is not None
            else os.getenv("2GIS_API_KEY", "")
        )
        return TwoGISPlacesProvider(api_key, confirm_request=confirm_two_gis)
    spec = _PROVIDERS.get(resolved)
    if spec is None:
        raise ValueError(f"Unsupported data provider: {name}.")
    return spec.create(catalog, confirm_two_gis)


class OsmRoutingProvider:
    """Composite OSM routing provider dispatching to Valhalla, OSRM, and local transit."""

    attribution = OSM_ATTRIBUTION

    def __init__(
        self,
        *,
        catalog: Path | None = None,
        default_engine: str | None = None,
    ) -> None:
        self._valhalla = ValhallaRoutingProvider()
        self._osrm = OsrmRoutingProvider()
        self._catalog = catalog if catalog is not None else configured_sqlite_path()
        raw_engine = (
            default_engine
            if default_engine is not None
            else os.getenv("OSM_ROUTING_ENGINE", "valhalla")
        )
        self._default_engine = raw_engine.strip().lower() or "valhalla"

    def build_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        if options.mode == RouteMode.PUBLIC_TRANSIT:
            if not self._catalog.is_file():
                raise UnsupportedGeodataFilter(
                    "OSM public transit routing requires a local OSM SQLite catalog."
                )
            walk_provider = self._engines()[0][1]
            transit = OsmTransitRoutingProvider(
                self._catalog, walk_provider=walk_provider
            )
            return transit.build_route(origin, destination, options)

        engines = self._engines(options.engine)
        if options.engine is not None:
            _, provider = engines[0]
            return provider.build_route(origin, destination, options)

        last_error: GeodataProviderError | None = None
        for _, provider in engines:
            try:
                return provider.build_route(origin, destination, options)
            except UnsupportedGeodataFilter:
                raise
            except GeodataProviderError as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    def _engines(
        self, requested: str | None = None
    ) -> list[tuple[str, RoutingProvider]]:
        choice = (requested or self._default_engine).strip().lower()
        if choice == "osrm":
            return [("osrm", self._osrm), ("valhalla", self._valhalla)]
        if choice == "valhalla":
            return [("valhalla", self._valhalla), ("osrm", self._osrm)]
        raise UnsupportedGeodataFilter(
            f"Unsupported OSM routing engine: '{choice}'."
        )


ROUTING_PROVIDER_CHOICES = ("osm", "osrm", "valhalla", "osm_transit", "2gis")


def build_routing_provider(
    name: str,
    *,
    catalog: Path | None = None,
    confirm_two_gis: Confirmation | None = None,
    osm_engine: str | None = None,
    two_gis_api_key: str | None = None,
) -> RoutingProvider:
    if name == "2gis":
        api_key = (
            two_gis_api_key
            if two_gis_api_key is not None
            else os.getenv("2GIS_API_KEY", "")
        )
        return TwoGISRoutingProvider(api_key, confirm_request=confirm_two_gis)
    if name == "osrm":
        return OsrmRoutingProvider()
    if name == "valhalla":
        return ValhallaRoutingProvider()
    if name == "osm_transit":
        path = catalog if catalog is not None else configured_sqlite_path()
        if not path.is_file():
            raise ValueError(
                "An OSM SQLite catalog is required for osm_transit routing."
            )
        return OsmTransitRoutingProvider(path, walk_provider=ValhallaRoutingProvider())
    if is_osm_provider(name):
        return OsmRoutingProvider(catalog=catalog, default_engine=osm_engine)
    raise ValueError(f"Unsupported routing provider: {name}.")


def build_live_transit_provider(
    *, catalog: Path | None = None
) -> EttuRealtimeTransitProvider:
    """Create the Yekaterinburg-only ETTU live tram and trolleybus provider."""
    return EttuRealtimeTransitProvider(
        catalog_path=catalog if catalog is not None else configured_sqlite_path()
    )

