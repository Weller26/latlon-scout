import argparse

from app.cli.commands import (
    ask_command,
    chat_command,
    collect_command,
    route_command,
    search_command,
    transit_command,
)
from app.geodata import (
    DEFAULT_LIMIT,
    DEFAULT_RADIUS_M,
    ObjectKind,
    PlaceCategory,
    RouteMode,
    TransportMode,
)
from app.providers import (
    OSM_PROVIDER_CHOICES,
    PROVIDER_CHOICES,
    ROUTING_PROVIDER_CHOICES,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Search for nearby places")
    commands = parser.add_subparsers(required=True)

    search = commands.add_parser(
        "search", help="Search directly through the configured provider"
    )
    collect = commands.add_parser(
        "collect", help="Return all matching objects in a radius as JSON"
    )
    route = commands.add_parser(
        "route", help="Build a route directly through a routing provider"
    )
    transit = commands.add_parser(
        "transit",
        help="Track live buses, trams and trolleybuses (Yekaterinburg only, ETTU)",
    )
    ask = commands.add_parser("ask", help="Ask the agent a question")
    chat = commands.add_parser(
        "chat", help="Start an interactive conversation with short-term memory"
    )

    for command in (search, collect, route, transit, ask, chat):
        command.add_argument(
            "--lat",
            type=float,
            required=command not in (ask, chat),
            help="Latitude",
        )
        command.add_argument(
            "--lon",
            type=float,
            required=command not in (ask, chat),
            help="Longitude",
        )

    for command in (search, collect, ask, chat):
        command.add_argument(
            "--provider",
            choices=OSM_PROVIDER_CHOICES if command is collect else PROVIDER_CHOICES,
            help="Choose the data source",
        )

    route.add_argument(
        "--provider",
        choices=ROUTING_PROVIDER_CHOICES,
        default="osm",
        help="Choose the routing source",
    )
    route.add_argument("--to-lat", type=float, required=True, help="Destination latitude")
    route.add_argument("--to-lon", type=float, required=True, help="Destination longitude")
    route.add_argument("--to-name", help="Optional destination name")
    route.add_argument(
        "--mode",
        type=RouteMode,
        choices=list(RouteMode),
        default=RouteMode.WALKING,
        help="Travel mode",
    )
    route.add_argument(
        "--json", action="store_true", help="Return route details as JSON"
    )

    search.add_argument("--query", help="Text search, such as a place name")
    for command in (search, collect):
        command.add_argument(
            "--kind", type=ObjectKind, choices=list(ObjectKind), help="Place type"
        )

    search.add_argument(
        "--transport-mode", type=TransportMode, choices=list(TransportMode),
        help="Transit mode for OSM search",
    )
    search.add_argument("--radius-m", type=int, default=DEFAULT_RADIUS_M)
    search.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    search.add_argument(
        "--category", type=PlaceCategory, choices=list(PlaceCategory),
        help="Place category",
    )

    collect.add_argument("--radius-m", type=int, default=DEFAULT_RADIUS_M)
    for command in (ask, chat):
        command.add_argument(
            "--routing-provider",
            choices=("auto", *ROUTING_PROVIDER_CHOICES),
            default="auto",
            help="Choose the routing backend for the agent",
        )
        command.add_argument(
            "--json", action="store_true", help="Return a JSON answer with place IDs"
        )
    ask.add_argument("question", help="User question")

    transit.add_argument(
        "--mode",
        choices=("tram", "trolleybus", "bus"),
        default="tram",
        help="Live transit mode (Yekaterinburg only)",
    )
    transit.add_argument("--route", help="Route number, e.g. 18 or 36")
    transit.add_argument("--stop", help="Target stop name, e.g. Металлургов")
    transit.add_argument("--radius-m", type=int, default=1500)
    transit.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    transit.add_argument(
        "--json", action="store_true", help="Return live transit data as JSON"
    )

    search.set_defaults(handler=search_command, provider="osm")
    collect.set_defaults(handler=collect_command, provider="osm_sqlite")
    route.set_defaults(handler=route_command)
    transit.set_defaults(handler=transit_command)
    ask.set_defaults(handler=ask_command)
    chat.set_defaults(handler=chat_command)

    args = parser.parse_args()
    if (args.lat is None) != (args.lon is None):
        parser.error("Provide --lat and --lon together.")
    return args
