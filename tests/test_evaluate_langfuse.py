from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langfuse import Evaluation
from langfuse.experiment import ExperimentItemResult, ExperimentResult

from app.agent.answers import PlaceAnswer
from app.geodata import Location
from scripts.evaluate_agent import (
    Case,
    ExpectedCall,
    ExpectedResult,
    Result,
    ToolResult,
    run_case,
)
from scripts.evaluate_langfuse import (
    RubricJudgement,
    build_experiment_report,
    build_parser,
    build_rubric_judge_evaluator,
    case_from_experiment_item,
    case_to_dataset_item,
    ensure_langfuse_client,
    evaluate_critical_error,
    evaluate_latency,
    evaluate_run_summary,
    evaluate_task_success,
    evaluate_tool_match,
    format_experiment_summary,
    run_langfuse_evaluation,
    sync_dataset,
)


def _sample_case(
    *,
    case_id: str = "category-pharmacies",
    ordered: bool = True,
    rubric: str = "Три ближайшие аптеки по порядку.",
) -> Case:
    return Case(
        id=case_id,
        location=Location(latitude=56.831126, longitude=60.544944),
        question="Какие три аптеки ближе всего в пределах 200 м?",
        expected_call=ExpectedCall(
            name="find_nearby",
            args={"category": "pharmacy", "radius_m": 200, "limit": 3},
        ),
        expected_result=ExpectedResult(
            status="found",
            place_ids=["id-1", "id-2"],
            ordered=ordered,
        ),
        rubric=rubric,
    )


def _passing_result(case: Case, *, elapsed_s: float = 1.25) -> Result:
    return Result(
        case=case,
        elapsed_s=elapsed_s,
        answer=PlaceAnswer(
            status="found",
            place_ids=["id-1", "id-2"],
            text="1. Аптека 1\n2. Аптека 2",
        ),
        calls=[
            {
                "id": "call-1",
                "name": "find_nearby",
                "args": {"category": "pharmacy", "radius_m": 200, "limit": 3},
            }
        ],
        tool_results=[
            ToolResult(
                name="find_nearby",
                call_id="call-1",
                content={
                    "objects": [
                        {"id": "id-1", "straight_line_distance_m": 50},
                        {"id": "id-2", "straight_line_distance_m": 120},
                    ]
                },
            )
        ],
    )


class TestCaseConversion:
    def test_round_trip_local_dict_item(self) -> None:
        case = _sample_case()
        item = case_to_dataset_item(case)
        reconstructed = case_from_experiment_item(item)
        assert reconstructed == case

    def test_reconstructs_from_langfuse_dataset_item_object(self) -> None:
        case = _sample_case()
        payload = case_to_dataset_item(case)
        dataset_item = SimpleNamespace(
            id=case.id,
            input=payload["input"],
            expected_output=payload["expected_output"],
            metadata={},
        )
        assert case_from_experiment_item(dataset_item) == case

    def test_missing_case_id_raises(self) -> None:
        with pytest.raises(ValueError, match="case_id"):
            case_from_experiment_item({"input": {}, "expected_output": {}, "metadata": {}})

    def test_handles_null_rubric(self) -> None:
        case = _sample_case(rubric="")
        payload = case_to_dataset_item(case)
        payload["expected_output"]["rubric"] = None
        assert case_from_experiment_item(payload).rubric == ""


class TestItemEvaluators:
    def test_passing_result_scores(self) -> None:
        result = _passing_result(_sample_case())
        assert evaluate_task_success(output=result).value == 1.0
        assert evaluate_critical_error(output=result).value is False
        assert evaluate_tool_match(output=result).value is True
        assert evaluate_latency(output=result).value == 1.25

    def test_hallucinated_id_triggers_critical_error(self) -> None:
        case = _sample_case()
        result = _passing_result(case).model_copy(
            update={
                "answer": PlaceAnswer(
                    status="found",
                    place_ids=["id-1", "invented-id"],
                    text="Ответ с выдуманным ID",
                )
            }
        )
        assert evaluate_task_success(output=result).value == 0.0
        assert evaluate_critical_error(output=result).value is True

    def test_execution_error_scores_zero_without_critical(self) -> None:
        result = Result(case=_sample_case(), elapsed_s=0.5, error="TimeoutError")
        assert evaluate_task_success(output=result).value == 0.0
        assert evaluate_critical_error(output=result).value is False
        assert evaluate_tool_match(output=result).value is False

    def test_wrong_tool_args_fails_tool_match(self) -> None:
        result = _passing_result(_sample_case()).model_copy(
            update={
                "calls": [
                    {
                        "id": "call-1",
                        "name": "find_nearby",
                        "args": {"category": "cafe", "radius_m": 200, "limit": 3},
                    }
                ]
            }
        )
        assert evaluate_tool_match(output=result).value is False

    def test_rubric_judge_scores_and_applies_threshold(self) -> None:
        case = _sample_case()
        result = _passing_result(case)
        mock_runnable = MagicMock()
        mock_runnable.invoke.return_value = RubricJudgement(
            score=0.65,
            passed=True,
            reason="Хорошо, но не указаны расстояния.",
        )
        mock_model = MagicMock()
        mock_model.with_structured_output.return_value = mock_runnable

        evaluator = build_rubric_judge_evaluator(mock_model, threshold=0.7)
        scores = evaluator(output=result)
        by_name = {ev.name: ev for ev in scores}
        assert by_name["rubric_score"].value == 0.65
        assert by_name["rubric_pass"].value is False

    def test_rubric_judge_skips_empty_rubric(self) -> None:
        case = _sample_case(rubric="")
        result = _passing_result(case)
        mock_model = MagicMock()
        evaluator = build_rubric_judge_evaluator(mock_model)
        assert evaluator(output=result) == []
        mock_model.with_structured_output.return_value.invoke.assert_not_called()

    def test_rubric_judge_handles_llm_failure(self) -> None:
        case = _sample_case()
        result = _passing_result(case)
        mock_runnable = MagicMock()
        mock_runnable.invoke.side_effect = RuntimeError("LLM down")
        mock_model = MagicMock()
        mock_model.with_structured_output.return_value = mock_runnable

        evaluator = build_rubric_judge_evaluator(mock_model)
        scores = evaluator(output=result)
        by_name = {ev.name: ev for ev in scores}
        assert by_name["rubric_score"].value == 0.0
        assert by_name["rubric_pass"].value is False
        assert "RuntimeError" in (by_name["rubric_score"].comment or "")


class TestRunSummaryAndFormatting:
    def test_evaluate_run_summary_aggregates_metrics(self) -> None:
        c1 = _sample_case(case_id="c1")
        c2 = _sample_case(case_id="c2")
        r1 = _passing_result(c1, elapsed_s=1.0)
        r2 = Result(case=c2, elapsed_s=5.0, error="TimeoutError")
        items = [
            ExperimentItemResult(
                item=case_to_dataset_item(c1),
                output=r1,
                evaluations=[
                    Evaluation(name="task_success", value=1.0, data_type="NUMERIC"),
                    Evaluation(name="tool_match", value=True, data_type="BOOLEAN"),
                    Evaluation(name="critical_error", value=False, data_type="BOOLEAN"),
                    Evaluation(name="rubric_score", value=0.9, data_type="NUMERIC"),
                ],
                trace_id="t1",
            ),
            ExperimentItemResult(
                item=case_to_dataset_item(c2),
                output=r2,
                evaluations=[
                    Evaluation(name="task_success", value=0.0, data_type="NUMERIC"),
                    Evaluation(name="tool_match", value=False, data_type="BOOLEAN"),
                    Evaluation(name="critical_error", value=False, data_type="BOOLEAN"),
                    Evaluation(name="rubric_score", value=0.5, data_type="NUMERIC"),
                ],
                trace_id="t2",
            ),
        ]
        summary = {ev.name: ev.value for ev in evaluate_run_summary(item_results=items)}
        assert summary["task_success_rate"] == 0.5
        assert summary["tool_match_rate"] == 0.5
        assert summary["critical_error_count"] == 0
        assert summary["error_count"] == 1
        assert summary["latency_p90_s"] == 5.0
        assert summary["rubric_score_avg"] == 0.7

        exp = ExperimentResult(
            name="latlon-scout-eval",
            run_name="test-run",
            description="",
            item_results=items,
            run_evaluations=evaluate_run_summary(item_results=items),
            experiment_id="exp-1",
            experiment_url="http://localhost:3000/exp/1",
        )
        markdown = format_experiment_summary(exp)
        assert "task_success_rate" in markdown
        assert "http://localhost:3000/exp/1" in markdown
        assert "| `c1` |" in markdown
        assert "| `c2` |" in markdown

        report_dict = build_experiment_report(exp, git_commit="25d0fc0")
        assert report_dict["git_commit"] == "25d0fc0"
        assert [item["case_id"] for item in report_dict["items"]] == ["c1", "c2"]


class TestWorkflowIntegrationMocked:
    def test_run_case_forwards_callbacks(self) -> None:
        case = _sample_case()
        captured: dict = {}
        expected_answer = PlaceAnswer(
            status="found", place_ids=["id-1", "id-2"], text="ok"
        )

        def fake_invoke(inputs, *, context, config):
            captured["context"] = context
            captured["config"] = config
            return {
                "messages": [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": "call-1",
                                "name": "find_nearby",
                                "args": {
                                    "category": "pharmacy",
                                    "radius_m": 200,
                                    "limit": 3,
                                },
                            }
                        ],
                    ),
                    ToolMessage(
                        content='{"objects": []}',
                        name="find_nearby",
                        tool_call_id="call-1",
                    ),
                ],
                "structured_response": expected_answer,
            }

        agent = MagicMock()
        agent.invoke.side_effect = fake_invoke
        cb = object()
        result = run_case(agent, case, callbacks=[cb])
        assert result.answer == expected_answer
        assert captured["config"]["callbacks"] == [cb]
        assert captured["config"]["recursion_limit"] == 16

    def test_ensure_langfuse_client_checks_keys_and_reachability(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with pytest.raises(RuntimeError, match="missing LANGFUSE_PUBLIC_KEY"):
            ensure_langfuse_client()

        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
        monkeypatch.setattr(
            "scripts.evaluate_langfuse._is_langfuse_reachable",
            lambda *a, **kw: False,
        )
        with pytest.raises(RuntimeError, match="unreachable"):
            ensure_langfuse_client()

    def test_sync_dataset_creates_dataset_and_upserts_items(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        case = _sample_case()
        monkeypatch.setattr(
            "scripts.evaluate_langfuse.load_and_validate_cases",
            lambda *a: ([case], "abc123"),
        )
        client = MagicMock()
        client.get_dataset.side_effect = RuntimeError("not found")

        count = sync_dataset(client, tmp_path / "c.json", tmp_path / "d.db", "ds")
        assert count == 1
        client.create_dataset.assert_called_once()
        client.create_dataset_item.assert_called_once()
        assert client.create_dataset_item.call_args.kwargs["id"] == case.id
        client.flush.assert_called_once()

    def test_run_langfuse_evaluation_executes_task_and_evaluators(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        case = _sample_case()
        monkeypatch.setenv("MODEL", "mock-model")
        monkeypatch.setattr(
            "scripts.evaluate_langfuse.load_and_validate_cases",
            lambda *a: ([case], "hash123"),
        )
        monkeypatch.setattr(
            "scripts.evaluate_langfuse.SqliteObjectsProvider", MagicMock()
        )
        monkeypatch.setattr(
            "scripts.evaluate_langfuse.run_case",
            lambda agent, c, *, callbacks=None: _passing_result(c),
        )

        mock_judge_runnable = MagicMock()
        mock_judge_runnable.invoke.return_value = RubricJudgement(
            score=0.95, passed=True, reason="Всё верно."
        )
        mock_judge_model = MagicMock()
        mock_judge_model.with_structured_output.return_value = mock_judge_runnable

        def fake_run_experiment(
            *,
            name,
            run_name,
            description,
            data,
            task,
            evaluators,
            run_evaluators,
            max_concurrency,
            metadata,
        ):
            item_results = []
            for item in data:
                output = task(item=item)
                evs = []
                for evaluator in evaluators:
                    out = evaluator(
                        input=item["input"],
                        output=output,
                        expected_output=item["expected_output"],
                        metadata=item["metadata"],
                    )
                    evs.extend(out if isinstance(out, list) else [out])
                item_results.append(
                    ExperimentItemResult(
                        item=item,
                        output=output,
                        evaluations=evs,
                        trace_id="trace-1",
                    )
                )
            run_evs = []
            for rev in run_evaluators:
                out = rev(item_results=item_results)
                run_evs.extend(out if isinstance(out, list) else [out])
            return ExperimentResult(
                name=name,
                run_name=run_name,
                description=description,
                item_results=item_results,
                run_evaluations=run_evs,
                experiment_id="exp-1",
                experiment_url="http://localhost:3000/exp/1",
            )

        client = MagicMock()
        client.run_experiment.side_effect = fake_run_experiment

        experiment = run_langfuse_evaluation(
            client,
            dataset_name="latlon-scout-eval",
            cases_path=tmp_path / "c.json",
            catalog=tmp_path / "d.db",
            use_local=True,
            with_judge=True,
            judge_threshold=0.7,
            agent=MagicMock(),
            judge_model=mock_judge_model,
            callback_factory=lambda: "cb",
        )
        assert len(experiment.item_results) == 1
        item_scores = {
            ev.name: ev.value for ev in experiment.item_results[0].evaluations
        }
        assert item_scores["task_success"] == 1.0
        assert item_scores["critical_error"] is False
        assert item_scores["tool_match"] is True
        assert item_scores["rubric_score"] == 0.95
        assert item_scores["rubric_pass"] is True
        run_scores = {ev.name: ev.value for ev in experiment.run_evaluations}
        assert run_scores["task_success_rate"] == 1.0
        assert run_scores["rubric_score_avg"] == 0.95
        client.flush.assert_called_once()

    def test_parser_supports_sync_and_run(self) -> None:
        parser = build_parser()
        sync_args = parser.parse_args(["sync", "--dataset", "my-ds"])
        assert sync_args.command == "sync"
        assert sync_args.dataset == "my-ds"

        run_args = parser.parse_args(
            ["run", "--local", "--judge", "--judge-threshold", "0.8", "--concurrency", "2"]
        )
        assert run_args.command == "run"
        assert run_args.local is True
        assert run_args.judge is True
        assert run_args.judge_threshold == 0.8
        assert run_args.concurrency == 2
