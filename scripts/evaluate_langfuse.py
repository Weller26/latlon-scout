from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import subprocess
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dotenv import load_dotenv
from langfuse import Evaluation
from pydantic import BaseModel, Field

from app.agent.agent import build_agent
from app.agent.runner import _is_langfuse_enabled, _is_langfuse_reachable, create_model
from app.agent.tools import build_tools
from app.prompts import STRUCTURED_SYSTEM_PROMPT
from app.prompts.prompts import RUBRIC_JUDGE_PROMPT
from app.providers.osm_sqlite import SqliteObjectsProvider, configured_sqlite_path
from scripts.evaluate_agent import (
    DEFAULT_CASES,
    Case,
    Result,
    fraction,
    grade_answer,
    load_and_validate_cases,
    matches_expected_tool_usage,
    run_case,
)

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from langfuse import Langfuse
    from langfuse.experiment import ExperimentItemResult, ExperimentResult

DEFAULT_DATASET_NAME = "latlon-scout-eval"
DEFAULT_JUDGE_THRESHOLD = 0.7
LOGGER = logging.getLogger(__name__)


class RubricJudgement(BaseModel):
    """Structured LLM-as-a-Judge score for text answer compliance."""

    score: float = Field(ge=0.0, le=1.0, description="Quality score from 0.0 to 1.0.")
    passed: bool = Field(description="Whether the answer clearly satisfies the rubric.")
    reason: str = Field(min_length=1, description="Brief explanation in Russian.")


def case_to_dataset_item(case: Case) -> dict[str, Any]:
    """Convert an evaluation Case into a Langfuse dataset / experiment item payload."""
    return {
        "input": {
            "question": case.question,
            "location": case.location.model_dump(mode="json"),
        },
        "expected_output": {
            "expected_call": (
                case.expected_call.model_dump(mode="json")
                if case.expected_call is not None
                else None
            ),
            "expected_result": case.expected_result.model_dump(mode="json"),
            "rubric": case.rubric,
        },
        "metadata": {
            "case_id": case.id,
            "radius_m": case.radius_m,
            "expected_status": case.expected_result.status,
            "ordered": case.expected_result.ordered,
        },
    }


def case_from_experiment_item(item: Any) -> Case:
    """Reconstruct a validated Case from a Langfuse DatasetItem or local dict item."""
    if isinstance(item, dict):
        input_data = item.get("input") or {}
        expected = item.get("expected_output") or {}
        metadata = item.get("metadata") or {}
        case_id = metadata.get("case_id") or item.get("id")
    else:
        input_data = getattr(item, "input", None) or {}
        expected = getattr(item, "expected_output", None) or {}
        metadata = getattr(item, "metadata", None) or {}
        case_id = metadata.get("case_id") or getattr(item, "id", None)

    if not isinstance(case_id, str) or not case_id.strip():
        raise ValueError("Experiment item is missing a valid case_id.")

    return Case.model_validate(
        {
            "id": case_id,
            "location": input_data["location"],
            "question": input_data["question"],
            "expected_call": expected.get("expected_call"),
            "expected_result": expected["expected_result"],
            "rubric": expected.get("rubric") or "",
        }
    )


def _detect_git_commit() -> str:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        return completed.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _extract_result(output: Any) -> Result | None:
    if isinstance(output, Result):
        return output
    if isinstance(output, dict):
        try:
            return Result.model_validate(output)
        except Exception:
            return None
    return None


def evaluate_task_success(*, output: Any, **kwargs: Any) -> Evaluation:
    """Evaluate exact status and place ID match against the case expectations."""
    result = _extract_result(output)
    if result is None:
        return Evaluation(
            name="task_success",
            value=0.0,
            data_type="NUMERIC",
            comment="Invalid or missing task output.",
        )
    if result.error is not None:
        return Evaluation(
            name="task_success",
            value=0.0,
            data_type="NUMERIC",
            comment=f"error={result.error}",
        )
    grade = grade_answer(result)
    return Evaluation(
        name="task_success",
        value=1.0 if grade == "pass" else 0.0,
        data_type="NUMERIC",
        comment=f"grade={grade}",
    )


def evaluate_critical_error(*, output: Any, **kwargs: Any) -> Evaluation:
    """Flag answers that cite place IDs missing from tool results in radius."""
    result = _extract_result(output)
    if result is None or result.error is not None:
        return Evaluation(
            name="critical_error",
            value=False,
            data_type="BOOLEAN",
            comment="No structured answer to check for hallucinated IDs.",
        )
    grade = grade_answer(result)
    is_critical = grade == "critical"
    return Evaluation(
        name="critical_error",
        value=is_critical,
        data_type="BOOLEAN",
        comment="Place ID absent in tool output within radius." if is_critical else "ok",
    )


def evaluate_tool_match(*, output: Any, **kwargs: Any) -> Evaluation:
    """Verify the agent invoked the expected tool and control arguments."""
    result = _extract_result(output)
    if result is None:
        return Evaluation(
            name="tool_match",
            value=False,
            data_type="BOOLEAN",
            comment="Invalid or missing task output.",
        )
    matched = matches_expected_tool_usage(result)
    called = [call.get("name") for call in result.calls]
    expected_name = (
        result.case.expected_call.name
        if result.case.expected_call is not None
        else None
    )
    return Evaluation(
        name="tool_match",
        value=matched,
        data_type="BOOLEAN",
        comment=f"expected={expected_name}, called={called}",
    )


def evaluate_latency(*, output: Any, **kwargs: Any) -> Evaluation:
    """Record per-case execution latency in seconds."""
    result = _extract_result(output)
    elapsed = round(result.elapsed_s, 3) if result is not None else 0.0
    return Evaluation(
        name="latency_s",
        value=elapsed,
        data_type="NUMERIC",
        comment=f"{elapsed:.2f}s",
    )


def build_rubric_judge_evaluator(
    judge_model: BaseChatModel,
    *,
    threshold: float = DEFAULT_JUDGE_THRESHOLD,
) -> Callable[..., list[Evaluation]]:
    """Create an LLM-as-a-Judge evaluator scoring answer text against case rubric."""
    if not 0.0 <= threshold <= 1.0:
        raise ValueError("Judge threshold must be between 0.0 and 1.0.")
    judge = judge_model.with_structured_output(
        RubricJudgement, method="function_calling"
    )

    def evaluate_rubric(*, output: Any, **kwargs: Any) -> list[Evaluation]:
        result = _extract_result(output)
        if result is None or result.answer is None or not result.case.rubric.strip():
            return []
        payload = json.dumps(
            {
                "question": result.case.question,
                "rubric": result.case.rubric,
                "expected_result": result.case.expected_result.model_dump(mode="json"),
                "actual_answer": result.answer.model_dump(mode="json"),
                "tool_results": [
                    tr.model_dump(mode="json") for tr in result.tool_results
                ],
            },
            ensure_ascii=False,
        )
        try:
            judgement = judge.invoke(
                [("system", RUBRIC_JUDGE_PROMPT), ("user", payload)]
            )
            if not isinstance(judgement, RubricJudgement):
                raise ValueError("Judge did not return a RubricJudgement.")
        except Exception as exc:
            LOGGER.warning(
                "Rubric judge failed for case %s (%s)",
                result.case.id,
                type(exc).__name__,
            )
            return [
                Evaluation(
                    name="rubric_score",
                    value=0.0,
                    data_type="NUMERIC",
                    comment=f"judge_error={type(exc).__name__}",
                ),
                Evaluation(
                    name="rubric_pass",
                    value=False,
                    data_type="BOOLEAN",
                    comment=f"judge_error={type(exc).__name__}",
                ),
            ]
        passed = judgement.passed and judgement.score >= threshold
        return [
            Evaluation(
                name="rubric_score",
                value=round(judgement.score, 3),
                data_type="NUMERIC",
                comment=judgement.reason,
            ),
            Evaluation(
                name="rubric_pass",
                value=passed,
                data_type="BOOLEAN",
                comment=f"threshold={threshold:.2f}; {judgement.reason}",
            ),
        ]

    return evaluate_rubric


def evaluate_run_summary(
    *, item_results: Sequence[ExperimentItemResult], **kwargs: Any
) -> list[Evaluation]:
    """Compute aggregate run-level metrics across all experiment items."""
    total = len(item_results)
    if total == 0:
        return [
            Evaluation(
                name="task_success_rate",
                value=0.0,
                data_type="NUMERIC",
                comment="No items evaluated.",
            )
        ]

    task_scores: list[float] = []
    tool_matches: list[bool] = []
    critical_count = 0
    error_count = 0
    latencies: list[float] = []
    rubric_scores: list[float] = []

    for item_result in item_results:
        parsed = _extract_result(item_result.output)
        if parsed is None or parsed.error is not None:
            error_count += 1
        if parsed is not None:
            latencies.append(parsed.elapsed_s)
        for ev in item_result.evaluations:
            if ev.name == "task_success" and isinstance(ev.value, (int, float)):
                task_scores.append(float(ev.value))
            elif ev.name == "tool_match" and isinstance(ev.value, bool):
                tool_matches.append(ev.value)
            elif ev.name == "critical_error" and ev.value is True:
                critical_count += 1
            elif ev.name == "rubric_score" and isinstance(ev.value, (int, float)):
                rubric_scores.append(float(ev.value))

    success_rate = sum(task_scores) / total
    tool_rate = sum(tool_matches) / total
    summary = [
        Evaluation(
            name="task_success_rate",
            value=round(success_rate, 4),
            data_type="NUMERIC",
            comment=fraction(round(sum(task_scores)), total),
        ),
        Evaluation(
            name="tool_match_rate",
            value=round(tool_rate, 4),
            data_type="NUMERIC",
            comment=fraction(sum(tool_matches), total),
        ),
        Evaluation(
            name="critical_error_count",
            value=critical_count,
            data_type="NUMERIC",
            comment=f"{critical_count} critical errors out of {total}",
        ),
        Evaluation(
            name="error_count",
            value=error_count,
            data_type="NUMERIC",
            comment=f"{error_count} execution errors out of {total}",
        ),
    ]
    if latencies:
        ordered = sorted(latencies)
        p90 = ordered[math.ceil(0.90 * len(ordered)) - 1]
        summary.append(
            Evaluation(
                name="latency_p90_s",
                value=round(p90, 3),
                data_type="NUMERIC",
                comment=f"p90={p90:.2f}s",
            )
        )
    if rubric_scores:
        avg_rubric = sum(rubric_scores) / len(rubric_scores)
        summary.append(
            Evaluation(
                name="rubric_score_avg",
                value=round(avg_rubric, 4),
                data_type="NUMERIC",
                comment=f"avg over {len(rubric_scores)} cases",
            )
        )
    return summary


def ensure_langfuse_client() -> Langfuse:
    """Validate Langfuse env configuration and reachability, then return a client."""
    if not _is_langfuse_enabled():
        raise RuntimeError(
            "Langfuse tracing is disabled or missing LANGFUSE_PUBLIC_KEY/"
            "LANGFUSE_SECRET_KEY."
        )
    base_url = (
        os.getenv("LANGFUSE_BASE_URL")
        or os.getenv("LANGFUSE_HOST")
        or "https://cloud.langfuse.com"
    )
    if not _is_langfuse_reachable(base_url, timeout=1.5):
        raise RuntimeError(
            f"Langfuse server is unreachable at {base_url}. "
            "Start it via langfuse/docker-compose.yml or check LANGFUSE_BASE_URL."
        )
    from langfuse import get_client

    return get_client()


def sync_dataset(
    client: Langfuse,
    cases_path: Path,
    catalog: Path,
    dataset_name: str,
) -> int:
    """Validate local eval cases against SQLite and upsert them into Langfuse."""
    cases, catalog_hash = load_and_validate_cases(cases_path, catalog)
    metadata = {
        "geodata_provider": "osm_sqlite",
        "catalog_sha256": catalog_hash,
    }
    try:
        client.get_dataset(dataset_name)
    except Exception:
        LOGGER.info("Creating Langfuse dataset '%s'", dataset_name)
        client.create_dataset(
            name=dataset_name,
            description="LatLon Scout geospatial evaluation dataset (OSM SQLite).",
            metadata=metadata,
        )

    for case in cases:
        payload = case_to_dataset_item(case)
        payload["metadata"]["catalog_sha256"] = catalog_hash
        client.create_dataset_item(
            dataset_name=dataset_name,
            id=case.id,
            input=payload["input"],
            expected_output=payload["expected_output"],
            metadata=payload["metadata"],
        )
    client.flush()
    LOGGER.info(
        "Synced %d cases to Langfuse dataset '%s'", len(cases), dataset_name
    )
    return len(cases)


def _create_judge_model(judge_model_name: str | None) -> BaseChatModel:
    if not judge_model_name:
        return create_model()
    from langchain_openai import ChatOpenAI

    api_key = os.getenv("LLM_API_KEY")
    if not api_key:
        raise ValueError("Set LLM_API_KEY in .env or the environment.")
    return ChatOpenAI(
        model=judge_model_name,
        api_key=api_key,
        base_url=os.getenv("LLM_BASE_URL") or None,
        timeout=30.0,
        max_retries=0,
    )


def run_langfuse_evaluation(
    client: Langfuse,
    *,
    dataset_name: str,
    cases_path: Path,
    catalog: Path,
    run_name: str | None = None,
    use_local: bool = False,
    with_judge: bool = False,
    judge_model_name: str | None = None,
    judge_threshold: float = DEFAULT_JUDGE_THRESHOLD,
    concurrency: int = 1,
    agent: Any | None = None,
    judge_model: BaseChatModel | None = None,
    callback_factory: Callable[[], Any] | None = None,
) -> ExperimentResult:
    """Run the agent evaluation as a Langfuse experiment and score results."""
    if concurrency < 1:
        raise ValueError("Concurrency must be at least 1.")
    cases, catalog_hash = load_and_validate_cases(cases_path, catalog)
    provider = SqliteObjectsProvider(catalog)
    if agent is None:
        agent = build_agent(
            create_model(),
            tools=build_tools(provider, "osm_sqlite"),
            structured_output=True,
        )

    if use_local:
        data: list[Any] = [case_to_dataset_item(case) for case in cases]
    else:
        dataset = client.get_dataset(dataset_name)
        if not dataset.items:
            raise ValueError(
                f"Langfuse dataset '{dataset_name}' is empty. Run 'sync' first."
            )
        data = dataset.items

    if callback_factory is None:
        from langfuse.langchain import CallbackHandler

        callback_factory = CallbackHandler

    evaluators: list[Callable[..., Any]] = [
        evaluate_task_success,
        evaluate_critical_error,
        evaluate_tool_match,
        evaluate_latency,
    ]
    if with_judge:
        resolved_judge = judge_model or _create_judge_model(judge_model_name)
        evaluators.append(
            build_rubric_judge_evaluator(resolved_judge, threshold=judge_threshold)
        )

    model_name = os.getenv("MODEL", "unknown")
    prompt_hash = hashlib.sha256(
        STRUCTURED_SYSTEM_PROMPT.encode("utf-8")
    ).hexdigest()
    git_commit = _detect_git_commit()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    resolved_run_name = run_name or f"{model_name}-{timestamp}"

    def task(*, item: Any, **kwargs: Any) -> Result:
        case = case_from_experiment_item(item)
        return run_case(agent, case, callbacks=[callback_factory()])

    experiment = client.run_experiment(
        name=dataset_name,
        run_name=resolved_run_name,
        description="LatLon Scout agent evaluation against local OSM SQLite.",
        data=data,
        task=task,
        evaluators=evaluators,
        run_evaluators=[evaluate_run_summary],
        max_concurrency=concurrency,
        metadata={
            "model": model_name,
            "git_commit": git_commit,
            "geodata_provider": "osm_sqlite",
            "catalog_sha256": catalog_hash,
            "prompt_sha256": prompt_hash,
            "with_judge": str(with_judge).lower(),
            "judge_threshold": str(judge_threshold),
        },
    )
    client.flush()
    return experiment


def build_experiment_report(
    experiment: ExperimentResult,
    *,
    git_commit: str | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable report of summary metrics and per-case details."""
    items: list[dict[str, Any]] = []
    for item_result in experiment.item_results:
        parsed = _extract_result(item_result.output)
        raw_item = item_result.item
        if isinstance(raw_item, dict):
            meta = raw_item.get("metadata") or {}
            case_id = meta.get("case_id") or raw_item.get("id")
        else:
            meta = getattr(raw_item, "metadata", None) or {}
            case_id = meta.get("case_id") or getattr(raw_item, "id", None)
        if parsed is not None:
            case_id = parsed.case.id
        items.append(
            {
                "case_id": case_id,
                "trace_id": item_result.trace_id,
                "error": parsed.error if parsed is not None else None,
                "elapsed_s": round(parsed.elapsed_s, 3) if parsed is not None else None,
                "calls": parsed.calls if parsed is not None else [],
                "answer": (
                    parsed.answer.model_dump(mode="json")
                    if parsed is not None and parsed.answer is not None
                    else None
                ),
                "evaluations": [
                    {
                        "name": ev.name,
                        "value": ev.value,
                        "comment": ev.comment,
                    }
                    for ev in item_result.evaluations
                ],
            }
        )
    return {
        "dataset": experiment.name,
        "run_name": experiment.run_name,
        "experiment_id": experiment.experiment_id,
        "experiment_url": experiment.experiment_url,
        "git_commit": git_commit or "unknown",
        "model": os.getenv("MODEL", "unknown"),
        "run_evaluations": [
            {"name": ev.name, "value": ev.value, "comment": ev.comment}
            for ev in experiment.run_evaluations
        ],
        "items": items,
    }


def format_experiment_summary(experiment: ExperimentResult) -> str:
    """Format Langfuse experiment summary metrics and per-case results as Markdown."""
    lines = [
        f"Эксперимент `{experiment.name}` · прогон `{experiment.run_name}` · "
        f"кейсов {len(experiment.item_results)}",
    ]
    if experiment.experiment_url:
        lines.append(f"URL: {experiment.experiment_url}")
    lines.extend(["", "| Метрика | Значение | Комментарий |", "| --- | --- | --- |"])
    for ev in experiment.run_evaluations:
        comment = ev.comment or ""
        lines.append(f"| `{ev.name}` | `{ev.value}` | {comment} |")

    if experiment.item_results:
        lines.extend(
            [
                "",
                "| Кейс | task_success | tool_match | critical | rubric | latency_s | Детали |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item_result in experiment.item_results:
            parsed = _extract_result(item_result.output)
            ev_map = {ev.name: ev for ev in item_result.evaluations}
            case_id = parsed.case.id if parsed is not None else "unknown"
            task_ev = ev_map.get("task_success")
            tool_ev = ev_map.get("tool_match")
            crit_ev = ev_map.get("critical_error")
            rubric_ev = ev_map.get("rubric_score")
            lat_ev = ev_map.get("latency_s")
            details = []
            if task_ev is not None and task_ev.value != 1.0 and task_ev.comment:
                details.append(task_ev.comment)
            if tool_ev is not None and tool_ev.value is False and tool_ev.comment:
                details.append(tool_ev.comment)
            if rubric_ev is not None and rubric_ev.comment:
                details.append(f"judge: {rubric_ev.comment}")
            detail_text = "; ".join(details).replace("|", "/")
            lines.append(
                f"| `{case_id}` | "
                f"`{task_ev.value if task_ev is not None else '-'}` | "
                f"`{tool_ev.value if tool_ev is not None else '-'}` | "
                f"`{crit_ev.value if crit_ev is not None else '-'}` | "
                f"`{rubric_ev.value if rubric_ev is not None else '-'}` | "
                f"`{lat_ev.value if lat_ev is not None else '-'}` | "
                f"{detail_text} |"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync datasets and run Langfuse experiments for LatLon Scout"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    sync = commands.add_parser(
        "sync", help="Upload validated local cases to a Langfuse dataset"
    )
    sync.add_argument("--dataset", default=DEFAULT_DATASET_NAME)
    sync.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    sync.add_argument("--catalog", type=Path, help="Path to the OSM SQLite catalog")

    run = commands.add_parser(
        "run", help="Run evaluation and record scores/traces in Langfuse"
    )
    run.add_argument("--dataset", default=DEFAULT_DATASET_NAME)
    run.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    run.add_argument("--catalog", type=Path, help="Path to the OSM SQLite catalog")
    run.add_argument("--run-name", help="Optional experiment run name")
    run.add_argument(
        "--local",
        action="store_true",
        help="Use local cases JSON instead of fetching the Langfuse dataset",
    )
    run.add_argument(
        "--judge",
        action="store_true",
        help="Enable optional LLM-as-a-Judge evaluation against case rubrics",
    )
    run.add_argument(
        "--judge-model",
        help="Model name for the rubric judge (defaults to MODEL)",
    )
    run.add_argument(
        "--judge-threshold",
        type=float,
        default=DEFAULT_JUDGE_THRESHOLD,
        help="Minimum rubric score required for rubric_pass=True",
    )
    run.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Max concurrent evaluation cases",
    )
    run.add_argument(
        "--out",
        type=Path,
        help="Optional path to save detailed experiment results as JSON",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    LOGGER.setLevel(logging.INFO)
    try:
        load_dotenv()
        catalog = args.catalog or configured_sqlite_path()
        client = ensure_langfuse_client()
        if args.command == "sync":
            count = sync_dataset(client, args.cases, catalog, args.dataset)
            print(f"Synced {count} cases to dataset '{args.dataset}'.")
        else:
            experiment = run_langfuse_evaluation(
                client,
                dataset_name=args.dataset,
                cases_path=args.cases,
                catalog=catalog,
                run_name=args.run_name,
                use_local=args.local,
                with_judge=args.judge,
                judge_model_name=args.judge_model,
                judge_threshold=args.judge_threshold,
                concurrency=args.concurrency,
            )
            print(format_experiment_summary(experiment))
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                report_data = build_experiment_report(
                    experiment, git_commit=_detect_git_commit()
                )
                args.out.write_text(
                    json.dumps(report_data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                LOGGER.info("Saved detailed report to %s", args.out)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
