import json

from langchain.tools import BaseTool, ToolRuntime, tool
from langchain_core.messages import ToolMessage

from app.agent.routes import prefer_faster_transit, route_landmarks
from app.geodata import (
    DEFAULT_LIMIT,
    DEFAULT_RADIUS_M,
    GeodataProvider,
    GeodataProviderError,
    Location,
    ObjectInventoryProvider,
    ObjectKind,
    PlaceCategory,
    RadiusMeters,
    ResultLimit,
    RouteMode,
    RouteOptions,
    RoutingProvider,
    SearchOptions,
    SearchQuery,
    SourceAttribution,
    TransportMode,
    UnsupportedGeodataFilter,
    format_distance,
    format_duration,
)
from app.providers import is_osm_provider
from app.providers.ettu import (
    EttuRealtimeTransitProvider,
    LiveTransitMode,
    RealtimeVehicle,
)


def build_find_nearby_tool(
    provider: GeodataProvider,
    provider_name: str,
) -> BaseTool:
    """Create the nearby search tool with a place search provider."""

    @tool(parse_docstring=True)
    def find_nearby(
        runtime: ToolRuntime[Location],
        query: SearchQuery | None = None,
        kind: ObjectKind | None = None,
        category: PlaceCategory | None = None,
        transport_mode: TransportMode | None = None,
        radius_m: RadiusMeters = DEFAULT_RADIUS_M,
        limit: ResultLimit = DEFAULT_LIMIT,
    ) -> dict:
        """Find nearby places using the location supplied by the application.

        Provide a name query, an object type, or a category.
        For pharmacies use category='pharmacy'.
        For boarding platforms use kind='stop' and pass the requested mode.

        Args:
            query: Text search, such as a place name.
            kind: Place type to filter by.
            category: Place category to filter by.
            transport_mode: Transit mode, such as tram or bus.
            radius_m: Search radius in meters.
            limit: Maximum number of results.
        """
        if runtime.context is None:
            return {"error": "The user's location is missing. Ask them to share it."}
        try:
            options = SearchOptions(
                query=query,
                kind=kind,
                category=category,
                transport_mode=transport_mode,
                radius_m=radius_m,
                limit=limit,
            )
            objects = provider.search_nearby(runtime.context, options)
        except (GeodataProviderError, ValueError) as exc:
            return _tool_error(provider_name, exc)

        return {
            "provider": provider_name,
            "radius_m": radius_m,
            "objects": [item.model_dump(mode="json") for item in objects],
            **_attribution_fields(
                getattr(provider, "attribution", None)
            ),
        }

    return find_nearby


def build_collect_objects_tool(
    provider: ObjectInventoryProvider,
    provider_name: str,
) -> BaseTool:
    @tool(parse_docstring=True)
    def collect_nearby_objects(
        runtime: ToolRuntime[Location],
        radius_m: RadiusMeters = DEFAULT_RADIUS_M,
        kind: ObjectKind | None = None,
    ) -> dict:
        """Collect nearby objects and their available attributes.

        Use this for a broad inventory or for finding places related to a
        theme. The application supplies the search origin.

        Args:
            radius_m: Search radius in meters.
            kind: Optional object type, such as organization or park.
        """
        if runtime.context is None:
            return {"error": "The user's location is missing. Ask them to share it."}
        try:
            objects = provider.collect_objects(
                runtime.context, radius_m, kind=kind
            )
        except (GeodataProviderError, ValueError) as exc:
            return _tool_error(provider_name, exc)

        return {
            "provider": provider_name,
            "radius_m": radius_m,
            "count": len(objects),
            **_attribution_fields(provider.attribution),
            "objects": [
                item.model_dump(mode="json") for item in objects
            ],
        }

    return collect_nearby_objects


def build_route_tool(
    provider: RoutingProvider,
    provider_name: str,
    catalog: ObjectInventoryProvider | None = None,
) -> BaseTool:
    """Create the route building tool with a routing provider."""

    @tool(parse_docstring=True)
    def build_route(
        runtime: ToolRuntime[Location],
        destination_lat: float,
        destination_lon: float,
        mode: RouteMode | None = None,
        destination_name: str | None = None,
    ) -> dict | ToolMessage:
        """Build a route from the user's location to a destination point.

        Use this tool when the user asks how to get to a place, asks to build
        a route, or asks for road distance or travel time. If the destination
        coordinates are not given in the question, locate the target place
        first via find_nearby or collect_nearby_objects. For transit options
        use public_transit once. OSM returns up to three distinct itineraries.

        Args:
            destination_lat: Destination latitude from -90 to 90.
            destination_lon: Destination longitude from -180 to 180.
            mode: Explicit walking, driving, cycling or public_transit.
                Omit for automatic walking and transit selection.
            destination_name: Optional human-readable name of the destination.
        """
        if runtime.context is None:
            return {"error": "The user's location is missing. Ask them to share it."}
        try:
            destination = Location(
                latitude=destination_lat, longitude=destination_lon
            )
            default_mode = (
                RouteMode.PUBLIC_TRANSIT
                if provider_name == "osm_transit" else RouteMode.WALKING
            )
            options = RouteOptions(
                mode=mode or default_mode, destination_name=destination_name
            )
            route = provider.build_route(runtime.context, destination, options)
            if mode is None and is_osm_provider(provider_name):
                route = prefer_faster_transit(provider, route)
        except (GeodataProviderError, ValueError) as exc:
            return _tool_error(provider_name, exc)

        landmarks = route_landmarks(route, catalog)
        payload = {
            "provider": route.provider,
            "mode": route.mode.value,
            "origin": route.origin.model_dump(mode="json"),
            "destination": route.destination.model_dump(mode="json"),
            "destination_name": route.destination_name,
            "total_distance_m": route.total_distance_m,
            "total_distance_text": format_distance(route.total_distance_m),
            "total_duration_s": route.total_duration_s,
            "total_duration_text": format_duration(route.total_duration_s),
            "summary": route.summary,
            "steps": [
                {
                    "step": idx,
                    "instruction": step.instruction,
                    "distance_m": step.distance_m,
                    "distance_text": format_distance(step.distance_m),
                    "duration_s": step.duration_s,
                    "duration_text": format_duration(step.duration_s),
                    "street_name": step.street_name,
                    "transport_mode": step.transport_mode,
                    "route_name": step.route_name,
                    "from_stop": step.from_stop,
                    "to_stop": step.to_stop,
                    "stop_count": step.stop_count,
                    "landmarks": landmarks.get(idx, []),
                }
                for idx, step in enumerate(route.steps, start=1)
            ],
            "warnings": route.warnings,
            **_attribution_fields(
                route.attribution or getattr(provider, "attribution", None)
            ),
        }

        if route.alternatives:
            payload["alternatives"] = [
                {
                    "summary": option.summary,
                    "total_duration_text": format_duration(option.total_duration_s),
                    "walking_distance_m": option.walking_distance_m,
                    "transfers": sum(bool(s.route_name) for s in option.steps) - 1,
                    "steps": [
                        step.model_dump(
                            mode="json", exclude_none=True,
                            include={
                                "transport_mode", "route_name", "from_stop",
                                "to_stop", "stop_count", "distance_m",
                            },
                        )
                        for step in option.steps
                    ],
                }
                for option in route.alternatives
            ]
        geometry = [[p.latitude, p.longitude] for p in route.geometry]
        call_id = getattr(runtime, "tool_call_id", None)
        if not call_id:
            return {**payload, "geometry": geometry}
        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False),
            tool_call_id=call_id,
            name="build_route",
            artifact={"geometry": geometry},
        )

    return build_route


def _transit_direction(vehicle: RealtimeVehicle) -> dict:
    return vehicle.model_dump(include={
        "heading_ru", "compass_bearing_deg", "bearing_source", "bearing_confirmed",
        "direction_label", "direction_confirmed", "next_stop", "target_status",
        "toward_center",
    })


def build_live_transit_tool(
    provider: EttuRealtimeTransitProvider,
    provider_name: str = "ettu_ekb",
) -> BaseTool:
    """Create the live Yekaterinburg public transport tracking tool."""

    @tool(parse_docstring=True)
    def get_ekb_live_transit(
        runtime: ToolRuntime[Location],
        mode: LiveTransitMode = "tram",
        route_number: str | None = None,
        stop_name: str | None = None,
        radius_m: RadiusMeters = 1500,
        limit: ResultLimit = DEFAULT_LIMIT,
    ) -> dict:
        """Find live transit positions and estimated arrivals in Yekaterinburg.

        The ETTU feed covers only buses, trams and trolleybuses in Yekaterinburg.
        A null velocity means unknown speed. Use the computed position_description,
        direction_label, stops_away and eta_text instead of raw coordinates.

        Args:
            mode: Live transit type in Yekaterinburg ('bus', 'tram' or 'trolleybus').
            route_number: Optional route number, such as '18' or '36'.
            stop_name: Optional target stop name, such as 'Металлургов'.
            radius_m: Search radius in meters when route_number is omitted.
            limit: Maximum number of arrivals and vehicles to return.
        """
        if runtime.context is None:
            return {"error": "The user's location is missing. Ask them to share it."}
        try:
            result = provider.get_transit_status(
                runtime.context,
                mode=TransportMode(mode),
                route_number=route_number,
                stop_name=stop_name,
                radius_m=radius_m,
                limit=limit,
            )
        except (GeodataProviderError, ValueError) as exc:
            error = _tool_error(provider_name, exc)
            if "only for Yekaterinburg" in str(exc):
                error["error_code"] = "unsupported_city"
            return error

        return {
            "provider": result.provider,
            "city": result.city,
            "service_scope": result.service_scope,
            "mode": result.mode.value,
            "route": result.route,
            "target_stop_name": result.target_stop_name,
            "observed_at": result.observed_at,
            "arrivals": [
                {
                    "board_num": item.vehicle.board_num,
                    "route": item.vehicle.route,
                    **_transit_direction(item.vehicle),
                    "position_description": item.vehicle.position_description,
                    "target_stop_name": item.target_stop_name,
                    "stops_away": item.stops_away,
                    "distance_along_route_m": item.distance_along_route_m,
                    "distance_along_route_text": format_distance(
                        item.distance_along_route_m
                    ),
                    "eta_s": item.eta_s,
                    "eta_text": (
                        "уже на остановке"
                        if item.eta_s == 0
                        else f"~{format_duration(item.eta_s)}"
                    ),
                    "velocity_kmh": item.vehicle.velocity_kmh,
                    "gps_age_s": item.vehicle.gps_age_s,
                    "atime_local": item.vehicle.atime_local,
                }
                for item in result.arrivals
            ],
            "vehicles": [
                {
                    "board_num": vehicle.board_num,
                    "route": vehicle.route,
                    **_transit_direction(vehicle),
                    "position_description": vehicle.position_description,
                    "distance_from_user_m": vehicle.distance_from_user_m,
                    "distance_from_user_text": format_distance(
                        vehicle.distance_from_user_m
                    ),
                    "velocity_kmh": vehicle.velocity_kmh,
                    "gps_age_s": vehicle.gps_age_s,
                    "atime_local": vehicle.atime_local,
                    "location": vehicle.location.model_dump(mode="json"),
                }
                for vehicle in result.vehicles
            ],
            "warnings": result.warnings,
            **_attribution_fields(result.attribution),
        }

    return get_ekb_live_transit


def build_tools(
    provider: GeodataProvider,
    provider_name: str,
    *,
    routing_provider: RoutingProvider | None = None,
    routing_provider_name: str | None = None,
    live_transit_provider: EttuRealtimeTransitProvider | None = None,
) -> list[BaseTool]:
    tools = [build_find_nearby_tool(provider, provider_name)]
    if isinstance(provider, ObjectInventoryProvider):
        tools.append(build_collect_objects_tool(provider, provider_name))
    if routing_provider is not None:
        tools.append(
            build_route_tool(
                routing_provider,
                routing_provider_name or provider_name,
                catalog=(
                    provider if isinstance(provider, ObjectInventoryProvider) else None
                ),
            )
        )
    if live_transit_provider is not None:
        tools.append(build_live_transit_tool(live_transit_provider))
    return tools


def _tool_error(
    provider_name: str, exc: GeodataProviderError | ValueError
) -> dict[str, str]:
    result = {"provider": provider_name, "error": str(exc)}
    if isinstance(exc, UnsupportedGeodataFilter):
        result["error_code"] = "unsupported_filter"
    return result


def _attribution_fields(
    attribution: SourceAttribution | None,
) -> dict[str, str]:
    if attribution is None:
        return {}
    return {
        "attribution": attribution.text,
        "attribution_url": attribution.url,
    }
