from collections.abc import Sequence

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain.tools import BaseTool
from langchain_core.language_models import BaseChatModel
from langgraph.graph.state import CompiledStateGraph

from app.agent.answers import PlaceAnswer
from app.geodata import Location
from app.prompts import STRUCTURED_SYSTEM_PROMPT, SYSTEM_PROMPT


def build_agent(
    model: BaseChatModel,
    *,
    tools: Sequence[BaseTool],
    structured_output: bool = False,
) -> CompiledStateGraph:
    """Build a geospatial agent that accepts a location on each invocation."""
    return create_agent(
        model=model,
        tools=tools,
        context_schema=Location,
        system_prompt=(
            STRUCTURED_SYSTEM_PROMPT if structured_output else SYSTEM_PROMPT
        ),
        response_format=(
            ToolStrategy(PlaceAnswer, handle_errors=False)
            if structured_output else None
        ),
    )
