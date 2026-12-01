import argparse

from app.cli.commands import ask_command, collect_command, search_command
from app.geodata import (
    DEFAULT_LIMIT,
    DEFAULT_RADIUS_M,
    ObjectKind,
    PlaceCategory,
    TransportMode,
)
from app.providers import (
    ASK_PROVIDER_CHOICES,
    GEODATA_PROVIDER_CHOICES,
    INVENTORY_PROVIDER_CHOICES,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Search for nearby places")
    commands = parser.add_subparsers(dest="command", required=True)

    search = commands.add_parser(
        "search", help="Search directly through the configured provider"
    )
    collect = commands.add_parser(
        "collect", help="Return all matching objects in a radius as JSON"
    )
    ask = commands.add_parser("ask", help="Ask the agent a question")

    for command in (search, collect, ask):
        command.add_argument(
            "--lat", type=float, required=command is not ask, help="Latitude"
        )
        command.add_argument(
            "--lon", type=float, required=command is not ask, help="Longitude"
        )

    search.add_argument(
        "--geodata-provider", "--provider",
        choices=GEODATA_PROVIDER_CHOICES,
        help="Override the source for nearby search",
    )
    ask.add_argument(
        "--provider", "--geodata-provider", "--inventory-provider",
        action="append",
        choices=ASK_PROVIDER_CHOICES,
        help="Choose one source for all agent tools (default: OpenStreetMap)",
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

    collect.add_argument(
        "--inventory-provider", choices=INVENTORY_PROVIDER_CHOICES,
        help="Override the source for object inventory",
    )

    collect.add_argument("--radius-m", type=int, default=DEFAULT_RADIUS_M)
    ask.add_argument(
        "--json", action="store_true", help="Return a JSON answer with place IDs"
    )
    ask.add_argument("question", help="User question")

    search.set_defaults(handler=search_command)
    collect.set_defaults(handler=collect_command, inventory_provider="osm_sqlite")
    ask.set_defaults(handler=ask_command)

    args = parser.parse_args()
    if (args.lat is None) != (args.lon is None):
        parser.error("Provide --lat and --lon together.")
    if args.command == "ask":
        sources = {
            "osm" if source == "auto" else source for source in args.provider or ()
        }
        if len(sources) > 1:
            ask.error("Choose one data provider for ask.")
        args.provider = next(iter(sources), None)
    return args
