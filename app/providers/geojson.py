import json
import re
from collections.abc import Iterator
from functools import cached_property
from pathlib import Path

from app.geodata import (
    GeodataProviderError,
    Location,
    NearbyObject,
    ObjectKind,
    RadiusMeters,
    SearchOptions,
    straight_line_distance_m,
)
from app.providers.osm import (
    OSM_ATTRIBUTION,
    OSM_RADIUS,
    PARK_GATE_VALUES,
    OsmObject,
    filter_osm_objects,
    object_kind,
)

_OSMIUM_ID = re.compile(r"([nwa])(-?\d+)")


class GeoJsonOrganizationsProvider:
    attribution = OSM_ATTRIBUTION

    def __init__(self, path: Path) -> None:
        self._path = path

    def search_nearby(
        self, origin: Location, options: SearchOptions
    ) -> list[NearbyObject]:
        return filter_osm_objects(
            self.collect_objects(origin, options.radius_m), options,
            source_name="GeoJSON",
        )

    def collect_objects(
        self, origin: Location, radius_m: RadiusMeters
    ) -> list[OsmObject]:
        radius_m = OSM_RADIUS.validate_python(radius_m)
        matches = []
        for item in self._objects:
            location = item.location
            if location is None:
                continue
            distance = straight_line_distance_m(origin, location)
            if distance <= radius_m:
                result = item.model_copy(
                    update={"straight_line_distance_m": distance}, deep=True
                )
                matches.append((distance, item.id, result))
        return [item for _, _, item in sorted(matches)]

    def collect_organizations(
        self, origin: Location, radius_m: RadiusMeters
    ) -> list[OsmObject]:
        return [item for item in self.collect_objects(origin, radius_m)
                if item.kind == ObjectKind.ORGANIZATION]

    @cached_property
    def _objects(self) -> tuple[OsmObject, ...]:
        return load_geojson_objects(self._path)


def load_geojson_objects(path: Path) -> tuple[OsmObject, ...]:
    try:
        with path.open(encoding="utf-8") as source:
            data = json.load(source)
        if (
            not isinstance(data, dict)
            or data.get("type") != "FeatureCollection"
        ):
            raise ValueError("Expected a GeoJSON FeatureCollection.")
        features = data.get("features")
        if not isinstance(features, list):
            raise ValueError("Expected a list of GeoJSON features.")

        objects: dict[str, OsmObject] = {}
        park_vertices: dict[tuple[float, float], set[str]] = {}
        gates: dict[tuple[float, float], list[OsmObject]] = {}
        for index, feature in enumerate(features):
            if (
                not isinstance(feature, dict)
                or feature.get("type") != "Feature"
            ):
                raise ValueError("Expected a GeoJSON Feature.")
            properties = feature.get("properties")
            geometry = feature.get("geometry")
            if properties is None or geometry is None:
                continue
            if (
                not isinstance(properties, dict)
                or not isinstance(geometry, dict)
            ):
                raise ValueError("Invalid properties or geometry.")
            tags = {
                key: value
                for key, value in properties.items()
                if isinstance(value, str)
            }
            kind = object_kind(tags)
            park_gate = geometry.get("type") == "Point" and (
                tags.get("entrance") not in (None, "no")
                or tags.get("barrier") in PARK_GATE_VALUES
            )
            if kind is None and not park_gate:
                continue

            object_id = _object_id(feature.get("id"), index)
            if object_id in objects and geometry.get("type") not in (
                "Polygon", "MultiPolygon"
            ):
                continue
            longitudes, latitudes = zip(*_geometry_positions(geometry))
            location = Location(
                latitude=(min(latitudes) + max(latitudes)) / 2,
                longitude=(min(longitudes) + max(longitudes)) / 2,
            )
            item = OsmObject.from_tags(
                object_id, tags, location, kind=kind or ObjectKind.ENTRANCE
            )
            if park_gate:
                point = (location.longitude, location.latitude)
                gates.setdefault(point, []).append(item)
            if kind is None:
                continue
            objects[object_id] = item
            if kind == ObjectKind.PARK:
                for position in _park_outline(geometry):
                    park_vertices.setdefault(position, set()).add(object_id)

        for point in park_vertices.keys() & gates.keys():
            for gate in gates[point]:
                objects[gate.id] = gate.model_copy(
                    update={"park_ids": sorted(park_vertices[point])}
                )
    except OSError:
        raise GeodataProviderError(
            "Could not read the OSM GeoJSON file. Check OSM_GEOJSON_PATH."
        ) from None
    except (TypeError, ValueError):
        raise GeodataProviderError(
            "The OSM GeoJSON file contains invalid feature data."
        ) from None
    return tuple(objects.values())


def _park_outline(geometry: dict) -> Iterator[tuple[float, float]]:
    if geometry["type"] == "Polygon":
        yield from _positions(geometry["coordinates"][0])
    elif geometry["type"] == "MultiPolygon":
        for polygon in geometry["coordinates"]:
            yield from _positions(polygon[0])


def _object_id(value: object, index: int) -> str:
    if isinstance(value, str) and (match := _OSMIUM_ID.fullmatch(value)):
        prefix, number = match.groups()
        osm_id = int(number)
        if prefix != "a":
            osm_type = "node" if prefix == "n" else "way"
        else:
            # Osmium encodes areas as 2 * way ID or 2 * relation ID + 1.
            osm_id, is_relation = divmod(osm_id, 2)
            osm_type = "relation" if is_relation else "way"
        return f"osm:{osm_type}:{osm_id}"
    if isinstance(value, (str, int, float)):
        return f"geojson:{value}"
    return f"geojson:feature:{index}"


def _geometry_positions(geometry: dict) -> Iterator[tuple[float, float]]:
    if geometry.get("type") != "GeometryCollection":
        yield from _positions(geometry.get("coordinates"))
        return
    for member in geometry.get("geometries", ()):
        if not isinstance(member, dict):
            raise ValueError("Invalid GeoJSON geometry collection.")
        yield from _geometry_positions(member)


def _positions(value: object) -> Iterator[tuple[float, float]]:
    if not isinstance(value, list):
        raise ValueError("Invalid GeoJSON coordinates.")
    if len(value) >= 2 and all(
        type(item) in (int, float) for item in value[:2]
    ):
        longitude, latitude = value[:2]
        if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
            raise ValueError("GeoJSON coordinates are outside WGS84 bounds.")
        yield longitude, latitude
        return
    for child in value:
        yield from _positions(child)
