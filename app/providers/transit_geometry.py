"""Trace a ride along the roads or tracks of its own OSM relation."""

import logging
import subprocess
from collections.abc import Sequence
from functools import lru_cache
from heapq import heappop, heappush
from itertools import pairwise
from pathlib import Path
from xml.etree import ElementTree

from app.geodata import Location, straight_line_distance_m

logger = logging.getLogger(__name__)
type Graph = dict[Location, dict[Location, int]]


@lru_cache(maxsize=64)
def _load_graph(path: Path, relation: str, modified_ns: int) -> Graph:
    """Cache by extract version so re-imports invalidate old shapes."""
    result = subprocess.run(
        ["osmium", "getid", "-r", "-t", str(path), f"r{relation}", "-f", "osm"],
        capture_output=True, check=True, timeout=10,
    )
    root = ElementTree.fromstring(result.stdout)
    nodes = {
        node.attrib["id"]: Location(latitude=node.attrib["lat"], longitude=node.attrib["lon"])
        for node in root.iter("node")
    }
    roads = {
        member.attrib["ref"]
        for item in root.iter("relation") if item.get("id") == relation
        for member in item.iter("member")
        if member.get("type") == "way" and member.get("role", "") in ("", "forward", "backward")
    }
    graph: Graph = {}
    for way in root.iter("way"):
        if way.get("id") not in roads:
            continue
        for a, b in pairwise(nodes.get(nd.attrib["ref"]) for nd in way.iter("nd")):
            if a is None or b is None:
                continue
            distance = straight_line_distance_m(a, b)
            graph.setdefault(a, {})[b] = distance
            graph.setdefault(b, {})[a] = distance
    return graph


def _snap(graph: Graph, stop: Location) -> Location | None:
    if stop in graph:
        return stop
    closest = min(graph, key=lambda point: straight_line_distance_m(stop, point))
    return closest if straight_line_distance_m(stop, closest) <= 80 else None


def _path(graph: Graph, start: Location, end: Location) -> list[Location]:
    distances = {start: 0}
    previous: dict[Location, Location] = {}
    queue = [(0, start.latitude, start.longitude, start)]
    while queue:
        distance, _, _, point = heappop(queue)
        if point == end:
            path = [point]
            while point != start:
                point = previous[point]
                path.append(point)
            return path[::-1]
        if distance > distances[point]:
            continue
        for neighbor, length in graph[point].items():
            cost = distance + length
            if cost < distances.get(neighbor, float("inf")):
                distances[neighbor] = cost
                previous[neighbor] = point
                heappush(queue, (cost, neighbor.latitude, neighbor.longitude, neighbor))
    return []


def ride_segments(
    catalog: Path, route_id: str, stops: Sequence[Location]
) -> list[list[Location]]:
    """Return one path per stop pair, leaving missing connections empty."""
    path = catalog.with_name("ekb.osm.pbf")
    relation = route_id.removeprefix("osm:relation:")
    graph: Graph = {}
    if relation.isdecimal() and path.is_file():
        try:
            graph = _load_graph(path, relation, path.stat().st_mtime_ns)
        except (OSError, subprocess.SubprocessError, ElementTree.ParseError, ValueError, KeyError):
            logger.warning("Could not load OSM geometry for relation %s", relation)
    if not graph:
        return [[] for _ in pairwise(stops)]
    return [
        _path(graph, a, b) if a and b and a != b else []
        for a, b in pairwise(_snap(graph, stop) for stop in stops)
    ]
