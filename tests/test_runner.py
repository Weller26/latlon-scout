from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.agent.answers import PlaceAnswer, SourceRequest
from app.agent.runner import (
    _is_langfuse_enabled,
    _select_provider,
    create_model,
    invoke_agent,
    langfuse_trace,
    run_agent,
)
from app.geodata import Location


def _mock_source_model(intent: SourceRequest | object) -> MagicMock:
    runnable = MagicMock()
    runnable.invoke.return_value = intent
    model = MagicMock()
    model.with_structured_output.return_value = runnable
    return model


class TestCreateModel:
    def test_requires_model_and_api_key(self) -> None:
        with pytest.raises(ValueError, match="MODEL and LLM_API_KEY"):
            create_model()

    def test_instantiates_chat_openai_with_env_vars(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MODEL", "test-model")
        monkeypatch.setenv("LLM_API_KEY", "test-key")
        monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
        mock_cls = MagicMock(return_value="fake-model")
        monkeypatch.setattr("langchain_openai.ChatOpenAI", mock_cls)

        assert create_model() == "fake-model"
        mock_cls.assert_called_once_with(
            model="test-model",
            api_key="test-key",
            base_url="https://llm.example.test/v1",
            timeout=30.0,
            max_retries=0,
        )


class TestLangfuseTrace:
    def test_disabled_without_keys_or_with_flag(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert _is_langfuse_enabled() is False
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
        assert _is_langfuse_enabled() is True
        monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
        assert _is_langfuse_enabled() is False

    def test_noop_when_unreachable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
        monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9999")
        monkeypatch.setattr("app.agent.runner._is_langfuse_reachable", lambda _: False)

        with langfuse_trace("test") as (trace, config):
            assert trace is None
            assert config == {}

    def test_yields_trace_and_flushes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
        monkeypatch.setattr("app.agent.runner._is_langfuse_reachable", lambda _: True)

        fake_trace = MagicMock()
        fake_client = MagicMock()
        fake_client.start_as_current_observation.return_value = nullcontext(fake_trace)
        monkeypatch.setattr("langfuse.get_client", lambda: fake_client)
        monkeypatch.setattr("langfuse.langchain.CallbackHandler", lambda: "cb")

        with langfuse_trace("test") as (trace, config):
            assert trace is fake_trace
            assert config == {"callbacks": ["cb"]}
        fake_client.flush.assert_called_once()


class TestSelectProvider:
    def test_fast_path_without_source_hint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OSM_DATA_PROVIDER", "osm_sqlite")
        model = MagicMock()
        name, routing, err = _select_provider(
            model, "Где ближайшая аптека?", None, None, {}
        )
        assert (name, routing, err) == ("osm_sqlite", "osm_sqlite", None)
        model.with_structured_output.assert_not_called()

    def test_rejects_cli_2gis_routing_with_osm_data(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OSM_DATA_PROVIDER", "osm_sqlite")
        name, routing, err = _select_provider(
            MagicMock(), "Найди кафе", "osm", "2gis", {}
        )
        assert (name, routing) == ("osm_sqlite", "2gis")
        assert err is not None

    def test_rejects_unsupported_source_in_question(self) -> None:
        model = _mock_source_model(
            SourceRequest(provider="unsupported", requires_complete_inventory=False)
        )
        _, _, err = _select_provider(
            model, "Найди кафе на Яндекс Картах", "osm_sqlite", None, {}
        )
        assert err is not None

    def test_overrides_routing_when_question_requests_osrm(self) -> None:
        model = _mock_source_model(
            SourceRequest(provider="osrm", requires_complete_inventory=False)
        )
        name, routing, err = _select_provider(
            model, "Построй маршрут через OSRM", "osm_sqlite", None, {}
        )
        assert (name, routing, err) == ("osm_sqlite", "osrm", None)

    def test_rejects_complete_inventory_on_2gis(self) -> None:
        model = _mock_source_model(
            SourceRequest(provider="2gis", requires_complete_inventory=True)
        )
        name, routing, err = _select_provider(
            model, "Собери все кафе через 2GIS", "2gis", None, {}
        )
        assert (name, routing) == ("2gis", "2gis")
        assert err is not None

    def test_rejects_invalid_structured_intent(self) -> None:
        model = _mock_source_model("not-a-source-request")
        with pytest.raises(ValueError, match="invalid source selection"):
            _select_provider(model, "По данным OSM", "osm_sqlite", None, {})


class TestInvokeAndRunAgent:
    def test_invoke_agent_returns_refusal_on_provider_error(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        monkeypatch.setattr(
            "app.agent.runner._select_provider",
            lambda *args: ("osm_sqlite", "osm_sqlite", "Отказ"),
        )
        build_agent = MagicMock()
        monkeypatch.setattr("app.agent.agent.build_agent", build_agent)

        result = invoke_agent(
            MagicMock(),
            "test",
            ekb_origin,
            requested_provider="osm_sqlite",
            structured_output=True,
        )
        assert isinstance(result.answer, PlaceAnswer)
        assert result.answer.status == "unsupported"
        assert result.answer.text == "Отказ"
        build_agent.assert_not_called()

    def test_invoke_agent_returns_structured_and_slices_history(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        monkeypatch.setenv("OSM_DATA_PROVIDER", "osm_sqlite")
        monkeypatch.setattr("app.agent.runner.build_provider", MagicMock())
        monkeypatch.setattr("app.agent.runner.build_routing_provider", MagicMock())
        monkeypatch.setattr("app.agent.runner.build_live_transit_provider", MagicMock())
        monkeypatch.setattr("app.agent.tools.build_tools", lambda *a, **kw: [])
        monkeypatch.setattr(
            "app.agent.runner._checkpoint_message_count", lambda *a: 1
        )
        expected = PlaceAnswer(status="empty", place_ids=[], text="Пусто")
        fake_graph = MagicMock()
        fake_graph.invoke.return_value = {
            "messages": [HumanMessage("old"), AIMessage("new")],
            "structured_response": expected,
        }
        monkeypatch.setattr("app.agent.agent.build_agent", lambda *a, **kw: fake_graph)

        execution = invoke_agent(
            MagicMock(),
            "найди",
            ekb_origin,
            requested_provider="osm_sqlite",
            structured_output=True,
        )
        assert execution.answer == expected
        assert len(execution.messages) == 1

    def test_run_agent_serializes_structured_answer(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        answer = PlaceAnswer(status="empty", place_ids=[], text="Нет данных")
        monkeypatch.setattr("app.agent.runner.create_model", lambda: MagicMock())
        monkeypatch.setattr(
            "app.agent.runner.langfuse_trace", lambda _: nullcontext((None, {}))
        )
        monkeypatch.setattr(
            "app.agent.runner.invoke_agent",
            lambda *a, **kw: MagicMock(answer=answer, provider="osm_sqlite"),
        )
        output = run_agent(
            "Вопрос",
            ekb_origin,
            requested_provider="osm_sqlite",
            confirm_two_gis=lambda: False,
            structured_output=True,
        )
        assert PlaceAnswer.model_validate_json(output) == answer

    def test_run_agent_raises_on_missing_answer(
        self, monkeypatch: pytest.MonkeyPatch, ekb_origin: Location
    ) -> None:
        monkeypatch.setattr("app.agent.runner.create_model", lambda: MagicMock())
        monkeypatch.setattr(
            "app.agent.runner.langfuse_trace", lambda _: nullcontext((None, {}))
        )
        monkeypatch.setattr(
            "app.agent.runner.invoke_agent",
            lambda *a, **kw: MagicMock(answer=None, provider="osm_sqlite"),
        )
        with pytest.raises(ValueError, match="did not return a structured answer"):
            run_agent(
                "Вопрос",
                ekb_origin,
                requested_provider="osm_sqlite",
                confirm_two_gis=lambda: False,
                structured_output=True,
            )
