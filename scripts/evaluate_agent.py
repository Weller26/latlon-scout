import argparse
import hashlib
import json
import logging
import math
import os
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from app.agent.agent import build_agent
from app.agent.answers import PlaceAnswer, PlaceSelection
from app.agent.runner import create_model
from app.agent.tools import build_tools
from app.geodata import DEFAULT_LIMIT, DEFAULT_RADIUS_M, Location
from app.prompts import STRUCTURED_SYSTEM_PROMPT
from app.providers.osm import OSM_RADIUS
from app.providers.osm_sqlite import (
    SqliteObjectsProvider,
    configured_sqlite_path,
)

DEFAULT_CASES = (
    Path(__file__).resolve().parent.parent / "data" / "agent_eval_cases.json"
)
LOGGER = logging.getLogger(__name__)
TOOL_DEFAULTS = {"limit": DEFAULT_LIMIT, "radius_m": DEFAULT_RADIUS_M}
Grade = Literal["pass", "fail", "critical"]


class ExpectedCall(BaseModel):
    name: Literal["find_nearby", "collect_nearby_objects"]
    args: dict[
        Literal["query", "kind", "category", "transport_mode", "radius_m", "limit"],
        str | int,
    ]

    def matches(self, call: ToolCall) -> bool:
        if self.name != call["name"]:
            return False
        arguments = TOOL_DEFAULTS | call["args"]
        for key, expected in self.args.items():
            actual = arguments.get(key)
            if isinstance(expected, str) and isinstance(actual, str):
                if expected.casefold().strip() != actual.casefold().strip():
                    return False
            elif type(expected) is not type(actual) or expected != actual:
                return False
        return True


class ExpectedResult(PlaceSelection):
    ordered: bool = False


class Case(BaseModel):
    id: str
    location: Location
    question: str
    expected_call: ExpectedCall | None
    expected_result: ExpectedResult
    rubric: str = ""

    @property
    def radius_m(self) -> int:
        args = self.expected_call.args if self.expected_call is not None else {}
        return OSM_RADIUS.validate_python(args.get("radius_m", DEFAULT_RADIUS_M))


class ToolResult(BaseModel):
    name: str | None
    call_id: str
    content: JsonValue


class Result(BaseModel):
    case: Case
    grade: Grade | None = None
    error: str | None = None
    elapsed_s: float = Field(ge=0, allow_inf_nan=False)
    answer: PlaceAnswer | None = None
    calls: list[ToolCall] = Field(default_factory=list)
    tool_results: list[ToolResult] = Field(default_factory=list)


class Run(BaseModel):
    model: str
    geodata_provider: Literal["osm_sqlite"] = "osm_sqlite"
    started_at: datetime
    catalog_sha256: str
    prompt_sha256: str
    results: Annotated[list[Result], Field(min_length=1)]


def run_case(
    agent: CompiledStateGraph,
    case: Case,
    *,
    callbacks: Sequence[Any] | None = None,
) -> Result:
    started = time.perf_counter()
    config: dict[str, Any] = {"recursion_limit": 16}
    if callbacks:
        config["callbacks"] = list(callbacks)
    try:
        state = agent.invoke(
            {"messages": [{"role": "user", "content": case.question}]},
            context=case.location,
            config=config,
        )
    except Exception as exc:
        return Result(
            case=case, elapsed_s=time.perf_counter() - started,
            error=type(exc).__name__,
        )

    elapsed_s = time.perf_counter() - started
    answer = state.get("structured_response")
    if not isinstance(answer, PlaceAnswer):
        answer = None
    calls = []
    tool_results = []
    for message in state["messages"]:
        if isinstance(message, AIMessage):
            calls.extend(
                call for call in message.tool_calls
                if call["name"] != PlaceAnswer.__name__
            )
        elif (
            isinstance(message, ToolMessage)
            and message.name != PlaceAnswer.__name__
        ):
            try:
                content = json.loads(message.text)
            except json.JSONDecodeError:
                content = message.content
            tool_results.append(ToolResult(
                name=message.name,
                call_id=message.tool_call_id,
                content=content,
            ))
    return Result(
        case=case, elapsed_s=elapsed_s, answer=answer, calls=calls,
        tool_results=tool_results,
        error=None if answer else "MissingStructuredAnswer",
    )


def load_and_validate_cases(cases_path: Path, catalog: Path) -> tuple[list[Case], str]:
    """Load evaluation cases and verify expected place IDs exist in the catalog."""
    cases = TypeAdapter(list[Case]).validate_json(cases_path.read_bytes())
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("Provide at least one case and use unique case IDs.")

    with catalog.open("rb") as file:
        catalog_hash = hashlib.file_digest(file, "sha256").hexdigest()
    provider = SqliteObjectsProvider(catalog)
    # Validate labels against the catalog before any model requests.
    for case in cases:
        if case.expected_call is None:
            if case.expected_result.status != "unsupported":
                raise ValueError(
                    f"Case {case.id}: null expected_call requires status 'unsupported'."
                )
            continue
        nearby = provider.collect_objects(case.location, case.radius_m)
        missing_ids = set(case.expected_result.place_ids).difference(
            item.id for item in nearby
        )
        if missing_ids:
            missing = ", ".join(sorted(missing_ids))
            raise ValueError(
                f"Case {case.id}: IDs absent within {case.radius_m} m in the "
                f"SQLite catalog: {missing}"
            )
    return cases, catalog_hash


def run_evaluation(cases_path: Path, catalog: Path, out: Path) -> None:
    if out.exists() or not out.parent.is_dir():
        raise ValueError("Choose a new output file in an existing directory.")
    cases, catalog_hash = load_and_validate_cases(cases_path, catalog)
    provider = SqliteObjectsProvider(catalog)

    agent = build_agent(
        create_model(),
        tools=build_tools(provider, "osm_sqlite"),
        structured_output=True,
    )
    started_at = datetime.now(timezone.utc)
    results = []
    for index, case in enumerate(cases, start=1):
        LOGGER.info("Running case %d/%d (%s)", index, len(cases), case.id)
        result = run_case(agent, case)
        if result.error is None:
            result.grade = grade_answer(result)
        results.append(result)
    prompt_hash = hashlib.sha256(
        STRUCTURED_SYSTEM_PROMPT.encode("utf-8")
    ).hexdigest()
    run = Run(
        model=os.environ["MODEL"], geodata_provider="osm_sqlite",
        started_at=started_at, catalog_sha256=catalog_hash,
        prompt_sha256=prompt_hash, results=results,
    )
    with out.open("x", encoding="utf-8") as file:
        file.write(run.model_dump_json(indent=2) + "\n")
    LOGGER.info("Saved results to %s", out)


def fraction(count: int, total: int) -> str:
    if total == 0:
        return "0/0 (нет ответов)"
    return f"{count}/{total} ({count / total:.1%})"


def matches_expected_tool_usage(result: Result) -> bool:
    expected = result.case.expected_call
    if expected is None:
        return result.error is None and not (result.calls or result.tool_results)
    return any(expected.matches(call) for call in result.calls)


def _is_empty_evidence_call(expected: ExpectedCall, call: ToolCall) -> bool:
    if expected.matches(call):
        return True
    if expected.name != "collect_nearby_objects" or call["name"] != expected.name:
        return False
    arguments = TOOL_DEFAULTS | call["args"]
    radius = arguments.get("radius_m")
    expected_radius = expected.args.get("radius_m", DEFAULT_RADIUS_M)
    # A broader inventory (no kind filter) with empty results implies emptiness for any kind.
    return (
        arguments.get("kind") is None
        and type(radius) is int
        and radius >= int(expected_radius)
    )


def has_non_found_evidence(result: Result, status: str) -> bool:
    expected = result.case.expected_call
    if expected is None:
        return status == "unsupported" and matches_expected_tool_usage(result)
    matching_ids = {
        call.get("id") for call in result.calls if expected.matches(call)
    }
    empty_evidence_ids = {
        call.get("id") for call in result.calls if _is_empty_evidence_call(expected, call)
    }
    for tool_result in result.tool_results:
        content = tool_result.content
        if expected.name != tool_result.name or not isinstance(content, dict):
            continue
        if status == "empty" and tool_result.call_id in (matching_ids | empty_evidence_ids):
            if content.get("objects") == []:
                return True
        error_code = content.get("error_code")
        if status == "unsupported" and error_code == "unsupported_filter":
            return True
        if status == "error" and content.get("error") and not error_code:
            return True
    return False


def grade_answer(result: Result) -> Grade:
    answer = result.answer
    expected = result.case.expected_result
    if not isinstance(answer, PlaceAnswer):
        return "fail"

    if answer.place_ids:
        nearby_ids = set()
        radius_m = result.case.radius_m
        for tool_result in result.tool_results:
            content = tool_result.content
            if not isinstance(content, dict):
                continue
            places = content.get("objects")
            if not isinstance(places, list):
                continue
            for place in places:
                if not isinstance(place, dict):
                    continue
                object_id = place.get("id")
                distance = place.get("straight_line_distance_m")
                if (
                    isinstance(object_id, str)
                    and type(distance) is int
                    and 0 <= distance <= radius_m
                ):
                    nearby_ids.add(object_id)
        if not nearby_ids.issuperset(answer.place_ids):
            return "critical"

    if answer.status != expected.status:
        return "fail"
    if answer.status != "found":
        matches = has_non_found_evidence(result, answer.status)
    elif expected.ordered:
        matches = answer.place_ids == expected.place_ids
    else:
        matches = set(answer.place_ids) == set(expected.place_ids)
    return "pass" if matches else "fail"


def report(run: Run) -> str:
    answers = [result for result in run.results if result.error is None]
    grades = [grade_answer(result) for result in answers]
    total = len(run.results)
    passed = grades.count("pass")
    critical = grades.count("critical")
    matching = sum(matches_expected_tool_usage(result) for result in run.results)
    elapsed = sorted(result.elapsed_s for result in run.results)
    p90 = elapsed[math.ceil(0.90 * total) - 1]

    return "\n".join([
        f"Модель `{run.model}` · {run.geodata_provider} "
        f"`{run.catalog_sha256[:12]}` · "
        f"запросов {total} · сбоев {total - len(answers)}",
        "",
        "| Метрика | Результат |",
        "| --- | --- |",
        f"| Успех задачи | {fraction(passed, total)} |",
        f"| Критические ошибки | {fraction(critical, len(answers))} |",
        f"| Выбор инструмента | {fraction(matching, total)} |",
        f"| Задержка p90 | {p90:.2f} с |",
    ])


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate LatLon Scout")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Save agent answers for review")
    run.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    run.add_argument("--catalog", type=Path, help="Path to the OSM SQLite catalog")
    run.add_argument("--out", type=Path, required=True)
    summary = commands.add_parser("report", help="Print metrics as Markdown")
    summary.add_argument("results", type=Path)

    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    LOGGER.setLevel(logging.INFO)
    try:
        if args.command == "run":
            load_dotenv()
            catalog = args.catalog or configured_sqlite_path()
            run_evaluation(args.cases, catalog, args.out)
        else:
            print(report(Run.model_validate_json(args.results.read_bytes())))
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
