from __future__ import annotations

import json
import logging
import os
import re
import uuid
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import dataclass, replace
from threading import Lock
from typing import TYPE_CHECKING, Any

from langchain_core.messages import ToolMessage

from app.agent.answers import PlaceAnswer
from app.agent.runner import invoke_agent, langfuse_trace
from app.geodata import Location
from app.providers import Confirmation
from app.web.access import ResolvedModelConfig, build_chat_model

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage
    from langgraph.types import Checkpointer

    from app.providers.ettu import EttuRealtimeTransitProvider

logger = logging.getLogger(__name__)

DEFAULT_MAX_TWO_GIS_CALLS_PER_TURN = 3
_MAX_ALLOWED_TWO_GIS_CALLS_PER_TURN = 10
_MARKDOWN_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((?:[^()]+|\([^()]*\))*\)")
_MARKDOWN_REF_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\[[^\]]*\]")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:[^()]+|\([^()]*\))*)\)")
_MARKDOWN_REF_DEF_RE = re.compile(r"(?m)^[ \t]{0,3}\[[^\]]+\]:[ \t]*(\S+).*$")
_UNSAFE_SCHEME_RE = re.compile(r"^(?:javascript|vbscript|data):", re.IGNORECASE)
_RAW_SCHEME_LINK_RE = re.compile(r"\b(?:javascript|vbscript|data):[^\s<>()]+", re.IGNORECASE)


class _TwoGISCallLimiter:
    """Thread-safe counter limiting 2GIS API calls within one agent turn."""

    def __init__(self, max_calls: int) -> None:
        self._max_calls = max_calls
        self._calls = 0
        self._lock = Lock()

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    def __call__(self) -> bool:
        with self._lock:
            if self._calls >= self._max_calls:
                logger.warning(
                    "Blocked 2GIS API call: per-turn limit (%d) reached.",
                    self._max_calls,
                )
                return False
            self._calls += 1
            return True


def max_two_gis_calls_per_turn() -> int:
    """Read and clamp the per-turn 2GIS API call limit from environment."""
    raw = os.getenv("WEB_MAX_2GIS_CALLS_PER_TURN", "").strip()
    if not raw:
        return DEFAULT_MAX_TWO_GIS_CALLS_PER_TURN
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_TWO_GIS_CALLS_PER_TURN
    return max(1, min(value, _MAX_ALLOWED_TWO_GIS_CALLS_PER_TURN))


class TwoGISConfirmation:
    """Serialize parallel tool calls and wait for a fresh decision per request."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._limit = _TwoGISCallLimiter(max_two_gis_calls_per_turn())
        self._declined = False
        self.pending: tuple[str, Future[bool]] | None = None

    def __call__(self) -> bool:
        with self._lock:
            if self._declined or not self._limit():
                return False
            decision = Future[bool]()
            self.pending = (uuid.uuid4().hex, decision)
            try:
                approved = decision.result(timeout=120)
            except TimeoutError:
                approved = False
            finally:
                self.pending = None
            self._declined = not approved
            return approved


def _is_unsafe_scheme(raw_url: str) -> bool:
    return bool(_UNSAFE_SCHEME_RE.match(raw_url.strip().strip("<>")))


def sanitize_markdown_output(text: str) -> str:
    """Neutralize Markdown images and unsafe URI schemes while preserving regular links."""
    if not text:
        return ""

    def _replace_image(match: re.Match[str]) -> str:
        alt = match.group(1).strip()
        return f"изображение удалено: {alt}" if alt else "изображение удалено"

    def _replace_link(match: re.Match[str]) -> str:
        label = match.group(1)
        raw_target = match.group(2).strip()
        url_part = raw_target.split(maxsplit=1)[0] if raw_target else ""
        return label if _is_unsafe_scheme(url_part) else match.group(0)

    def _replace_ref_def(match: re.Match[str]) -> str:
        return "" if _is_unsafe_scheme(match.group(1)) else match.group(0)

    cleaned = text
    # Repeat image stripping to neutralize nested image-in-image constructs.
    for _ in range(3):
        updated = _MARKDOWN_IMAGE_RE.sub(_replace_image, cleaned)
        updated = _MARKDOWN_REF_IMAGE_RE.sub(_replace_image, updated)
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = _MARKDOWN_REF_DEF_RE.sub(_replace_ref_def, cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(_replace_link, cleaned)
    cleaned = _RAW_SCHEME_LINK_RE.sub("[ссылка удалена]", cleaned)
    return cleaned


@dataclass(frozen=True)
class MapPlace:
    """Place extracted from agent tool outputs for map rendering."""

    id: str
    name: str
    kind: str | None
    address: str | None
    latitude: float
    longitude: float
    distance_m: int | None
    source: str | None


@dataclass(frozen=True)
class RouteSummary:
    """Route metadata extracted from routing tool output."""

    provider: str
    mode: str
    destination_name: str | None
    total_distance_text: str
    total_duration_text: str
    summary: str
    destination: tuple[float, float]
    geometry: tuple[tuple[float, float], ...] = ()
    origin: tuple[float, float] | None = None
    origin_name: str | None = None
    schematic_edges: tuple[int, ...] = ()
    alternatives: tuple[RouteSummary, ...] = ()


@dataclass(frozen=True)
class WebAgentResult:
    """Structured result returned to the Streamlit interface."""

    provider: str
    answer_text: str
    places: tuple[MapPlace, ...]
    route: RouteSummary | None
    cost_label: str = "нет данных"


def execute_web_query(
    question: str,
    location: Location,
    model_config: ResolvedModelConfig,
    *,
    requested_provider: str | None = None,
    confirm_two_gis: Confirmation | None = None,
    two_gis_api_key: str | None = None,
    structured_output: bool = False,
    checkpointer: Checkpointer | None = None,
    transit_provider: EttuRealtimeTransitProvider | None = None,
    thread_id: str | None = None,
) -> WebAgentResult:
    """Execute a geospatial agent query with the resolved model configuration."""
    from langchain.agents.structured_output import StructuredOutputError

    model = build_chat_model(model_config)
    normalized_two_gis_key = (two_gis_api_key or "").strip() or None

    try:
        with langfuse_trace("latlon-scout-web") as (trace, config):
            if trace is not None:
                trace.update(
                    input={"question": question},
                    metadata={
                        "model": model_config.model,
                    },
                )
            execution = invoke_agent(
                model,
                question,
                location,
                requested_provider=requested_provider,
                confirm_two_gis=confirm_two_gis,
                structured_output=structured_output,
                config=config,
                checkpointer=checkpointer,
                thread_id=thread_id,
                transit_provider=transit_provider,
                two_gis_api_key=normalized_two_gis_key,
            )
            answer = execution.answer
            if answer is None:
                raise ValueError("The model did not return an answer.")

            places, route = extract_map_artifacts(execution.messages)
            if isinstance(answer, PlaceAnswer):
                answer_text = answer.text
                if answer.place_ids:
                    id_order = {
                        place_id: idx for idx, place_id in enumerate(answer.place_ids)
                    }
                    places = tuple(
                        sorted(
                            (p for p in places if p.id in id_order),
                            key=lambda item: id_order[item.id],
                        )
                    ) or places
            else:
                answer_text = str(answer)
            answer_text = sanitize_markdown_output(answer_text)

            if trace is not None:
                trace.update(
                    output=answer_text,
                    metadata={
                        "provider": execution.provider,
                        "model": model_config.model,
                    },
                )
            return WebAgentResult(
                provider=execution.provider,
                answer_text=answer_text,
                cost_label=execution.cost_label,
                places=places,
                route=route,
            )
    except StructuredOutputError as exc:
        raise ValueError("The model returned an invalid structured answer.") from exc


def extract_map_artifacts(
    messages: Sequence[BaseMessage],
) -> tuple[tuple[MapPlace, ...], RouteSummary | None]:
    """Extract geolocated places and route summaries from tool responses."""
    places_by_key: dict[tuple[str, float, float], MapPlace] = {}
    routes: list[RouteSummary] = []

    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        payload = _parse_tool_payload(message.content)
        if not isinstance(payload, dict) or "error" in payload:
            continue

        source = _optional_str(payload.get("provider"))
        raw_objects = payload.get("objects")
        if isinstance(raw_objects, list):
            for item in raw_objects:
                place = _parse_place(item, source=source)
                if place is None:
                    continue
                dedup_key = (place.id, place.latitude, place.longitude)
                places_by_key.setdefault(dedup_key, place)

        artifact = message.artifact if isinstance(message.artifact, dict) else payload
        primary = _parse_route(payload, artifact)
        if primary is None:
            continue
        routes.append(primary)
        paths = artifact.get("alternative_paths", [])
        options = payload.get("alternatives")
        if isinstance(options, list) and isinstance(paths, list):
            for option, path in zip(options, paths, strict=False):
                if isinstance(option, dict) and isinstance(path, dict):
                    alternative = _parse_route({**payload, **option}, path)
                    if alternative is not None:
                        routes.append(alternative)

    unique = {}
    for route in routes:
        key = (route.mode, route.origin, route.destination, route.summary, route.geometry)
        unique.setdefault(key, route)
    route_summary = None
    if unique:
        first, *others = unique.values()
        route_summary = replace(first, alternatives=tuple(others))
    return tuple(places_by_key.values()), route_summary


def _parse_tool_payload(content: Any) -> dict[str, Any] | None:
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        return None
    try:
        parsed = json.loads(content)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_place(item: Any, *, source: str | None) -> MapPlace | None:
    if not isinstance(item, dict):
        return None
    loc = item.get("location")
    if not isinstance(loc, dict):
        return None
    lat = _optional_float(loc.get("latitude"))
    lon = _optional_float(loc.get("longitude"))
    if lat is None or lon is None:
        return None

    place_id = _optional_str(item.get("id")) or f"{lat:.6f},{lon:.6f}"
    name = _optional_str(item.get("name")) or "Без названия"
    distance = item.get("straight_line_distance_m")
    distance_m = int(distance) if isinstance(distance, (int, float)) else None
    return MapPlace(
        id=place_id,
        name=name,
        kind=_optional_str(item.get("kind")),
        address=_optional_str(item.get("address")),
        latitude=lat,
        longitude=lon,
        distance_m=distance_m,
        source=source,
    )


def _parse_geometry(raw: Any) -> tuple[tuple[float, float], ...]:
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        return ()
    points = []
    for pair in raw:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return ()
        lat, lon = map(_optional_float, pair)
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return ()
        points.append((lat, lon))
    return tuple(points)


def _route_point(point: Any) -> tuple[float, float] | None:
    if not isinstance(point, dict):
        return None
    lat = _optional_float(point.get("latitude"))
    lon = _optional_float(point.get("longitude"))
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _parse_route(payload: dict[str, Any], artifact: dict[str, Any]) -> RouteSummary | None:
    destination = _route_point(payload.get("destination"))
    if destination is None:
        return None

    summary = _optional_str(payload.get("summary"))
    distance_text = _optional_str(payload.get("total_distance_text"))
    duration_text = _optional_str(payload.get("total_duration_text"))
    if summary is None or distance_text is None or duration_text is None:
        return None

    geometry = _parse_geometry(artifact.get("geometry"))
    edges = artifact.get("schematic_edges")
    return RouteSummary(
        provider=_optional_str(payload.get("provider")) or "unknown",
        mode=_optional_str(payload.get("mode")) or "walking",
        destination_name=_optional_str(payload.get("destination_name")),
        total_distance_text=distance_text,
        total_duration_text=duration_text,
        summary=summary,
        destination=destination,
        origin=_route_point(payload.get("origin")),
        origin_name=_optional_str(payload.get("origin_name")),
        geometry=geometry,
        schematic_edges=tuple(
            i for i in edges if isinstance(i, int) and 0 <= i < len(geometry) - 1
        ) if isinstance(edges, list) else (),
    )


def _optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
