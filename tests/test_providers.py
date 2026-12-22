from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.geodata import (
    GeodataProviderError,
    Location,
    Route,
    RouteMode,
    RouteOptions,
    UnsupportedGeodataFilter,
)
from app.providers import (
    OsmRoutingProvider,
    build_provider,
    build_routing_provider,
    format_provider_label,
    is_osm_provider,
    resolve_provider,
)
from app.providers.two_gis import TwoGISPlacesProvider
from app.providers.two_gis_routing import TwoGISRoutingProvider


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("osm", True),
        ("osm_sqlite", True),
        ("osm_geojson", True),
        ("overpass", True),
        ("2gis", False),
        ("unknown", False),
    ],
)
def test_is_osm_provider(name: str, expected: bool) -> None:
    assert is_osm_provider(name) is expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (None, "—"),
        ("", "—"),
        ("osm", "OpenStreetMap"),
        ("osm_sqlite", "OpenStreetMap"),
        ("osrm", "OpenStreetMap"),
        ("valhalla", "OpenStreetMap"),
        ("osm_transit", "OpenStreetMap"),
        ("2gis", "2GIS"),
        ("custom", "custom"),
    ],
)
def test_format_provider_label(name: str | None, expected: str) -> None:
    assert format_provider_label(name) == expected


class TestResolveProvider:
    def test_non_osm_returned_as_is(self) -> None:
        assert resolve_provider("2gis") == "2gis"

    @pytest.mark.parametrize(
        ("env_value", "expected"),
        [
            ("sqlite", "osm_sqlite"),
            ("osm_sqlite", "osm_sqlite"),
            ("geojson", "osm_geojson"),
            ("overpass", "overpass"),
        ],
    )
    def test_respects_env_aliases(
        self, monkeypatch: pytest.MonkeyPatch, env_value: str, expected: str
    ) -> None:
        monkeypatch.setenv("OSM_DATA_PROVIDER", env_value)
        assert resolve_provider("osm") == expected

    def test_rejects_invalid_env_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OSM_DATA_PROVIDER", "invalid_source")
        with pytest.raises(ValueError, match="Unsupported OSM_DATA_PROVIDER"):
            resolve_provider("osm")

    def test_auto_prefers_sqlite_then_geojson_then_overpass(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("OSM_SQLITE_PATH", str(tmp_path / "db.sqlite3"))
        assert resolve_provider("osm") == "osm_sqlite"

        monkeypatch.delenv("OSM_SQLITE_PATH")
        monkeypatch.setenv("OSM_GEOJSON_PATH", str(tmp_path / "data.geojson"))
        assert resolve_provider("osm") == "osm_geojson"

        monkeypatch.delenv("OSM_GEOJSON_PATH")
        monkeypatch.setattr(
            "app.providers.configured_sqlite_path",
            lambda: tmp_path / "missing.sqlite3",
        )
        assert resolve_provider("osm") == "overpass"


class TestBuildProvider:
    def test_builds_2gis_with_explicit_key(self) -> None:
        provider = build_provider("2gis", two_gis_api_key="test-key")
        assert isinstance(provider, TwoGISPlacesProvider)

    def test_rejects_unknown_provider(self) -> None:
        with pytest.raises(ValueError, match="Unsupported data provider"):
            build_provider("yandex")

    def test_geojson_requires_env_path(self) -> None:
        with pytest.raises(ValueError, match="OSM_GEOJSON_PATH"):
            build_provider("osm_geojson")


class TestBuildRoutingProvider:
    def test_builds_2gis_routing(self) -> None:
        provider = build_routing_provider("2gis", two_gis_api_key="test-key")
        assert isinstance(provider, TwoGISRoutingProvider)

    def test_osm_transit_requires_existing_catalog(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="OSM SQLite catalog"):
            build_routing_provider("osm_transit", catalog=tmp_path / "missing.sqlite3")

    def test_rejects_unknown_routing_provider(self) -> None:
        with pytest.raises(ValueError, match="Unsupported routing provider"):
            build_routing_provider("google")


class TestOsmRoutingProvider:
    def test_falls_back_from_valhalla_to_osrm(
        self,
        tmp_path: Path,
        ekb_origin: Location,
        ekb_dest: Location,
        sample_route: Route,
    ) -> None:
        provider = OsmRoutingProvider(
            catalog=tmp_path / "missing.sqlite3", default_engine="valhalla"
        )
        provider._valhalla = MagicMock()
        provider._valhalla.build_route.side_effect = GeodataProviderError("down")
        provider._osrm = MagicMock()
        provider._osrm.build_route.return_value = sample_route

        result = provider.build_route(ekb_origin, ekb_dest, RouteOptions())
        assert result is sample_route
        provider._valhalla.build_route.assert_called_once()
        provider._osrm.build_route.assert_called_once()

    def test_does_not_fallback_on_unsupported_filter(
        self, tmp_path: Path, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        provider = OsmRoutingProvider(
            catalog=tmp_path / "missing.sqlite3", default_engine="valhalla"
        )
        provider._valhalla = MagicMock()
        provider._valhalla.build_route.side_effect = UnsupportedGeodataFilter("bad mode")
        provider._osrm = MagicMock()

        with pytest.raises(UnsupportedGeodataFilter):
            provider.build_route(ekb_origin, ekb_dest, RouteOptions())
        provider._osrm.build_route.assert_not_called()

    def test_public_transit_requires_catalog(
        self, tmp_path: Path, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        provider = OsmRoutingProvider(catalog=tmp_path / "missing.sqlite3")
        with pytest.raises(UnsupportedGeodataFilter, match="requires a local OSM SQLite"):
            provider.build_route(
                ekb_origin, ekb_dest, RouteOptions(mode=RouteMode.PUBLIC_TRANSIT)
            )

    def test_rejects_unknown_engine(
        self, tmp_path: Path, ekb_origin: Location, ekb_dest: Location
    ) -> None:
        provider = OsmRoutingProvider(
            catalog=tmp_path / "missing.sqlite3", default_engine="unknown"
        )
        with pytest.raises(UnsupportedGeodataFilter, match="Unsupported OSM routing engine"):
            provider.build_route(ekb_origin, ekb_dest, RouteOptions())
