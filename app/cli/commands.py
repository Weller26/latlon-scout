import json
import sys
import uuid
from argparse import Namespace
from collections.abc import Sequence
from threading import Lock

from app.agent.runner import run_agent
from app.geodata import (
    GeodataProviderError,
    Location,
    NearbyObject,
    ObjectInventoryProvider,
    Route,
    RouteMode,
    RouteOptions,
    SearchOptions,
    TransportMode,
    UnsupportedGeodataFilter,
    format_distance,
    format_duration,
)
from app.providers import (
    build_live_transit_provider,
    build_provider,
    build_routing_provider,
)
from app.providers.ettu import TransitArrivalsResult
from app.providers.ettu.models import MODE_LABEL_RU

_CONFIRMATION_LOCK = Lock()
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


def chat_command(args: Namespace) -> str:
    from langgraph.checkpoint.memory import InMemorySaver

    if args.lat is None or args.lon is None:
        return (
            "Share your location or provide latitude and longitude "
            "with --lat and --lon."
        )
    location = _location(args)
    memory = InMemorySaver()
    thread_id = uuid.uuid4().hex
    sys.stdout.write(
        "Диалог с агентом. Команды: /reset — сбросить контекст, /exit — выйти.\n"
    )
    while True:
        try:
            sys.stdout.write("\nВы: ")
            sys.stdout.flush()
            question = sys.stdin.readline()
        except KeyboardInterrupt:
            sys.stdout.write("\n")
            break
        if not question:
            break
        question = question.strip()
        if not question:
            continue
        if question in {"/exit", "/quit"}:
            break
        if question in {"/reset", "/clear"}:
            memory.delete_thread(thread_id)
            thread_id = uuid.uuid4().hex
            sys.stdout.write("Контекст диалога очищен.\n")
            continue
        try:
            answer = run_agent(
                question,
                location,
                requested_provider=args.provider,
                confirm_two_gis=_confirm_two_gis,
                structured_output=args.json,
                requested_routing_provider=args.routing_provider,
                checkpointer=memory,
                thread_id=thread_id,
            )
        except (GeodataProviderError, ValueError) as exc:
            sys.stderr.write(f"Ошибка: {exc}\n")
            continue
        sys.stdout.write(f"\nАгент: {answer}\n")
    return "Диалог завершён."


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


def transit_command(args: Namespace) -> str:
    location = _location(args)
    provider = build_live_transit_provider()
    result = provider.get_transit_status(
        location,
        mode=TransportMode(args.mode),
        route_number=args.route,
        stop_name=args.stop,
        radius_m=args.radius_m,
        limit=args.limit,
    )
    if args.json:
        return result.model_dump_json(indent=2)
    return _format_transit_text(result)


def _format_speed(speed: float | None) -> str:
    return f"{speed:.0f} км/ч" if speed is not None else "неизвестна"


def _format_transit_text(result: TransitArrivalsResult) -> str:
    mode_ru = MODE_LABEL_RU[result.mode]
    route_label = f" №{result.route}" if result.route else ""
    stop_label = (
        f" до остановки «{result.target_stop_name}»"
        if result.target_stop_name
        else ""
    )
    lines = [
        f"{mode_ru}{route_label}{stop_label} ({result.city}, источник: {result.provider})",
        f"Время среза: {result.observed_at}",
    ]
    if result.arrivals:
        lines.append("")
        lines.append("Ближайшие прибытия:")
        for item in result.arrivals:
            v = item.vehicle
            direction = v.direction_label or "направление не определено"
            confirmed = "" if v.direction_confirmed else " (предположительно)"
            eta = (
                "уже на остановке"
                if item.eta_s == 0
                else f"~{format_duration(item.eta_s)}"
            )
            lines.append(
                f"- Борт {v.board_num} ({direction}{confirmed}): {eta}, "
                f"{item.stops_away} ост., {format_distance(item.distance_along_route_m)} "
                f"— {v.position_description} (скорость {_format_speed(v.velocity_kmh)}, "
                f"GPS {v.gps_age_s} с назад)"
            )
    elif result.vehicles:
        lines.append("")
        lines.append("Ближайшие борты:")
        for v in result.vehicles:
            direction = v.direction_label or "направление не определено"
            confirmed = "" if v.direction_confirmed else " (предположительно)"
            heading = f", {v.heading_ru}" if v.heading_ru else ""
            lines.append(
                f"- {mode_ru} №{v.route}, борт {v.board_num} "
                f"({direction}{confirmed}): {v.position_description} "
                f"({format_distance(v.distance_from_user_m)} от вас, "
                f"скорость {_format_speed(v.velocity_kmh)}{heading}, GPS {v.gps_age_s} с назад)"
            )
    for warning in result.warnings:
        lines.append(f"Примечание: {warning}")
    lines.append(f"Данные: {result.attribution.text} ({result.attribution.url})")
    return "\n".join(lines)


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
    for option in route.alternatives:
        lines.append(
            f"Другой вариант (~{format_duration(option.total_duration_s)}, "
            f"пешком ~{format_distance(option.walking_distance_m)})"
        )
        lines.extend(step.instruction for step in option.steps if step.route_name)
    if route.attribution is not None:
        lines.append("")
        lines.append(f"Данные: {route.attribution.text} ({route.attribution.url})")
    return "\n".join(lines)


def _confirm_two_gis() -> bool:
    if not sys.stdin.isatty():
        return False
    with _CONFIRMATION_LOCK:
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
