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


def build_tools(provider: GeodataProvider, provider_name: str) -> list[BaseTool]:
    tools = [build_find_nearby_tool(provider, provider_name)]
    if isinstance(provider, ObjectInventoryProvider):
        tools.append(build_collect_objects_tool(provider, provider_name))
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
