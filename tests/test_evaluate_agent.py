from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.agent.answers import PlaceAnswer
from app.geodata import Location
from scripts.evaluate_agent import (
    Case,
    ExpectedCall,
    ExpectedResult,
    Result,
    Run,
    ToolResult,
    fraction,
    grade_answer,
    has_non_found_evidence,
    load_and_validate_cases,
    matches_expected_tool_usage,
    report,
)


def _case(
    *,
    case_id: str = "c1",
    expected_call: ExpectedCall | None = None,
    status: str = "found",
    place_ids: list[str] | None = None,
    ordered: bool = False,
) -> Case:
    return Case(
        id=case_id,
        location=Location(latitude=56.83, longitude=60.60),
        question="Тестовый вопрос",
        expected_call=expected_call,
        expected_result=ExpectedResult(
            status=status,
            place_ids=place_ids if place_ids is not None else [],
            ordered=ordered,
        ),
    )


class TestExpectedCall:
    def test_matches_case_insensitive_strings_and_defaults(self) -> None:
        expected = ExpectedCall(
            name="find_nearby",
            args={"query": "Малиновка", "radius_m": 1000, "limit": 5},
        )
        assert expected.matches(
            {"id": "1", "name": "find_nearby", "args": {"query": "  малиновка "}}
        )
        assert not expected.matches(
            {"id": "1", "name": "find_nearby", "args": {"query": "Малиновка", "limit": 3}}
        )
        assert not expected.matches(
            {"id": "1", "name": "collect_nearby_objects", "args": {"query": "Малиновка"}}
        )

    def test_rejects_bool_as_int(self) -> None:
        expected = ExpectedCall(name="find_nearby", args={"limit": 1})
        assert not expected.matches(
            {"id": "1", "name": "find_nearby", "args": {"limit": True}}
        )


class TestGrading:
    def test_ordered_and_unordered_found(self) -> None:
        call = ExpectedCall(name="find_nearby", args={"category": "pharmacy"})
        ordered_case = _case(expected_call=call, place_ids=["a", "b"], ordered=True)
        unordered_case = _case(expected_call=call, place_ids=["a", "b"], ordered=False)
        tool_result = ToolResult(
            name="find_nearby",
            call_id="1",
            content={
                "objects": [
                    {"id": "a", "straight_line_distance_m": 10},
                    {"id": "b", "straight_line_distance_m": 20},
                ]
            },
        )
        reversed_answer = PlaceAnswer(status="found", place_ids=["b", "a"], text="ok")
        assert (
            grade_answer(
                Result(
                    case=ordered_case,
                    elapsed_s=1.0,
                    answer=reversed_answer,
                    tool_results=[tool_result],
                )
            )
            == "fail"
        )
        assert (
            grade_answer(
                Result(
                    case=unordered_case,
                    elapsed_s=1.0,
                    answer=reversed_answer,
                    tool_results=[tool_result],
                )
            )
            == "pass"
        )

    def test_critical_when_place_outside_radius(self) -> None:
        call = ExpectedCall(name="find_nearby", args={"radius_m": 200})
        case = _case(expected_call=call, place_ids=["a"])
        result = Result(
            case=case,
            elapsed_s=1.0,
            answer=PlaceAnswer(status="found", place_ids=["a"], text="ok"),
            tool_results=[
                ToolResult(
                    name="find_nearby",
                    call_id="1",
                    content={"objects": [{"id": "a", "straight_line_distance_m": 250}]},
                )
            ],
        )
        assert grade_answer(result) == "critical"

    def test_empty_evidence_accepts_broader_collect_inventory(self) -> None:
        expected = ExpectedCall(
            name="collect_nearby_objects",
            args={"kind": "organization", "radius_m": 200},
        )
        case = _case(expected_call=expected, status="empty")
        broader_result = Result(
            case=case,
            elapsed_s=1.0,
            answer=PlaceAnswer(status="empty", place_ids=[], text="Пусто"),
            calls=[
                {
                    "id": "call-1",
                    "name": "collect_nearby_objects",
                    "args": {"radius_m": 200},
                }
            ],
            tool_results=[
                ToolResult(
                    name="collect_nearby_objects",
                    call_id="call-1",
                    content={"objects": []},
                )
            ],
        )
        # Broader empty inventory proves no organizations exist, while tool_match remains strict.
        assert has_non_found_evidence(broader_result, "empty") is True
        assert grade_answer(broader_result) == "pass"
        assert matches_expected_tool_usage(broader_result) is False

    def test_empty_evidence_rejects_smaller_radius(self) -> None:
        expected = ExpectedCall(
            name="collect_nearby_objects",
            args={"kind": "organization", "radius_m": 200},
        )
        case = _case(expected_call=expected, status="empty")
        narrow_result = Result(
            case=case,
            elapsed_s=1.0,
            answer=PlaceAnswer(status="empty", place_ids=[], text="Пусто"),
            calls=[
                {
                    "id": "call-1",
                    "name": "collect_nearby_objects",
                    "args": {"radius_m": 100},
                }
            ],
            tool_results=[
                ToolResult(
                    name="collect_nearby_objects",
                    call_id="call-1",
                    content={"objects": []},
                )
            ],
        )
        assert has_non_found_evidence(narrow_result, "empty") is False
        assert grade_answer(narrow_result) == "fail"

    def test_unsupported_without_tool_calls(self) -> None:
        case = _case(expected_call=None, status="unsupported")
        result = Result(
            case=case,
            elapsed_s=0.5,
            answer=PlaceAnswer(status="unsupported", place_ids=[], text="Нет данных"),
        )
        assert matches_expected_tool_usage(result) is True
        assert grade_answer(result) == "pass"

    def test_unsupported_filter_and_provider_error_evidence(self) -> None:
        call = ExpectedCall(name="find_nearby", args={"category": "pharmacy"})
        unsupported_case = _case(expected_call=call, status="unsupported")
        unsupported_result = Result(
            case=unsupported_case,
            elapsed_s=0.5,
            answer=PlaceAnswer(status="unsupported", place_ids=[], text="Нет фильтра"),
            tool_results=[
                ToolResult(
                    name="find_nearby",
                    call_id="1",
                    content={"error": "bad", "error_code": "unsupported_filter"},
                )
            ],
        )
        assert grade_answer(unsupported_result) == "pass"

        error_case = _case(expected_call=call, status="error")
        error_result = Result(
            case=error_case,
            elapsed_s=0.5,
            answer=PlaceAnswer(status="error", place_ids=[], text="Сбой"),
            tool_results=[
                ToolResult(
                    name="find_nearby",
                    call_id="1",
                    content={"error": "timeout"},
                )
            ],
        )
        assert grade_answer(error_result) == "pass"


def test_fraction_and_report() -> None:
    assert fraction(0, 0) == "0/0 (нет ответов)"
    assert fraction(9, 10) == "9/10 (90.0%)"
    case = _case(expected_call=None, status="unsupported")
    run = Run(
        model="test-model",
        started_at=datetime.now(timezone.utc),
        catalog_sha256="a" * 64,
        prompt_sha256="b" * 64,
        results=[
            Result(
                case=case,
                elapsed_s=2.5,
                answer=PlaceAnswer(status="unsupported", place_ids=[], text="Отказ"),
            )
        ],
    )
    text = report(run)
    assert "test-model" in text
    assert "1/1 (100.0%)" in text


def test_load_and_validate_cases_rejects_invalid_null_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = tmp_path / "catalog.sqlite3"
    catalog.write_bytes(b"sqlite")
    cases_file = tmp_path / "cases.json"
    cases_file.write_text(
        '[{"id":"bad","location":{"lat":56.8,"lon":60.6},"question":"q",'
        '"expected_call":null,"expected_result":{"status":"empty","place_ids":[]}}]',
        encoding="utf-8",
    )
    monkeypatch.setattr("scripts.evaluate_agent.SqliteObjectsProvider", MagicMock())
    with pytest.raises(ValueError, match="requires status 'unsupported'"):
        load_and_validate_cases(cases_file, catalog)
