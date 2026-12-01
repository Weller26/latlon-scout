import os
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING

from app.agent.answers import PlaceAnswer, SourceRequest
from app.geodata import Location
from app.providers import build_ask_providers, resolve_ask_provider
from app.prompts.prompts import SOURCE_REQUEST_PROMPT

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langchain_core.runnables import RunnableConfig

_UNSUPPORTED_SOURCE = "С выбранным источником невозможно ответить на запрос."
_OSM_SOURCES = {"osm", "osm_sqlite", "osm_geojson", "overpass"}


def run_agent(
    question: str,
    location: Location,
    *,
    requested_provider: str | None,
    confirm_two_gis: Callable[[], bool],
    structured_output: bool = False,
) -> str:
    from langchain.agents.structured_output import StructuredOutputError
    from langchain_openai import ChatOpenAI
    from langfuse import get_client
    from langfuse.langchain import CallbackHandler

    model_name = os.getenv("MODEL")
    api_key = os.getenv("LLM_API_KEY")
    if not model_name or not api_key:
        raise ValueError("Set MODEL and LLM_API_KEY in .env or the environment.")

    model = ChatOpenAI(
        model=model_name,
        api_key=api_key,
        base_url=os.getenv("LLM_BASE_URL") or None,
        timeout=30.0,
    )
    tracing = bool(
        os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")
    )
    langfuse = get_client() if tracing else None
    config: RunnableConfig = {
        "callbacks": [CallbackHandler()] if tracing else [],
        "recursion_limit": 16,
    }
    observation = (
        langfuse.start_as_current_observation(name="ask", as_type="agent")
        if langfuse is not None else nullcontext()
    )
    try:
        with observation as trace:
            if trace is not None:
                trace.update(input={"question": question})
            intent = model.with_structured_output(
                SourceRequest, method="function_calling"
            ).invoke(
                [("system", SOURCE_REQUEST_PROMPT), ("user", question)],
                config=config,
            )
            if not isinstance(intent, SourceRequest):
                raise ValueError("The model returned an invalid source selection.")

            source = requested_provider or intent.provider or "osm"
            if requested_provider == "osm" and intent.provider in _OSM_SOURCES:
                source = intent.provider
            provider = resolve_ask_provider(source)
            if trace is not None:
                trace.update(metadata={"provider": provider})

            if (
                requested_provider and intent.provider
                and source != intent.provider
                and not (intent.provider == "osm" and source in _OSM_SOURCES)
            ):
                answer = _unsupported_answer(
                    "Источник в запросе не совпадает с источником в CLI.",
                    structured_output,
                )
            elif provider == "unsupported" or (
                provider == "2gis" and intent.requires_complete_inventory
            ):
                answer = _unsupported_answer(_UNSUPPORTED_SOURCE, structured_output)
            else:
                answer = _answer_with_provider(
                    model, question, location, provider, confirm_two_gis,
                    structured_output=structured_output, config=config,
                )
            if trace is not None:
                trace.update(output=answer)
            return answer
    except StructuredOutputError as exc:
        raise ValueError(
            "The model returned an invalid structured answer."
        ) from exc
    finally:
        if langfuse is not None:
            langfuse.flush()


def _answer_with_provider(
    model: "BaseChatModel",
    question: str,
    location: Location,
    provider: str,
    confirm_two_gis: Callable[[], bool],
    *,
    structured_output: bool,
    config: "RunnableConfig",
) -> str:
    from app.agent.agent import build_agent
    from app.agent.tools import build_tools

    try:
        geodata, inventory = build_ask_providers(provider, confirm_two_gis)
    except ValueError:
        return _unsupported_answer(_UNSUPPORTED_SOURCE, structured_output)

    tools = build_tools(
        geodata_provider=geodata,
        inventory_provider=inventory,
        provider_name=provider,
    )
    agent = build_agent(model, tools=tools, structured_output=structured_output)
    result = agent.invoke(
        {"messages": [{"role": "user", "content": question}]},
        context=location,
        config=config,
    )
    if structured_output:
        answer = result.get("structured_response")
        if not isinstance(answer, PlaceAnswer):
            raise ValueError("The model did not return a structured answer.")
        return answer.model_dump_json(indent=2)
    return result["messages"][-1].text


def _unsupported_answer(text: str, structured_output: bool) -> str:
    if structured_output:
        return PlaceAnswer(
            status="unsupported", place_ids=[], text=text
        ).model_dump_json(indent=2)
    return text
