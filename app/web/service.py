from __future__ import annotations

import json
import os
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Any

from langchain_core.messages import ToolMessage

from app.agent.answers import PlaceAnswer
from app.agent.runner import invoke_agent
from app.geodata import Location
from app.web.access import ResolvedModelConfig, build_chat_model

if TYPE_CHECKING:
    from langchain_core.messages import BaseMessage
    from langchain_core.runnables import RunnableConfig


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


@dataclass(frozen=True)
class WebAgentResult:
    """Structured result returned to the Streamlit interface."""

    provider: str
    answer_text: str
    places: tuple[MapPlace, ...]
    route: RouteSummary | None


class SingleUseConfirmation:
    """Allow at most a fixed number of explicitly confirmed 2GIS API calls."""

    def __init__(self, *, allowed_calls: int = 0) -> None:
        self._remaining = max(0, allowed_calls)
        self._lock = Lock()

    def __call__(self) -> bool:
        with self._lock:
            if self._remaining <= 0:
                return False
            self._remaining -= 1
            return True


def execute_web_query(
    question: str,
    location: Location,
    model_config: ResolvedModelConfig,
    *,
    requested_provider: str | None = None,
    requested_routing_provider: str | None = None,
    confirm_two_gis_calls: int = 0,
    structured_output: bool = False,
) -> WebAgentResult:
    """Execute a geospatial agent query with the resolved model configuration."""
    from langchain.agents.structured_output import StructuredOutputError
    from langfuse import get_client
    from langfuse.langchain import CallbackHandler

    model = build_chat_model(model_config)
    tracing = bool(
        os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")
    )
    langfuse = get_client() if tracing else None
    config: RunnableConfig = {"callbacks": [CallbackHandler()] if tracing else []}
    observation = (
        langfuse.start_as_current_observation(
            name="latlon-scout-web", as_type="agent"
        )
        if langfuse is not None
        else nullcontext()
    )
    confirmation = SingleUseConfirmation(allowed_calls=confirm_two_gis_calls)

    try:
        with observation as trace:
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
                confirm_two_gis=confirmation,
                structured_output=structured_output,
                config=config,
                requested_routing_provider=requested_routing_provider,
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
                places=places,
                route=route,
            )
    except StructuredOutputError as exc:
        raise ValueError("The model returned an invalid structured answer.") from exc
    finally:
        if langfuse is not None:
            langfuse.flush()


def extract_map_artifacts(
    messages: Sequence[BaseMessage],
) -> tuple[tuple[MapPlace, ...], RouteSummary | None]:
    """Extract geolocated places and route summaries from tool responses."""
    places_by_key: dict[tuple[str, float, float], MapPlace] = {}
    route_summary: RouteSummary | None = None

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

        parsed_route = _parse_route(payload)
        if parsed_route is not None:
            route_summary = parsed_route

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


def _parse_route(payload: dict[str, Any]) -> RouteSummary | None:
    dest = payload.get("destination")
    if not isinstance(dest, dict):
        return None
    dest_lat = _optional_float(dest.get("latitude"))
    dest_lon = _optional_float(dest.get("longitude"))
    if dest_lat is None or dest_lon is None:
        return None

    summary = _optional_str(payload.get("summary"))
    distance_text = _optional_str(payload.get("total_distance_text"))
    duration_text = _optional_str(payload.get("total_duration_text"))
    if summary is None or distance_text is None or duration_text is None:
        return None

    return RouteSummary(
        provider=_optional_str(payload.get("provider")) or "unknown",
        mode=_optional_str(payload.get("mode")) or "walking",
        destination_name=_optional_str(payload.get("destination_name")),
        total_distance_text=distance_text,
        total_duration_text=duration_text,
        summary=summary,
        destination=(dest_lat, dest_lon),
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
