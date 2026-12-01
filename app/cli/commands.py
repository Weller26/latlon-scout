import json
import sys
from argparse import Namespace
from collections.abc import Sequence

from app.agent.runner import run_agent
from app.geodata import (
    Location,
    NearbyObject,
    ObjectInventoryProvider,
    SearchOptions,
    UnsupportedGeodataFilter,
)
from app.providers import build_provider


def search_command(args: Namespace) -> str:
    location = _location(args)
    provider = build_provider(args.provider, confirm_two_gis=_confirm_two_gis)
    options = SearchOptions(
        query=args.query,
        kind=args.kind,
        category=args.category,
        transport_mode=args.transport_mode,
        radius_m=args.radius_m,
        limit=args.limit,
    )
    return _objects_json(provider.search_nearby(location, options))


def collect_command(args: Namespace) -> str:
    location = _location(args)
    provider = build_provider(args.provider)
    if not isinstance(provider, ObjectInventoryProvider):
        raise UnsupportedGeodataFilter(
            f"Provider '{args.provider}' does not support object inventory."
        )
    objects = provider.collect_objects(location, args.radius_m, kind=args.kind)
    return _objects_json(objects)


def ask_command(args: Namespace) -> str:
    if args.lat is None or args.lon is None:
        return (
            "Share your location or provide latitude and longitude "
            "with --lat and --lon."
        )
    return run_agent(
        args.question,
        _location(args),
        requested_provider=args.provider,
        confirm_two_gis=_confirm_two_gis,
        structured_output=args.json,
    )


def _confirm_two_gis() -> bool:
    if not sys.stdin.isatty():
        return False
    sys.stderr.write("Send this request to 2GIS? [y/N] ")
    sys.stderr.flush()
    return sys.stdin.readline().strip().casefold() in {"y", "yes", "д", "да"}


def _location(args: Namespace) -> Location:
    return Location(latitude=args.lat, longitude=args.lon)


def _objects_json(objects: Sequence[NearbyObject]) -> str:
    return json.dumps(
        [item.model_dump(mode="json") for item in objects],
        ensure_ascii=False,
        indent=2,
    )
