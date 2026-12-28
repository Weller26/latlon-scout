from __future__ import annotations

import logging
import os
import re
import socket
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from app.agent.answers import PlaceAnswer, SourceRequest
from app.geodata import Location
from app.prompts.prompts import SOURCE_REQUEST_PROMPT
from app.providers import (
    Confirmation,
    build_live_transit_provider,
    build_provider,
    build_routing_provider,
    is_osm_provider,
    resolve_provider,
)
from app.providers.geocoding import DEFAULT_NOMINATIM_URL

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import BaseMessage
    from langchain_core.runnables import RunnableConfig
    from langgraph.types import Checkpointer

    from app.providers.ettu import EttuRealtimeTransitProvider


logger = logging.getLogger(__name__)

_UNSUPPORTED_SOURCE = "С выбранным источником невозможно ответить на запрос."
_OSM_ROUTING_SOURCES = {"osrm", "valhalla", "osm_transit"}
_SOURCE_HINT = re.compile(
    r"\b(?:osm(?:_sqlite|_geojson|_transit)?|open[ -]*street[ -]*maps?|sqlite|"
    r"geojson|overpass|osrm|valhalla|(?:2|два|дубль)[ -]*(?:gis|гис)|яндекс\w*|"
    r"yandex|google[ -]*(?:maps|карт\w*)|apple maps|bing maps|maps\.me|"
    r"по\s+(?:открытым\s+)?данным|источник\w*|"
    r"according\s+to|data\s+(?:from|source))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AgentExecution:
    provider: str
    answer: PlaceAnswer | str | None
    messages: Sequence[BaseMessage] = ()
    cost_label: str = "нет данных"


def create_model() -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    model_name = os.getenv("MODEL")
    api_key = os.getenv("LLM_API_KEY")
    if not model_name or not api_key:
        raise ValueError("Set MODEL and LLM_API_KEY in .env or the environment.")
    return ChatOpenAI(
        model=model_name,
        api_key=api_key,
        base_url=os.getenv("LLM_BASE_URL") or None,
        timeout=30.0,
        max_retries=0,
    )


def _is_langfuse_enabled() -> bool:
    flag = os.getenv("LANGFUSE_TRACING_ENABLED", "true").strip().lower()
    if flag in {"0", "false", "no", "off"}:
        return False
    return bool(
        os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")
    )


def _is_langfuse_reachable(base_url: str, *, timeout: float = 0.5) -> bool:
    parsed = urlparse(base_url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@contextmanager
def langfuse_trace(
    name: str,
) -> Iterator[tuple[Any | None, RunnableConfig]]:
    """Start a Langfuse trace if configured and reachable; otherwise no-op."""
    if not _is_langfuse_enabled():
        yield None, {}
        return

    base_url = (
        os.getenv("LANGFUSE_BASE_URL")
        or os.getenv("LANGFUSE_HOST")
        or "https://cloud.langfuse.com"
    )
    if not _is_langfuse_reachable(base_url):
        logger.warning(
            "Langfuse is unreachable at %s; continuing without tracing.",
            base_url,
        )
        yield None, {}
        return

    try:
        from langfuse import get_client
        from langfuse.langchain import CallbackHandler

        langfuse = get_client()
        callbacks = [CallbackHandler()]
        observation = langfuse.start_as_current_observation(
            name=name, as_type="agent"
        )
    except Exception as exc:
        logger.warning(
            "Failed to initialize Langfuse tracing (%s); continuing without tracing.",
            exc,
        )
        yield None, {}
        return

    config: RunnableConfig = {"callbacks": callbacks}
    try:
        with observation as trace:
            yield trace, config
    finally:
        try:
            langfuse.flush()
        except Exception as exc:
            logger.warning("Failed to flush Langfuse trace: %s", exc)


def run_agent(
    question: str,
    location: Location,
    *,
    requested_provider: str | None,
    confirm_two_gis: Confirmation,
    structured_output: bool = False,
    requested_routing_provider: str | None = None,
    checkpointer: Checkpointer | None = None,
    thread_id: str | None = None,
) -> str:
    from langchain.agents.structured_output import StructuredOutputError

    model = create_model()
    try:
        with langfuse_trace("latlon-scout") as (trace, config):
            if trace is not None:
                trace.update(input={"question": question})
            execution = invoke_agent(
                model, question, location, requested_provider=requested_provider,
                confirm_two_gis=confirm_two_gis,
                structured_output=structured_output, config=config,
                requested_routing_provider=requested_routing_provider,
                checkpointer=checkpointer,
                thread_id=thread_id,
            )
            answer = execution.answer
            if answer is None:
                raise ValueError("The model did not return a structured answer.")
            output = answer.model_dump_json(indent=2) if isinstance(
                answer, PlaceAnswer
            ) else answer
            if trace is not None:
                trace.update(
                    output=output, metadata={"provider": execution.provider}
                )
            sys.stderr.write(f"Стоимость LLM: {execution.cost_label}\n")
            return output
    except StructuredOutputError as exc:
        raise ValueError(
            "The model returned an invalid structured answer."
        ) from exc


def invoke_agent(
    model: BaseChatModel,
    question: str,
    location: Location,
    *,
    requested_provider: str | None,
    confirm_two_gis: Confirmation | None = None,
    catalog: Path | None = None,
    structured_output: bool = False,
    config: RunnableConfig | None = None,
    requested_routing_provider: str | None = None,
    checkpointer: Checkpointer | None = None,
    transit_provider: EttuRealtimeTransitProvider | None = None,
    thread_id: str | None = None,
    two_gis_api_key: str | None = None,
) -> AgentExecution:
    from langchain_core.runnables.config import merge_configs

    from app.agent.agent import build_agent
    from app.agent.cost import RequestCost
    from app.agent.tools import build_tools

    cost = RequestCost(getattr(model, "openai_api_base", None))
    config = merge_configs(
        {"recursion_limit": 16}, config, {"callbacks": [cost]}
    )
    if checkpointer is not None:
        configurable = dict(config.get("configurable") or {})
        configurable.setdefault("thread_id", thread_id or "default")
        config["configurable"] = configurable

    name, routing_name, error = _select_provider(
        model,
        question,
        requested_provider,
        requested_routing_provider,
        config,
    )
    if error is not None:
        return _refusal(name, error, structured_output, cost.label())

    try:
        provider = build_provider(
            name,
            catalog=catalog,
            confirm_two_gis=confirm_two_gis,
            two_gis_api_key=two_gis_api_key,
        )
        routing_provider = build_routing_provider(
            routing_name,
            catalog=catalog,
            confirm_two_gis=confirm_two_gis,
            two_gis_api_key=two_gis_api_key,
        )
    except ValueError:
        return _refusal(name, _UNSUPPORTED_SOURCE, structured_output, cost.label())

    live_transit_provider = (
        transit_provider or build_live_transit_provider(catalog=catalog)
        if is_osm_provider(name)
        else None
    )
    tools = build_tools(
        provider,
        name,
        routing_provider=routing_provider,
        routing_provider_name=routing_name,
        live_transit_provider=live_transit_provider,
        nominatim_url=(
            os.getenv("LOCAL_NOMINATIM_URL", "").strip() or DEFAULT_NOMINATIM_URL
        ),
    )
    previous_len = _checkpoint_message_count(checkpointer, config)
    agent = build_agent(
        model,
        tools=tools,
        structured_output=structured_output,
        checkpointer=checkpointer,
    )
    result = agent.invoke(
        {"messages": [{"role": "user", "content": question}]},
        context=location,
        config=config,
    )
    messages = result["messages"][previous_len:]
    if structured_output:
        answer = result.get("structured_response")
        return AgentExecution(
            name, answer if isinstance(answer, PlaceAnswer) else None,
            messages, cost.label(),
        )
    return AgentExecution(name, messages[-1].text, messages, cost.label())


def _checkpoint_message_count(
    checkpointer: Checkpointer | None,
    config: RunnableConfig,
) -> int:
    if checkpointer is None or isinstance(checkpointer, bool):
        return 0
    snapshot = checkpointer.get_tuple(config)
    if snapshot is None:
        return 0
    return len(snapshot.checkpoint.get("channel_values", {}).get("messages", ()))


def _select_provider(
    model: BaseChatModel,
    question: str,
    requested_provider: str | None,
    requested_routing_provider: str | None,
    config: RunnableConfig,
) -> tuple[str, str, str | None]:
    source = requested_provider or "osm"
    explicit_routing = (
        None
        if requested_routing_provider in (None, "auto")
        else requested_routing_provider
    )
    if source != "2gis" and not _SOURCE_HINT.search(question):
        resolved = resolve_provider(source)
        routing = explicit_routing or resolved
        if explicit_routing == "2gis" and is_osm_provider(resolved):
            return resolved, routing, (
                "Источник маршрута в CLI не совпадает с источником данных."
            )
        return resolved, routing, None

    intent = model.with_structured_output(
        SourceRequest, method="function_calling"
    ).invoke(
        [("system", SOURCE_REQUEST_PROMPT), ("user", question)], config=config,
    )
    if not isinstance(intent, SourceRequest):
        raise ValueError("The model returned an invalid source selection.")

    stated = intent.provider
    if stated == "unsupported":
        resolved = resolve_provider(source)
        return resolved, explicit_routing or resolved, _UNSUPPORTED_SOURCE

    routing_override = explicit_routing
    if stated in _OSM_ROUTING_SOURCES:
        if requested_provider == "2gis" or (
            explicit_routing is not None and explicit_routing != stated
        ):
            resolved = resolve_provider(source)
            return resolved, explicit_routing or resolved, (
                "Источник в запросе не совпадает с источником в CLI."
            )
        source = requested_provider or "osm"
        routing_override = stated
    elif stated is not None:
        if requested_provider is None or (
            requested_provider == "osm" and is_osm_provider(stated)
        ):
            source = stated
        elif stated != source and not (
            stated == "osm" and is_osm_provider(source)
        ):
            resolved = resolve_provider(source)
            return resolved, explicit_routing or resolved, (
                "Источник в запросе не совпадает с источником в CLI."
            )

    name = resolve_provider(source)
    routing_name = routing_override or name
    if (name == "2gis" and routing_name != "2gis") or (
        is_osm_provider(name) and routing_name == "2gis"
    ):
        return name, routing_name, (
            "Источник маршрута в CLI не совпадает с источником данных."
        )
    if name == "2gis" and intent.requires_complete_inventory:
        return name, routing_name, _UNSUPPORTED_SOURCE
    return name, routing_name, None


def _refusal(
    name: str, text: str, structured_output: bool, cost_label: str
) -> AgentExecution:
    answer = PlaceAnswer(status="unsupported", place_ids=[], text=text)
    return AgentExecution(
        name, answer if structured_output else answer.text, cost_label=cost_label
    )
