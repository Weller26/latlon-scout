from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import openai
import streamlit as st
from dotenv import load_dotenv

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.geodata import GeodataProviderError, Location  # noqa: E402
from app.providers import PROVIDER_CHOICES, ROUTING_PROVIDER_CHOICES  # noqa: E402
from app.web.access import (  # noqa: E402
    DEFAULT_BYOK_BASE_URL,
    ByokCredentials,
    ResolvedModelConfig,
    resolve_model_config,
)
from app.web.cookies import read_saved_credentials, sync_credentials_cookies  # noqa: E402
from app.web.map_picker import render_interactive_map  # noqa: E402
from app.web.service import MapPlace, RouteSummary, WebAgentResult, execute_web_query  # noqa: E402

_LOCATION_PRESETS: dict[str, tuple[float, float]] = {
    "Екатеринбург — Площадь 1905 года": (56.838011, 60.597474),
    "Екатеринбург — ЖД Вокзал": (56.858665, 60.605421),
    "Екатеринбург — УрФУ (ГУК)": (56.844028, 60.653915),
    "Свои координаты": (56.831126, 60.544944),
}

_BYOK_BASE_URLS: dict[str, str] = {
    "Polza.ai": DEFAULT_BYOK_BASE_URL,
    "OpenRouter": "https://openrouter.ai/api/v1",
    "OpenAI": "https://api.openai.com/v1",
    "Свой URL": "",
}

_QUICK_PROMPTS: tuple[str, ...] = (
    "Найди три ближайшие аптеки в радиусе 300 м.",
    "Где рядом выпить кофе и потом сесть на трамвай?",
    "Что интересного есть в радиусе 400 м?",
)


def _request_cookies() -> dict[str, str] | None:
    try:
        return dict(st.context.cookies)
    except RuntimeError:
        return None


def _preset_for_base_url(base_url: str) -> str:
    for label, url in _BYOK_BASE_URLS.items():
        if url and url == base_url:
            return label
    return "Свой URL"


def _init_session_state() -> None:
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "lat" not in st.session_state:
        st.session_state.lat = 56.838011
    if "lon" not in st.session_state:
        st.session_state.lon = 60.597474
    if "location_preset" not in st.session_state:
        st.session_state.location_preset = "Екатеринбург — Площадь 1905 года"
    if "last_preset" not in st.session_state:
        st.session_state.last_preset = "Екатеринбург — Площадь 1905 года"
    if "pending_prompt" not in st.session_state:
        st.session_state.pending_prompt = None
    if st.session_state.pop("reset_confirm_two_gis", False):
        st.session_state.confirm_two_gis = False
    elif "confirm_two_gis" not in st.session_state:
        st.session_state.confirm_two_gis = False
    if "cookie_action" not in st.session_state:
        st.session_state.cookie_action = None
    if "cookie_feedback" not in st.session_state:
        st.session_state.cookie_feedback = None

    if st.session_state.pop("clear_byok_key", False):
        st.session_state.byok_api_key = ""

    if not st.session_state.get("cookies_loaded", False):
        saved = read_saved_credentials(_request_cookies())
        default_base_url = saved.base_url or DEFAULT_BYOK_BASE_URL
        default_model = saved.model or os.getenv("MODEL", "") or "gpt-4o-mini"
        st.session_state.byok_api_key = saved.api_key
        st.session_state.byok_base_url = default_base_url
        st.session_state.byok_model = default_model
        st.session_state.last_byok_preset = _preset_for_base_url(default_base_url)
        st.session_state.byok_loaded_from_cookie = bool(saved.api_key)
        st.session_state.cookies_loaded = True


def _render_sidebar() -> dict[str, Any]:
    with st.sidebar:
        st.header("Настройки")
        st.subheader("Модель и API-ключ")

        preset_options = tuple(_BYOK_BASE_URLS.keys())
        default_preset_idx = (
            preset_options.index(st.session_state.last_byok_preset)
            if st.session_state.get("last_byok_preset") in preset_options
            else 0
        )
        preset_name = st.selectbox(
            "Провайдер / Base URL",
            options=preset_options,
            index=default_preset_idx,
        )
        if st.session_state.get("last_byok_preset") != preset_name:
            if preset_name != "Свой URL":
                st.session_state.byok_base_url = _BYOK_BASE_URLS[preset_name]
            st.session_state.last_byok_preset = preset_name

        base_url = st.text_input(
            "LLM Base URL",
            key="byok_base_url",
            placeholder="https://api.openai.com/v1",
        )
        api_key = st.text_input(
            "API-ключ",
            type="password",
            key="byok_api_key",
            placeholder="sk-...",
        )
        model_name = st.text_input(
            "Модель",
            key="byok_model",
            placeholder="gpt-4o-mini / deepseek/deepseek-v4.1-flash",
        )

        col_save, col_clear = st.columns(2)
        with col_save:
            if st.button("Сохранить в cookies", width="stretch"):
                if not api_key.strip():
                    st.session_state.cookie_feedback = (
                        "warning",
                        "Сначала введите API-ключ.",
                    )
                else:
                    st.session_state.cookie_action = {
                        "id": uuid.uuid4().hex,
                        "action": "set",
                        "values": {
                            "api_key": api_key.strip(),
                            "base_url": base_url.strip(),
                            "model": model_name.strip(),
                        },
                    }
                    st.session_state.byok_loaded_from_cookie = True
                    st.session_state.cookie_feedback = (
                        "success",
                        "Ключ и настройки сохранены в cookies (на 30 дней).",
                    )
        with col_clear:
            if st.button("Удалить cookies", width="stretch"):
                st.session_state.cookie_action = {
                    "id": uuid.uuid4().hex,
                    "action": "clear",
                }
                st.session_state.clear_byok_key = True
                st.session_state.byok_loaded_from_cookie = False
                st.session_state.cookie_feedback = (
                    "info",
                    "Сохранённый ключ удалён из cookies.",
                )
                st.rerun()

        pending_action = st.session_state.get("cookie_action")
        done = sync_credentials_cookies(pending_action)
        if done and pending_action and done.get("id") == pending_action.get("id"):
            st.session_state.cookie_action = None

        feedback = st.session_state.get("cookie_feedback")
        if feedback:
            level, text = feedback
            if level == "success":
                st.success(text)
            elif level == "info":
                st.info(text)
            else:
                st.warning(text)
        elif st.session_state.get("byok_loaded_from_cookie"):
            st.caption("Ключ подставлен из cookies браузера.")

        st.caption(
            "Ключ не сохраняется на сервере. При сохранении в cookies он хранится "
            "только в вашем браузере — используйте это на доверенном устройстве."
        )

        byok_creds = ByokCredentials(
            api_key=api_key,
            model=model_name,
            base_url=base_url or None,
        )

        st.divider()
        st.subheader("Координаты")
        preset_loc = st.selectbox(
            "Быстрая точка",
            options=tuple(_LOCATION_PRESETS.keys()),
            key="location_preset",
        )
        if preset_loc != "Свои координаты":
            preset_lat, preset_lon = _LOCATION_PRESETS[preset_loc]
            if st.session_state.get("last_preset") != preset_loc:
                st.session_state.lat = preset_lat
                st.session_state.lon = preset_lon
                st.session_state.last_preset = preset_loc
        else:
            st.session_state.last_preset = preset_loc

        col_lat, col_lon = st.columns(2)
        with col_lat:
            lat = st.number_input(
                "Широта",
                min_value=-90.0,
                max_value=90.0,
                format="%.6f",
                key="lat",
            )
        with col_lon:
            lon = st.number_input(
                "Долгота",
                min_value=-180.0,
                max_value=180.0,
                format="%.6f",
                key="lon",
            )

        st.divider()
        st.subheader("Источники геоданных")
        provider_options = ("auto (osm)", *PROVIDER_CHOICES[1:])
        selected_provider = st.selectbox("Поиск мест", options=provider_options)
        requested_provider = (
            None if selected_provider == "auto (osm)" else selected_provider
        )

        routing_options = ("auto", *ROUTING_PROVIDER_CHOICES)
        selected_routing = st.selectbox("Маршруты", options=routing_options)

        confirm_two_gis = st.checkbox(
            "Разрешить 1 запрос к 2ГИС API для следующего сообщения",
            key="confirm_two_gis",
            help="Защита от случайного расхода квоты 2ГИС: флаг сбрасывается после каждого запуска.",
        )

        structured_output = st.checkbox(
            "Структурированный ответ (PlaceAnswer)",
            value=False,
            help="Полезно для точной привязки ID, но поддерживается не всеми моделями.",
        )

        if st.button("Очистить чат", width="stretch"):
            st.session_state.messages = []
            st.rerun()

    return {
        "byok": byok_creds,
        "location": Location(latitude=float(lat), longitude=float(lon)),
        "requested_provider": requested_provider,
        "requested_routing_provider": selected_routing,
        "confirm_two_gis_calls": 1 if confirm_two_gis else 0,
        "structured_output": structured_output,
    }


def _render_result_details(
    places: tuple[MapPlace, ...],
    route: RouteSummary | None,
) -> None:
    if not places and route is None:
        return
    with st.expander("Детали объектов и маршрута", expanded=False):
        if route is not None:
            dest_label = f" до «{route.destination_name}»" if route.destination_name else ""
            st.markdown(
                f"**Маршрут{dest_label}** ({route.mode}, источник: `{route.provider}`): "
                f"{route.total_distance_text}, ~{route.total_duration_text} — {route.summary}"
            )
        if places:
            rows = [
                {
                    "Название": p.name,
                    "Тип": p.kind or "—",
                    "Адрес": p.address or "—",
                    "Расстояние (м)": p.distance_m if p.distance_m is not None else "—",
                    "Источник": p.source or "—",
                }
                for p in places
            ]
            st.dataframe(rows, width="stretch", hide_index=True)


def _format_error(exc: Exception) -> str:
    if isinstance(exc, openai.AuthenticationError):
        return "Ошибка авторизации API: проверьте корректность API-ключа."
    if isinstance(exc, openai.RateLimitError):
        return "Провайдер модели вернул ограничение частоты запросов (Rate Limit)."
    if isinstance(exc, (openai.APITimeoutError, httpx.TimeoutException)):
        return "Превышено время ожидания ответа от модели или геопровайдера."
    if isinstance(exc, (openai.APIConnectionError, httpx.RequestError)):
        return "Не удалось подключиться к API модели. Проверьте `LLM Base URL` и сеть."
    if isinstance(exc, openai.APIStatusError):
        return f"API модели вернул ошибку HTTP {exc.status_code}."
    if isinstance(exc, (GeodataProviderError, ValueError)):
        return str(exc)
    return "Не удалось выполнить запрос к агенту. Проверьте настройки и повторите попытку."


def _latest_map_artifacts(
    messages: list[dict[str, Any]],
) -> tuple[tuple[MapPlace, ...], RouteSummary | None]:
    for msg in reversed(messages):
        if msg["role"] == "assistant":
            return msg.get("places", ()), msg.get("route")
    return (), None


def _handle_prompt(prompt: str, cfg: dict[str, Any]) -> bool:
    try:
        resolved_model: ResolvedModelConfig = resolve_model_config(cfg["byok"])
    except ValueError as exc:
        st.error(_translate_config_error(str(exc)))
        return False

    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        with st.spinner("Ищу места и строю ответ..."):
            try:
                result: WebAgentResult = execute_web_query(
                    prompt,
                    cfg["location"],
                    resolved_model,
                    requested_provider=cfg["requested_provider"],
                    requested_routing_provider=cfg["requested_routing_provider"],
                    confirm_two_gis_calls=cfg["confirm_two_gis_calls"],
                    structured_output=cfg["structured_output"],
                )
            except Exception as exc:
                error_text = _format_error(exc)
                st.error(error_text)
                st.session_state.messages.append(
                    {
                        "role": "assistant",
                        "content": f"Ошибка: {error_text}",
                        "places": (),
                        "route": None,
                    }
                )
            else:
                st.markdown(result.answer_text)
                st.caption(
                    f"Источник данных: `{result.provider}` · Модель: `{resolved_model.model}`"
                )
                _render_result_details(result.places, result.route)
                st.session_state.messages.append(
                    {
                        "role": "assistant",
                        "content": result.answer_text,
                        "provider": result.provider,
                        "model": resolved_model.model,
                        "places": result.places,
                        "route": result.route,
                    }
                )
            finally:
                if cfg["confirm_two_gis_calls"] > 0:
                    st.session_state.reset_confirm_two_gis = True
    return True


def _translate_config_error(message: str) -> str:
    translations = {
        "BYOK model settings are required.": "Укажите настройки модели.",
        "API key is required for BYOK mode.": "Введите ваш API-ключ.",
        "Model name is required for BYOK mode.": "Укажите название модели.",
    }
    return translations.get(message, message)


def main() -> None:
    load_dotenv()
    st.set_page_config(page_title="LatLon Scout", page_icon="🧭", layout="wide")
    _init_session_state()

    st.title("LatLon Scout")
    st.caption(
        "Геопространственный ИИ-агент на данных OpenStreetMap и 2ГИС: "
        "поиск мест, инвентаризация объектов и построение маршрутов."
    )

    current_location = Location(
        latitude=float(st.session_state.lat),
        longitude=float(st.session_state.lon),
    )
    latest_places, latest_route = _latest_map_artifacts(st.session_state.messages)
    picked = render_interactive_map(
        current_location,
        latest_places,
        latest_route,
        key="interactive_map",
    )
    if picked is not None:
        st.session_state.lat = picked.latitude
        st.session_state.lon = picked.longitude
        st.session_state.location_preset = "Свои координаты"
        st.session_state.last_preset = "Свои координаты"
        st.rerun()

    st.caption(
        f"Активные координаты: `{current_location.latitude:.6f}, {current_location.longitude:.6f}` · "
        "Кликните по карте, чтобы выбрать точку. Синяя — вы; красные — найденные места; зелёная — цель маршрута."
    )

    cfg = _render_sidebar()

    cols = st.columns(len(_QUICK_PROMPTS))
    for col, preset in zip(cols, _QUICK_PROMPTS, strict=True):
        with col:
            if st.button(preset, width="stretch"):
                st.session_state.pending_prompt = preset

    for msg in st.session_state.messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])
            if msg["role"] == "assistant" and msg.get("provider"):
                st.caption(
                    f"Источник данных: `{msg['provider']}` · Модель: `{msg.get('model', '—')}`"
                )
                _render_result_details(msg.get("places", ()), msg.get("route"))

    typed_prompt = st.chat_input("Спросите про места или маршрут рядом с точкой...")
    prompt = typed_prompt or st.session_state.pop("pending_prompt", None)
    if prompt and _handle_prompt(prompt, cfg):
        st.rerun()


if __name__ == "__main__":
    main()
