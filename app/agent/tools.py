from langchain.tools import BaseTool, ToolRuntime, tool

from app.geodata import (
    DEFAULT_LIMIT,
    DEFAULT_RADIUS_M,
    GeodataProvider,
    GeodataProviderError,
    Location,
    ObjectKind,
    ObjectInventoryProvider,
    PlaceCategory,
    RadiusMeters,
    ResultLimit,
    SearchOptions,
    SearchQuery,
    SourceAttribution,
    TransportMode,
    UnsupportedGeodataFilter,
)
from app.providers.osm import OSM_OBJECT_KINDS


def build_find_nearby_tool(
    geodata_provider: GeodataProvider | None,
    provider_name: str | None = None,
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
        source = {"provider": provider_name} if provider_name is not None else {}
        if geodata_provider is None:
            return _unsupported_source(source, "Nearby search")
        try:
            options = SearchOptions(
                query=query,
                kind=kind,
                category=category,
                transport_mode=transport_mode,
                radius_m=radius_m,
                limit=limit,
            )
            objects = geodata_provider.search_nearby(runtime.context, options)
        except UnsupportedGeodataFilter as exc:
            return {
                **source, "error": str(exc), "error_code": "unsupported_filter"
            }
        except (GeodataProviderError, ValueError) as exc:
            return {**source, "error": str(exc)}

        return {
            **source,
            "radius_m": radius_m,
            "objects": [item.model_dump(mode="json") for item in objects],
            **_attribution_fields(
                getattr(geodata_provider, "attribution", None)
            ),
        }

    return find_nearby


def build_collect_objects_tool(
    inventory_provider: ObjectInventoryProvider | None,
    provider_name: str | None = None,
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
        source = {"provider": provider_name} if provider_name is not None else {}
        if inventory_provider is None:
            return _unsupported_source(source, "Object inventory")
        if provider_name == "overpass" and kind != ObjectKind.ORGANIZATION:
            return _unsupported_source(source, "Inventory beyond organizations")
        if provider_name in ("osm_sqlite", "osm_geojson") and (
            kind is not None and kind not in OSM_OBJECT_KINDS
        ):
            return _unsupported_source(source, f"Inventory for kind '{kind}'")
        try:
            objects = inventory_provider.collect_objects(
                runtime.context, radius_m
            )
        except (GeodataProviderError, ValueError) as exc:
            return {**source, "error": str(exc)}

        if kind is not None:
            objects = [item for item in objects if item.kind == kind]
        return {
            **source,
            "radius_m": radius_m,
            "count": len(objects),
            **_attribution_fields(inventory_provider.attribution),
            "objects": [
                item.model_dump(mode="json") for item in objects
            ],
        }

    return collect_nearby_objects


def build_tools(
    *,
    geodata_provider: GeodataProvider | None,
    inventory_provider: ObjectInventoryProvider | None,
    provider_name: str | None = None,
) -> list[BaseTool]:
    tools = []
    if geodata_provider is not None or provider_name is not None:
        tools.append(build_find_nearby_tool(geodata_provider, provider_name))
    if inventory_provider is not None or provider_name is not None:
        tools.append(build_collect_objects_tool(inventory_provider, provider_name))
    return tools


def _unsupported_source(source: dict[str, str], operation: str) -> dict[str, str]:
    return {
        **source,
        "error": f"{operation} is unavailable with the selected data source.",
        "error_code": "unsupported_source",
    }


def _attribution_fields(
    attribution: SourceAttribution | None,
) -> dict[str, str]:
    if attribution is None:
        return {}
    return {
        "attribution": attribution.text,
        "attribution_url": attribution.url,
    }
