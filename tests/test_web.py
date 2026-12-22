import json
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import ToolMessage

from app.agent.answers import PlaceAnswer
from app.agent.runner import AgentExecution
from app.geodata import Location
from app.web.access import (
    DEFAULT_BYOK_BASE_URL,
    ByokCredentials,
    build_chat_model,
    resolve_model_config,
    validate_base_url,
)
from app.web.service import (
    DEFAULT_MAX_TWO_GIS_CALLS_PER_TURN,
    _TwoGISCallLimiter,
    execute_web_query,
    extract_map_artifacts,
    max_two_gis_calls_per_turn,
    sanitize_markdown_output,
)


class TestWebAccess:
    def test_validate_base_url_defaults_and_allows_known_hosts(self) -> None:
        assert validate_base_url(None) == DEFAULT_BYOK_BASE_URL
        assert validate_base_url("https://openrouter.ai/api/v1/") == (
            "https://openrouter.ai/api/v1"
        )

    @pytest.mark.parametrize(
        "url",
        [
            "http://openrouter.ai/api/v1",
            "https://user:pass@openrouter.ai/api/v1",
            "https://openrouter.ai/api/v1?foo=bar",
            "https://127.0.0.1/v1",
            "https://evil.example.com/v1",
        ],
    )
    def test_validate_base_url_rejects_unsafe_or_unknown(self, url: str) -> None:
        with pytest.raises(ValueError):
            validate_base_url(url)

    def test_resolve_model_config_validation(self) -> None:
        with pytest.raises(ValueError, match="required"):
            resolve_model_config(None)
        with pytest.raises(ValueError, match="API key"):
            resolve_model_config(ByokCredentials(api_key="  ", model="gpt-test"))
        with pytest.raises(ValueError, match="Model name"):
            resolve_model_config(ByokCredentials(api_key="sk-test", model="  "))

        cfg = resolve_model_config(
            ByokCredentials(api_key=" sk-test ", model=" gpt-test ", base_url=None)
        )
        assert cfg.api_key == "sk-test"
        assert cfg.model == "gpt-test"
        assert cfg.base_url == DEFAULT_BYOK_BASE_URL

    def test_build_chat_model_uses_validated_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg = resolve_model_config(ByokCredentials(api_key="sk-test", model="gpt-test"))
        mock_cls = MagicMock(return_value="chat-model")
        monkeypatch.setattr("langchain_openai.ChatOpenAI", mock_cls)
        assert build_chat_model(cfg) == "chat-model"
        mock_cls.assert_called_once()


class TestWebService:
    def test_two_gis_call_limiter_enforces_limit(self) -> None:
        limiter = _TwoGISCallLimiter(2)
        assert limiter() is True
        assert limiter() is True
        assert limiter() is False
        assert limiter.calls == 2

    def test_max_two_gis_calls_per_turn_clamps_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert max_two_gis_calls_per_turn() == DEFAULT_MAX_TWO_GIS_CALLS_PER_TURN
        monkeypatch.setenv("WEB_MAX_2GIS_CALLS_PER_TURN", "not-a-number")
        assert max_two_gis_calls_per_turn() == DEFAULT_MAX_TWO_GIS_CALLS_PER_TURN
        monkeypatch.setenv("WEB_MAX_2GIS_CALLS_PER_TURN", "0")
        assert max_two_gis_calls_per_turn() == 1
        monkeypatch.setenv("WEB_MAX_2GIS_CALLS_PER_TURN", "99")
        assert max_two_gis_calls_per_turn() == 10

    def test_sanitize_markdown_output_strips_images_and_unsafe_links(self) -> None:
        raw = (
            "Смотри ![alt](https://tracker.example/p.png) "
            "[click](javascript:alert(1)) "
            "и [ok](https://example.org) "
            "data:text/html,hi"
        )
        cleaned = sanitize_markdown_output(raw)
        assert "tracker.example" not in cleaned
        assert "javascript:" not in cleaned
        assert "data:text/html" not in cleaned
        assert "[ok](https://example.org)" in cleaned

    def test_extract_map_artifacts_deduplicates_places_and_parses_route(self) -> None:
        place_payload = {
            "provider": "osm_sqlite",
            "objects": [
                {
                    "id": "p1",
                    "name": "Кафе",
                    "kind": "organization",
                    "address": "Ленина 1",
                    "location": {"latitude": 56.83, "longitude": 60.60},
                    "straight_line_distance_m": 100,
                },
                {
                    "id": "p1",
                    "name": "Кафе",
                    "location": {"latitude": 56.83, "longitude": 60.60},
                },
            ],
        }
        route_payload = {
            "provider": "osrm",
            "mode": "walking",
            "destination": {"latitude": 56.84, "longitude": 60.61},
            "destination_name": "Финиш",
            "total_distance_text": "1 км",
            "total_duration_text": "12 мин",
            "summary": "пр. Ленина",
        }
        messages = [
            ToolMessage(content=json.dumps(place_payload), tool_call_id="1"),
            ToolMessage(content=json.dumps({"error": "boom"}), tool_call_id="2"),
            ToolMessage(content=json.dumps(route_payload), tool_call_id="3"),
        ]
        places, route = extract_map_artifacts(messages)
        assert len(places) == 1
        assert places[0].id == "p1"
        assert route is not None
        assert route.destination_name == "Финиш"

    def test_execute_web_query_orders_places_by_answer_ids(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        cfg = resolve_model_config(ByokCredentials(api_key="sk-test", model="gpt-test"))
        monkeypatch.setattr("app.web.service.build_chat_model", lambda _: MagicMock())
        monkeypatch.setattr(
            "app.web.service.langfuse_trace", lambda _: nullcontext((None, {}))
        )
        msg = ToolMessage(
            content=json.dumps(
                {
                    "provider": "osm_sqlite",
                    "objects": [
                        {
                            "id": "p1",
                            "name": "Первое",
                            "location": {"latitude": 56.83, "longitude": 60.60},
                        },
                        {
                            "id": "p2",
                            "name": "Второе",
                            "location": {"latitude": 56.84, "longitude": 60.61},
                        },
                    ],
                }
            ),
            tool_call_id="1",
        )
        monkeypatch.setattr(
            "app.web.service.invoke_agent",
            lambda *a, **kw: AgentExecution(
                provider="osm_sqlite",
                answer=PlaceAnswer(
                    status="found",
                    place_ids=["p2", "p1"],
                    text="Найдено ![x](https://bad.example/img.png)",
                ),
                messages=[msg],
            ),
        )
        result = execute_web_query("кафе", ekb_origin, cfg, structured_output=True)
        assert [p.id for p in result.places] == ["p2", "p1"]
        assert "bad.example" not in result.answer_text
