from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from langchain.agents import create_agent
from langchain.agents.middleware import ModelRequest, ModelResponse, wrap_model_call
from langchain.agents.structured_output import ToolStrategy
from langchain.tools import BaseTool
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import trim_messages
from langgraph.graph.state import CompiledStateGraph

from app.agent.answers import PlaceAnswer
from app.geodata import Location
from app.prompts import STRUCTURED_SYSTEM_PROMPT, SYSTEM_PROMPT

if TYPE_CHECKING:
    from langgraph.types import Checkpointer

_MAX_HISTORY_MESSAGES = 40


@wrap_model_call
def _trim_history(
    request: ModelRequest[Location],
    handler: Callable[[ModelRequest[Location]], ModelResponse[Any]],
) -> ModelResponse[Any]:
    if len(request.messages) <= _MAX_HISTORY_MESSAGES:
        return handler(request)
    trimmed = trim_messages(
        request.messages,
        max_tokens=_MAX_HISTORY_MESSAGES,
        token_counter=len,
        strategy="last",
        start_on="human",
        include_system=True,
    )
    return handler(request.override(messages=trimmed)) if trimmed else handler(request)


def build_agent(
    model: BaseChatModel,
    *,
    tools: Sequence[BaseTool],
    structured_output: bool = False,
    checkpointer: Checkpointer | None = None,
) -> CompiledStateGraph:
    """Build a geospatial agent that accepts a location on each invocation."""
    return create_agent(
        model=model,
        tools=tools,
        context_schema=Location,
        middleware=(_trim_history,),
        system_prompt=(
            STRUCTURED_SYSTEM_PROMPT if structured_output else SYSTEM_PROMPT
        ),
        response_format=(
            ToolStrategy(PlaceAnswer, handle_errors=False)
            if structured_output else None
        ),
        checkpointer=checkpointer,
    )
