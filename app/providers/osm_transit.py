from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree

from app.geodata import ObjectKind, TransportMode
from app.providers.osm import OsmObject

TRANSIT_RELATION_FILTERS = (
    "r/public_transport=stop_area",
    "r/route=" + ",".join(TransportMode),
)


@dataclass(frozen=True)
class TransitMember:
    object_id: str
    role: str


@dataclass(frozen=True)
class TransitRelation:
    id: str
    kind: Literal["stop_area", "route"]
    tags: dict[str, str]
    members: tuple[TransitMember, ...]


def load_transit_relations(path: Path) -> tuple[TransitRelation, ...]:
    try:
        document = ElementTree.parse(path)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid transit relations XML from Osmium.") from exc

    relations = []
    for relation in document.iter("relation"):
        tags = {
            tag.attrib["k"]: tag.attrib["v"] for tag in relation.iter("tag")
        }
        if tags.get("public_transport") == "stop_area":
            kind: Literal["stop_area", "route"] = "stop_area"
        elif tags.get("type") == "route" and tags.get("route") in {
            mode.value for mode in TransportMode
        }:
            kind = "route"
        else:
            continue
        members = tuple(
            TransitMember(
                f"osm:{member.attrib['type']}:{member.attrib['ref']}",
                member.attrib.get("role", ""),
            )
            for member in relation.iter("member")
        )
        relations.append(TransitRelation(
            f"osm:relation:{relation.attrib['id']}", kind, tags, members,
        ))
    return tuple(relations)


def with_route_modes(
    objects: Sequence[OsmObject], relations: Sequence[TransitRelation]
) -> Iterator[OsmObject]:
    modes: dict[str, set[TransportMode]] = {}
    for relation in relations:
        if relation.kind != "route":
            continue
        mode = TransportMode(relation.tags["route"])
        for member in relation.members:
            if member.role.startswith(("stop", "platform")):
                modes.setdefault(member.object_id, set()).add(mode)
    for item in objects:
        if item.id in modes and item.kind in (
            ObjectKind.STOP, ObjectKind.STOP_POSITION, ObjectKind.STATION
        ):
            combined = modes[item.id].union(item.transport_modes)
            yield item.model_copy(update={
                "transport_modes": sorted(combined)
            })
        else:
            yield item
