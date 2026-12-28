import argparse
import json
import logging
import sqlite3
import subprocess
from collections.abc import Iterable, Iterator
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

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
URAL_FED_DISTRICT_PBF_URL = (
    "https://download.geofabrik.de/russia/ural-fed-district/"
    "ural-fed-district-latest.osm.pbf"
)
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024
logger = logging.getLogger(__name__)


def download_osm_pbf(
    url: str,
    destination: Path,
    *,
    timeout: float = 60.0,
) -> Path:
    """Download an OSM PBF file atomically using streaming HTTP."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = destination.with_suffix(f"{destination.suffix}.part")
    logger.info("Downloading OSM PBF from %s", url)
    downloaded = 0
    last_reported_mb = 0
    try:
        with httpx.stream(
            "GET", url, follow_redirects=True, timeout=timeout
        ) as response:
            response.raise_for_status()
            total_header = response.headers.get("Content-Length")
            total_mb = (
                int(total_header) / (1024 * 1024)
                if total_header and total_header.isdigit()
                else None
            )
            with temp_path.open("wb") as target:
                for chunk in response.iter_bytes(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                    if not chunk:
                        continue
                    target.write(chunk)
                    downloaded += len(chunk)
                    current_mb = downloaded // (1024 * 1024)
                    if current_mb >= last_reported_mb + 25:
                        last_reported_mb = current_mb
                        if total_mb is not None:
                            logger.info(
                                "Downloaded %d / %.0f MB", current_mb, total_mb
                            )
                        else:
                            logger.info("Downloaded %d MB", current_mb)
        temp_path.replace(destination)
    except httpx.HTTPError as exc:
        temp_path.unlink(missing_ok=True)
        raise GeodataProviderError(
            f"Failed to download OSM PBF from {url}: {exc}"
        ) from exc
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    logger.info(
        "Saved OSM PBF (%.1f MB) to %s", downloaded / (1024 * 1024), destination
    )
    return destination


def download_and_import_osm(
    *,
    url: str = URAL_FED_DISTRICT_PBF_URL,
    database: Path = DEFAULT_OSM_DATABASE,
    city_pbf: Path = DEFAULT_CITY_PBF,
    source: Path | None = None,
    boundary_relation: int = YEKATERINBURG_RELATION,
    timeout: float = 60.0,
) -> int:
    """Download the latest Ural Federal District PBF and build the SQLite catalog."""
    if source is not None:
        download_osm_pbf(url, source, timeout=timeout)
        return import_osm(source, database, city_pbf, boundary_relation)

    city_pbf.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".osm-download-", dir=city_pbf.parent) as tmp:
        downloaded_pbf = Path(tmp) / "ural-fed-district-latest.osm.pbf"
        download_osm_pbf(url, downloaded_pbf, timeout=timeout)
        return import_osm(downloaded_pbf, database, city_pbf, boundary_relation)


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
            "wr/building", "n/entrance", f"n/barrier={','.join(PARK_GATE_VALUES)}",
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
        description="Download and/or import an OSM city extract into an SQLite catalog"
    )
    parser.add_argument(
        "source",
        type=Path,
        nargs="?",
        help="Source OSM PBF file (omit when using --download)",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Download the latest Ural Federal District PBF from Geofabrik and import it",
    )
    parser.add_argument(
        "--url",
        default=URAL_FED_DISTRICT_PBF_URL,
        help="URL for --download (defaults to Geofabrik Ural Federal District latest)",
    )
    parser.add_argument(
        "--keep-source",
        type=Path,
        default=None,
        help="Save the downloaded region PBF to this path instead of deleting it",
    )
    parser.add_argument("--database", type=Path, default=DEFAULT_OSM_DATABASE)
    parser.add_argument("--city-pbf", type=Path, default=DEFAULT_CITY_PBF)
    parser.add_argument(
        "--boundary-relation", type=int, default=YEKATERINBURG_RELATION
    )
    args = parser.parse_args()
    if not args.download and args.source is None:
        parser.error("Provide a source OSM PBF file or pass --download.")
    if args.download and args.source is not None:
        parser.error("Do not pass both a source file and --download.")

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if args.download:
            count = download_and_import_osm(
                url=args.url,
                database=args.database,
                city_pbf=args.city_pbf,
                source=args.keep_source,
                boundary_relation=args.boundary_relation,
            )
        else:
            count = import_osm(
                args.source, args.database, args.city_pbf, args.boundary_relation
            )
    except (GeodataProviderError, OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    logger.info("Saved city extract to %s", args.city_pbf)
    logger.info("Imported %s objects into %s", count, args.database)


if __name__ == "__main__":
    main()
