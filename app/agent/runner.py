from __future__ import annotations

import os
import re
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from app.agent.answers import PlaceAnswer, SourceRequest
from app.geodata import Location
from app.prompts.prompts import SOURCE_REQUEST_PROMPT
from app.providers import (
    Confirmation,
    build_provider,
    is_osm_provider,
    resolve_provider,
)

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import BaseMessage
    from langchain_core.runnables import RunnableConfig


_UNSUPPORTED_SOURCE = "С выбранным источником невозможно ответить на запрос."
_SOURCE_HINT = re.compile(
    r"\b(?:osm(?:_sqlite|_geojson)?|open[ -]*street[ -]*maps?|sqlite|geojson|"
    r"overpass|(?:2|два|дубль)[ -]*(?:gis|гис)|яндекс\w*|yandex|"
    r"google[ -]*(?:maps|карт\w*)|apple maps|bing maps|maps\.me|"
    r"по\s+(?:открытым\s+)?данным|источник\w*|"
    r"according\s+to|data\s+(?:from|source))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class AgentExecution:
    provider: str
    answer: PlaceAnswer | str | None
    messages: Sequence[BaseMessage] = ()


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


def run_agent(
    question: str,
    location: Location,
    *,
    requested_provider: str | None,
    confirm_two_gis: Confirmation,
    structured_output: bool = False,
) -> str:
    from langchain.agents.structured_output import StructuredOutputError
    from langfuse import get_client
    from langfuse.langchain import CallbackHandler

    model = create_model()
    tracing = bool(
        os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")
    )
    langfuse = get_client() if tracing else None
    config: RunnableConfig = {"callbacks": [CallbackHandler()] if tracing else []}
    observation = (
        langfuse.start_as_current_observation(name="latlon-scout", as_type="agent")
        if langfuse is not None else nullcontext()
    )
    try:
        with observation as trace:
            if trace is not None:
                trace.update(input={"question": question})
            execution = invoke_agent(
                model, question, location, requested_provider=requested_provider,
                confirm_two_gis=confirm_two_gis,
                structured_output=structured_output, config=config,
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
            return output
    except StructuredOutputError as exc:
        raise ValueError(
            "The model returned an invalid structured answer."
        ) from exc
    finally:
        if langfuse is not None:
            langfuse.flush()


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
) -> AgentExecution:
    from app.agent.agent import build_agent
    from app.agent.tools import build_tools

    config = {"recursion_limit": 16, **(config or {})}
    name, error = _select_provider(model, question, requested_provider, config)
    if error is not None:
        return _refusal(name, error, structured_output)

    try:
        provider = build_provider(
            name, catalog=catalog, confirm_two_gis=confirm_two_gis
        )
    except ValueError:
        return _refusal(name, _UNSUPPORTED_SOURCE, structured_output)

    tools = build_tools(provider, name)
    agent = build_agent(model, tools=tools, structured_output=structured_output)
    result = agent.invoke(
        {"messages": [{"role": "user", "content": question}]},
        context=location,
        config=config,
    )
    messages = result["messages"]
    if structured_output:
        answer = result.get("structured_response")
        return AgentExecution(
            name, answer if isinstance(answer, PlaceAnswer) else None, messages
        )
    return AgentExecution(name, messages[-1].text, messages)


def _select_provider(
    model: BaseChatModel,
    question: str,
    requested_provider: str | None,
    config: RunnableConfig,
) -> tuple[str, str | None]:
    source = requested_provider or "osm"
    if source != "2gis" and not _SOURCE_HINT.search(question):
        return resolve_provider(source), None

    intent = model.with_structured_output(
        SourceRequest, method="function_calling"
    ).invoke(
        [("system", SOURCE_REQUEST_PROMPT), ("user", question)], config=config,
    )
    if not isinstance(intent, SourceRequest):
        raise ValueError("The model returned an invalid source selection.")

    stated = intent.provider
    if stated == "unsupported":
        return resolve_provider(source), _UNSUPPORTED_SOURCE
    if stated is not None:
        if requested_provider is None or (
            requested_provider == "osm" and is_osm_provider(stated)
        ):
            source = stated
        elif stated != source and not (
            stated == "osm" and is_osm_provider(source)
        ):
            return resolve_provider(source), (
                "Источник в запросе не совпадает с источником в CLI."
            )

    name = resolve_provider(source)
    if name == "2gis" and intent.requires_complete_inventory:
        return name, _UNSUPPORTED_SOURCE
    return name, None


def _refusal(name: str, text: str, structured_output: bool) -> AgentExecution:
    answer = PlaceAnswer(status="unsupported", place_ids=[], text=text)
    return AgentExecution(name, answer if structured_output else answer.text)
