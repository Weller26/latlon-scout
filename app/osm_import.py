import argparse
import json
import logging
import sqlite3
import subprocess
from collections.abc import Iterable, Iterator
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

from app.geodata import GeodataProviderError, Location
from app.providers.geojson import load_geojson_objects
from app.providers.osm import (
    EXCLUDED_ORGANIZATION_TAG_VALUES,
    OBJECT_TAG_KINDS,
    ORGANIZATION_TAG_VALUES,
    PARK_GATE_VALUES,
    OsmObject,
)
from app.providers.osm_sqlite import (
    DEFAULT_OSM_DATABASE,
    write_objects_catalog,
)
from app.providers.osm_transit import (
    TRANSIT_RELATION_FILTERS,
    load_transit_relations,
    with_route_modes,
)

YEKATERINBURG_RELATION = 1104258
DEFAULT_CITY_PBF = DEFAULT_OSM_DATABASE.with_name("ekb.osm.pbf")
logger = logging.getLogger(__name__)


def import_osm(
    source: Path,
    database: Path,
    city_pbf: Path,
    boundary_relation: int = YEKATERINBURG_RELATION,
) -> int:
    """Extract a city from an OSM PBF and build its local object catalog."""
    if not source.is_file():
        raise ValueError("The source OSM PBF file does not exist.")
    if boundary_relation <= 0:
        raise ValueError("The OSM boundary relation ID must be positive.")
    if len({source.resolve(), database.resolve(), city_pbf.resolve()}) != 3:
        raise ValueError(
            "The source, city extract and database paths must differ."
        )

    city_pbf.parent.mkdir(parents=True, exist_ok=True)
    database.parent.mkdir(parents=True, exist_ok=True)
    with (
        TemporaryDirectory(prefix=".osm-import-", dir=city_pbf.parent) as job,
        TemporaryDirectory(
            prefix=".osm-catalog-", dir=database.parent
        ) as catalog,
    ):
        work = Path(job)
        boundary_pbf = work / "boundary.osm.pbf"
        boundary_polygon = work / "boundary.geojson"
        city_extract = work / "city.osm.pbf"
        places_pbf = work / "objects.osm.pbf"
        places_geojson = work / "objects.geojson"
        transit_xml = work / "transit.osm"
        new_database = Path(catalog) / "objects.sqlite3"

        logger.info("Extracting OSM boundary relation %s", boundary_relation)
        _osmium(
            "getid", "-r", "-t", source, f"r{boundary_relation}", "-o",
            boundary_pbf,
        )
        _osmium(
            "export", boundary_pbf, "--geometry-types=polygon",
            "--stop-on-error", "-o", boundary_polygon,
        )
        logger.info("Extracting city from %s", source)
        _osmium(
            "extract", "-s", "smart", "-p", boundary_polygon,
            source, "-o", city_extract,
        )
        _osmium(
            "tags-filter", "-t", city_extract,
            *(
                f"nwr/{key}={','.join(values)}"
                for key, values in ORGANIZATION_TAG_VALUES.items()
            ),
            *(f"nwr/{key}" for key in EXCLUDED_ORGANIZATION_TAG_VALUES),
            *(f"nwr/{key}={value}" for key, value in OBJECT_TAG_KINDS),
            "n/entrance", f"n/barrier={','.join(PARK_GATE_VALUES)}",
            "-o", places_pbf,
        )
        _osmium("export", "-u", "type_id", places_pbf, "-o", places_geojson)
        _osmium(
            "tags-filter", "-R", city_extract, *TRANSIT_RELATION_FILTERS,
            "-o", transit_xml,
        )
        relations = load_transit_relations(transit_xml)
        objects = with_route_modes(load_geojson_objects(places_geojson), relations)
        count = write_objects_catalog(
            new_database, _inside_boundary(objects, boundary_polygon), relations
        )
        city_extract.replace(city_pbf)
        new_database.replace(database)
    return count


def _inside_boundary(
    objects: Iterable[OsmObject], path: Path
) -> Iterator[OsmObject]:
    with path.open(encoding="utf-8") as source:
        features = json.load(source)["features"]
    if len(features) != 1:
        raise ValueError("Expected one city boundary in the Osmium export.")
    geometry = features[0]["geometry"]
    polygons = geometry["coordinates"]
    if geometry["type"] == "Polygon":
        polygons = [polygons]
    for item in objects:
        location = item.location
        if location is not None and any(
            _inside_ring(location, outer)
            and not any(_inside_ring(location, hole) for hole in holes)
            for outer, *holes in polygons
        ):
            yield item


def _inside_ring(location: Location, ring: list[list[float]]) -> bool:
    lat, lon = location.latitude, location.longitude
    crossings = sum(
        (y1 > lat) != (y2 > lat)
        and lon < x1 + (x2 - x1) * (lat - y1) / (y2 - y1)
        for (x1, y1), (x2, y2) in pairwise(ring)
    )
    return bool(crossings % 2)


def _osmium(*arguments: str | Path) -> None:
    try:
        subprocess.run(
            ["osmium", *(str(argument) for argument in arguments)],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise ValueError(
            "Install osmium-tool to import an OSM catalog."
        ) from None
    except subprocess.CalledProcessError as exc:
        details = exc.stderr.strip()
        raise ValueError(f"Osmium {arguments[0]} failed. {details}") from None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Import an OSM city extract into an SQLite catalog"
    )
    parser.add_argument("source", type=Path, help="Source OSM PBF file")
    parser.add_argument("--database", type=Path, default=DEFAULT_OSM_DATABASE)
    parser.add_argument("--city-pbf", type=Path, default=DEFAULT_CITY_PBF)
    parser.add_argument(
        "--boundary-relation", type=int, default=YEKATERINBURG_RELATION
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        count = import_osm(
            args.source, args.database, args.city_pbf, args.boundary_relation
        )
    except (GeodataProviderError, OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    logger.info("Saved city extract to %s", args.city_pbf)
    logger.info("Imported %s objects into %s", count, args.database)


if __name__ == "__main__":
    main()
