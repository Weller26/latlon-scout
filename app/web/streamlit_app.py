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
from langgraph.checkpoint.memory import InMemorySaver

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.geodata import GeodataProviderError, Location  # noqa: E402
from app.providers import DATA_SOURCE_LABELS, format_provider_label  # noqa: E402
from app.web.access import (  # noqa: E402
    DEFAULT_BYOK_BASE_URL,
    ByokCredentials,
    ResolvedModelConfig,
    resolve_model_config,
)
from app.web.cookies import (  # noqa: E402
    read_saved_credentials,
    read_saved_two_gis_key,
    sync_credentials_cookies,
    sync_two_gis_cookie,
)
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


def _apply_location_preset() -> None:
    preset_loc = st.session_state.location_preset
    if preset_loc != "Свои координаты":
        preset_lat, preset_lon = _LOCATION_PRESETS[preset_loc]
        st.session_state.lat = preset_lat
        st.session_state.lon = preset_lon


def _sync_preset_with_coords() -> None:
    preset_loc = st.session_state.get("location_preset", "Свои координаты")
    if preset_loc == "Свои координаты":
        return
    preset_lat, preset_lon = _LOCATION_PRESETS[preset_loc]
    if (
        abs(float(st.session_state.lat) - preset_lat) > 1e-6
        or abs(float(st.session_state.lon) - preset_lon) > 1e-6
    ):
        st.session_state.location_preset = "Свои координаты"


def _init_session_state() -> None:
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "agent_memory" not in st.session_state:
        st.session_state.agent_memory = InMemorySaver()
    if "thread_id" not in st.session_state:
        st.session_state.thread_id = uuid.uuid4().hex
    if "lat" not in st.session_state:
        st.session_state.lat = 56.838011
    if "lon" not in st.session_state:
        st.session_state.lon = 60.597474
    if "location_preset" not in st.session_state:
        st.session_state.location_preset = "Екатеринбург — Площадь 1905 года"
    if "pending_prompt" not in st.session_state:
        st.session_state.pending_prompt = None
    if "cookie_action" not in st.session_state:
        st.session_state.cookie_action = None
    if "cookie_feedback" not in st.session_state:
        st.session_state.cookie_feedback = None
    if "two_gis_cookie_action" not in st.session_state:
        st.session_state.two_gis_cookie_action = None
    if "two_gis_cookie_feedback" not in st.session_state:
        st.session_state.two_gis_cookie_feedback = None

    if st.session_state.pop("clear_byok_key", False):
        st.session_state.byok_api_key = ""
    if st.session_state.pop("clear_two_gis_key", False):
        st.session_state.byok_two_gis_api_key = ""

    if not st.session_state.get("cookies_loaded", False):
        cookies = _request_cookies()
        saved = read_saved_credentials(cookies)
        default_base_url = saved.base_url or DEFAULT_BYOK_BASE_URL
        default_model = saved.model or os.getenv("MODEL", "") or "gpt-4o-mini"
        st.session_state.byok_api_key = saved.api_key
        st.session_state.byok_base_url = default_base_url
        st.session_state.byok_model = default_model
        st.session_state.last_byok_preset = _preset_for_base_url(default_base_url)
        st.session_state.byok_loaded_from_cookie = bool(saved.api_key)
        saved_two_gis = read_saved_two_gis_key(cookies)
        st.session_state.byok_two_gis_api_key = saved_two_gis
        st.session_state.two_gis_loaded_from_cookie = bool(saved_two_gis)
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
        st.selectbox(
            "Быстрая точка",
            options=tuple(_LOCATION_PRESETS.keys()),
            key="location_preset",
            on_change=_apply_location_preset,
        )

        col_lat, col_lon = st.columns(2)
        with col_lat:
            lat = st.number_input(
                "Широта",
                min_value=-90.0,
                max_value=90.0,
                format="%.6f",
                key="lat",
                on_change=_sync_preset_with_coords,
            )
        with col_lon:
            lon = st.number_input(
                "Долгота",
                min_value=-180.0,
                max_value=180.0,
                format="%.6f",
                key="lon",
                on_change=_sync_preset_with_coords,
            )

        st.divider()
        st.subheader("Источники геоданных")
        source_options = tuple(DATA_SOURCE_LABELS.keys())
        requested_provider = st.selectbox(
            "Поиск мест",
            options=source_options,
            format_func=lambda key: DATA_SOURCE_LABELS[key],
        )

        routing_options = ("auto", *source_options)
        selected_routing = st.selectbox(
            "Маршруты",
            options=routing_options,
            format_func=lambda key: (
                "Авто" if key == "auto" else DATA_SOURCE_LABELS[key]
            ),
        )

        uses_two_gis = requested_provider == "2gis" or selected_routing == "2gis"
        two_gis_api_key = ""
        if uses_two_gis:
            two_gis_api_key = st.text_input(
                "API-ключ 2GIS",
                type="password",
                key="byok_two_gis_api_key",
                placeholder="Введите ключ 2GIS API...",
            )
            col_tg_save, col_tg_clear = st.columns(2)
            with col_tg_save:
                if st.button(
                    "Сохранить в cookies",
                    key="save_two_gis_cookie",
                    width="stretch",
                ):
                    if not two_gis_api_key.strip():
                        st.session_state.two_gis_cookie_feedback = (
                            "warning",
                            "Сначала введите API-ключ 2GIS.",
                        )
                    else:
                        st.session_state.two_gis_cookie_action = {
                            "id": uuid.uuid4().hex,
                            "action": "set",
                            "values": {"two_gis_api_key": two_gis_api_key.strip()},
                        }
                        st.session_state.two_gis_loaded_from_cookie = True
                        st.session_state.two_gis_cookie_feedback = (
                            "success",
                            "Ключ 2GIS сохранён в cookies (на 30 дней).",
                        )
            with col_tg_clear:
                if st.button(
                    "Удалить cookies",
                    key="clear_two_gis_cookie",
                    width="stretch",
                ):
                    st.session_state.two_gis_cookie_action = {
                        "id": uuid.uuid4().hex,
                        "action": "clear",
                    }
                    st.session_state.clear_two_gis_key = True
                    st.session_state.two_gis_loaded_from_cookie = False
                    st.session_state.two_gis_cookie_feedback = (
                        "info",
                        "Сохранённый ключ 2GIS удалён из cookies.",
                    )
                    st.rerun()

            pending_tg_action = st.session_state.get("two_gis_cookie_action")
            tg_done = sync_two_gis_cookie(pending_tg_action)
            if (
                tg_done
                and pending_tg_action
                and tg_done.get("id") == pending_tg_action.get("id")
            ):
                st.session_state.two_gis_cookie_action = None

            tg_feedback = st.session_state.get("two_gis_cookie_feedback")
            if tg_feedback:
                level, text = tg_feedback
                if level == "success":
                    st.success(text)
                elif level == "info":
                    st.info(text)
                else:
                    st.warning(text)
            elif st.session_state.get("two_gis_loaded_from_cookie"):
                st.caption("Ключ 2GIS подставлен из cookies браузера.")

            st.caption(
                "Ключ 2GIS не сохраняется на сервере. При сохранении в cookies "
                "он хранится только в вашем браузере."
            )

        if st.button("Очистить чат", width="stretch"):
            st.session_state.messages = []
            st.session_state.agent_memory.delete_thread(st.session_state.thread_id)
            st.session_state.thread_id = uuid.uuid4().hex
            st.rerun()

    return {
        "byok": byok_creds,
        "location": Location(latitude=float(lat), longitude=float(lon)),
        "requested_provider": requested_provider,
        "requested_routing_provider": selected_routing,
        "two_gis_api_key": two_gis_api_key,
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
                f"**Маршрут{dest_label}** ({route.mode}, источник: `{format_provider_label(route.provider)}`): "
                f"{route.total_distance_text}, ~{route.total_duration_text} — {route.summary}"
            )
        if places:
            rows = [
                {
                    "Название": p.name,
                    "Тип": p.kind or "—",
                    "Адрес": p.address or "—",
                    "Расстояние (м)": p.distance_m if p.distance_m is not None else "—",
                    "Источник": format_provider_label(p.source),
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

    uses_two_gis = (
        cfg["requested_provider"] == "2gis"
        or cfg["requested_routing_provider"] == "2gis"
    )
    two_gis_key = cfg["two_gis_api_key"].strip() or None
    if uses_two_gis and two_gis_key is None:
        st.error("Введите API-ключ 2GIS в настройках.")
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
                    two_gis_api_key=two_gis_key,
                    checkpointer=st.session_state.agent_memory,
                    thread_id=st.session_state.thread_id,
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
                    f"Источник данных: `{format_provider_label(result.provider)}` · Модель: `{resolved_model.model}`"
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
        "Геопространственный ИИ-агент: "
        "поиск мест, отслеживание трнанспорта и построение маршрутов."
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
                    f"Источник данных: `{format_provider_label(msg['provider'])}` · Модель: `{msg.get('model', '—')}`"
                )
                _render_result_details(msg.get("places", ()), msg.get("route"))

    typed_prompt = st.chat_input("Спросите про места или маршрут рядом с точкой...")
    prompt = typed_prompt or st.session_state.pop("pending_prompt", None)
    if prompt and _handle_prompt(prompt, cfg):
        st.rerun()


if __name__ == "__main__":
    main()
