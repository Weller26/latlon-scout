import json
import sys
from argparse import Namespace
from collections.abc import Sequence

from app.agent.runner import run_agent
from app.geodata import (
    Location,
    NearbyObject,
    ObjectInventoryProvider,
    Route,
    RouteMode,
    RouteOptions,
    SearchOptions,
    UnsupportedGeodataFilter,
    format_distance,
    format_duration,
)
from app.providers import build_provider, build_routing_provider

_MODE_NAMES_RU = {
    RouteMode.WALKING: "Пешком",
    RouteMode.DRIVING: "На автомобиле",
    RouteMode.CYCLING: "На велосипеде",
    RouteMode.PUBLIC_TRANSIT: "Общественный транспорт",
}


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
        requested_routing_provider=args.routing_provider,
    )


def route_command(args: Namespace) -> str:
    origin = _location(args)
    destination = Location(latitude=args.to_lat, longitude=args.to_lon)
    provider = build_routing_provider(
        args.provider, confirm_two_gis=_confirm_two_gis
    )
    route = provider.build_route(
        origin,
        destination,
        RouteOptions(mode=args.mode, destination_name=args.to_name),
    )
    if args.json:
        return route.model_dump_json(indent=2)
    return _format_route_text(route)


def _format_route_text(route: Route) -> str:
    mode_label = _MODE_NAMES_RU.get(route.mode, route.mode.value)
    dest_label = f"до «{route.destination_name}» " if route.destination_name else ""
    lines = [
        f"Маршрут {dest_label}({mode_label}, источник: {route.provider})",
        (
            f"Расстояние: {format_distance(route.total_distance_m)} · "
            f"Время в пути: ~{format_duration(route.total_duration_s)}"
        ),
        f"Кратко: {route.summary}",
    ]
    for warning in route.warnings:
        lines.append(f"Примечание: {warning}")
    if route.steps:
        lines.append("")
        lines.append("Пошаговое описание:")
        for index, step in enumerate(route.steps, start=1):
            meta_parts = []
            if step.distance_m > 0:
                meta_parts.append(format_distance(step.distance_m))
            if step.duration_s > 0:
                meta_parts.append(format_duration(step.duration_s))
            meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
            lines.append(f"{index}. {step.instruction}{meta}")
    if route.attribution is not None:
        lines.append("")
        lines.append(f"Данные: {route.attribution.text} ({route.attribution.url})")
    return "\n".join(lines)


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
