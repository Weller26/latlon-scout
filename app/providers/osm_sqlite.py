import json
import math
import os
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import closing
from pathlib import Path

from app.geodata import (
    EARTH_RADIUS_M,
    GeodataProviderError,
    Location,
    NearbyObject,
    ObjectKind,
    RadiusMeters,
    SearchOptions,
    TransportMode,
    UnsupportedGeodataFilter,
    straight_line_distance_m,
)
from app.providers.osm import (
    OSM_ATTRIBUTION,
    OSM_RADIUS,
    OsmObject,
    filter_osm_objects,
)
from app.providers.osm_transit import TransitRelation

DEFAULT_OSM_DATABASE = (
    Path(__file__).resolve().parents[2]
    / "data" / "ekb" / "ekb-objects.sqlite3"
)

_LEGACY_OSM_DATABASE = DEFAULT_OSM_DATABASE.with_name(
    "ekb-organizations.sqlite3"
)

_SCHEMA = """
CREATE TABLE objects (
    id INTEGER PRIMARY KEY,
    osm_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    tags TEXT NOT NULL,
    transport_modes TEXT NOT NULL,
    park_ids TEXT NOT NULL
);
CREATE VIRTUAL TABLE object_positions USING rtree(
    id, min_latitude, max_latitude, min_longitude, max_longitude
);
CREATE TABLE transit_relations (
    osm_id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('stop_area', 'route')),
    tags TEXT NOT NULL
);
CREATE TABLE transit_members (
    relation_id TEXT NOT NULL REFERENCES transit_relations(osm_id),
    position INTEGER NOT NULL,
    object_id TEXT NOT NULL,
    role TEXT NOT NULL,
    PRIMARY KEY (relation_id, position)
);
CREATE INDEX transit_members_object_idx ON transit_members(object_id);
"""

_BOUNDS = """
WHERE p.min_latitude <= :north AND p.max_latitude >= :south
  AND p.min_longitude <= :east AND p.max_longitude >= :west
"""

_SEARCH = """
SELECT o.osm_id, o.latitude, o.longitude, o.tags,
       o.kind, o.transport_modes, o.park_ids
FROM object_positions AS p
JOIN objects AS o ON o.id = p.id
""" + _BOUNDS + "AND (:kind IS NULL OR o.kind = :kind)"

_LEGACY_SEARCH = """
SELECT o.osm_id, o.latitude, o.longitude, o.tags, 'organization', '[]', '[]'
FROM organization_positions AS p
JOIN organizations AS o ON o.id = p.id
""" + _BOUNDS


def configured_sqlite_path() -> Path:
    path = os.getenv("OSM_SQLITE_PATH")
    if path:
        return Path(path)
    if not DEFAULT_OSM_DATABASE.exists() and _LEGACY_OSM_DATABASE.is_file():
        return _LEGACY_OSM_DATABASE
    return DEFAULT_OSM_DATABASE


def write_objects_catalog(
    path: Path, objects: Iterable[OsmObject],
    relations: Sequence[TransitRelation] = (),
) -> int:
    """Create a catalog and its spatial index in a new SQLite file."""
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("PRAGMA foreign_keys = ON")
        database.executescript(_SCHEMA)
        inserted = database.executemany(
            """
            INSERT INTO objects (osm_id, kind, latitude, longitude, tags,
                                 transport_modes, park_ids)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                (
                    item.id,
                    item.kind,
                    item.location.latitude,
                    item.location.longitude,
                    json.dumps(item.tags, ensure_ascii=False),
                    json.dumps(item.transport_modes),
                    json.dumps(item.park_ids),
                )
                for item in objects
                if item.location is not None
            ),
        ).rowcount
        database.execute(
            """
            INSERT INTO object_positions
            SELECT id, latitude, latitude, longitude, longitude
            FROM objects
            """
        )
        database.executemany(
            "INSERT INTO transit_relations VALUES (?, ?, ?)",
            (
                (r.id, r.kind, json.dumps(r.tags, ensure_ascii=False))
                for r in relations
            ),
        )
        database.executemany(
            "INSERT INTO transit_members VALUES (?, ?, ?, ?)",
            (
                (relation.id, index, member.object_id, member.role)
                for relation in relations
                for index, member in enumerate(relation.members)
            ),
        )
    return inserted


class SqliteObjectsProvider:
    attribution = OSM_ATTRIBUTION

    def __init__(self, path: Path) -> None:
        self._uri = path.resolve().as_uri() + "?mode=ro"

    def search_nearby(
        self, origin: Location, options: SearchOptions
    ) -> list[NearbyObject]:
        return filter_osm_objects(
            self._collect(origin, options.radius_m, options=options), options,
            source_name="SQLite",
        )

    def collect_objects(
        self, origin: Location, radius_m: RadiusMeters
    ) -> list[OsmObject]:
        return self._collect(origin, radius_m)

    def collect_organizations(
        self, origin: Location, radius_m: RadiusMeters
    ) -> list[OsmObject]:
        return self._collect(
            origin, radius_m,
            options=SearchOptions(kind=ObjectKind.ORGANIZATION),
        )

    def _collect(
        self, origin: Location, radius_m: RadiusMeters,
        *, options: SearchOptions | None = None,
    ) -> list[OsmObject]:
        radius_m = OSM_RADIUS.validate_python(radius_m)
        kind = options.kind if options else None
        matches = []
        try:
            with closing(sqlite3.connect(self._uri, uri=True)) as database:
                extended = database.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name = 'objects' "
                    "AND type = 'table'"
                ).fetchone() is not None
                if not extended and options and (
                    kind not in (None, ObjectKind.ORGANIZATION)
                    or options.transport_mode is not None
                ):
                    raise UnsupportedGeodataFilter(
                        "The SQLite catalog uses the old organization schema. "
                        "Rebuild it with python -m app.osm_import."
                    )
                bounds = _bounds(origin, radius_m)
                rows = database.execute(
                    _SEARCH if extended else _LEGACY_SEARCH,
                    {**bounds, "kind": kind},
                )
                for row in rows:
                    object_id, lat, lon, tags, item_kind, modes, park_ids = row
                    location = Location(latitude=lat, longitude=lon)
                    distance = straight_line_distance_m(origin, location)
                    if distance <= radius_m:
                        item = OsmObject.from_tags(
                            object_id, json.loads(tags), location, distance,
                            kind=ObjectKind(item_kind),
                        )
                        if extended:
                            item.transport_modes = [
                                TransportMode(mode) for mode in json.loads(modes)
                            ]
                            item.park_ids = json.loads(park_ids)
                        matches.append((distance, object_id, item))
        except (sqlite3.Error, ValueError):
            raise GeodataProviderError(
                "Could not read the OSM SQLite catalog. "
                "Check OSM_SQLITE_PATH or run python -m app.osm_import again."
            ) from None
        return [item for _, _, item in sorted(matches)]


SqliteOrganizationsProvider = SqliteObjectsProvider


def _bounds(origin: Location, radius_m: int) -> dict[str, float]:
    # Include points that round down to the requested distance in meters.
    angle = (radius_m + 0.5) / EARTH_RADIUS_M
    latitude_delta = math.degrees(angle)
    south = max(-90.0, origin.latitude - latitude_delta)
    north = min(90.0, origin.latitude + latitude_delta)
    west, east = -180.0, 180.0
    if south > -90.0 and north < 90.0:
        ratio = math.sin(angle) / math.cos(math.radians(origin.latitude))
        longitude_delta = math.degrees(math.asin(min(1.0, ratio)))
        west = origin.longitude - longitude_delta
        east = origin.longitude + longitude_delta
        if west < -180.0 or east > 180.0:
            west, east = -180.0, 180.0
    return {"south": south, "north": north, "west": west, "east": east}
