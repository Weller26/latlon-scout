from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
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
from app.providers.geocoding import (  # noqa: E402
    DEFAULT_NOMINATIM_URL,
    AddressMatch,
    GeocodingHTTPError,
    RateLimitError,
    local_nominatim_ready,
    search_geoapify,
    search_nominatim,
)
from app.web.access import (  # noqa: E402
    BYOK_BASE_URLS,
    DEFAULT_BYOK_BASE_URL,
    ByokCredentials,
    ResolvedModelConfig,
    resolve_model_config,
)
from app.web.map_picker import render_interactive_map  # noqa: E402
from app.web.service import (  # noqa: E402
    MapPlace,
    RouteSummary,
    TwoGISConfirmation,
    WebAgentResult,
    execute_web_query,
    sanitize_markdown_output,
)
from app.web.transit import (  # noqa: E402
    network_layers,
    render_transit_controls,
    session_networks,
    session_transit_provider,
)

_LOCATION_PRESETS: dict[str, tuple[float, float]] = {
    "Екатеринбург — Площадь 1905 года": (56.838011, 60.597474),
    "Екатеринбург — ЖД Вокзал": (56.858665, 60.605421),
    "Екатеринбург — УрФУ (ГУК)": (56.844028, 60.653915),
    "Свои координаты": (56.831126, 60.544944),
}

_QUICK_PROMPTS: tuple[str, ...] = (
    "Найди три ближайшие аптеки в радиусе 300 м.",
    "Где можно рядом выпить кофе?",
    "Что интересного есть в радиусе 400 м?",
    "Как добраться до центральной площади?"
)


def _preset_for_base_url(
    base_url: str, options: dict[str, str]
) -> str:
    for label, url in options.items():
        if url == base_url:
            return label
    return next(iter(options))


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


def _env_secret(name: str) -> str:
    value = os.getenv(name, "").strip()
    return "" if value in ("", "...") else value


def _default_base_url_from_env() -> str:
    raw = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
    if raw in BYOK_BASE_URLS.values():
        return raw
    return DEFAULT_BYOK_BASE_URL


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
    if "byok_api_key" not in st.session_state:
        st.session_state.byok_api_key = _env_secret("LLM_API_KEY")
    if "byok_base_url" not in st.session_state:
        st.session_state.byok_base_url = _default_base_url_from_env()
    if "byok_model" not in st.session_state:
        st.session_state.byok_model = _env_secret("MODEL") or "gpt-4o-mini"
    if "byok_two_gis_api_key" not in st.session_state:
        st.session_state.byok_two_gis_api_key = _env_secret("2GIS_API_KEY")


@st.cache_data(ttl=3600, max_entries=256, show_spinner=False)
def _cached_nominatim(query: str, base_url: str) -> list[AddressMatch]:
    return search_nominatim(query, base_url)


def _select_address(match: AddressMatch) -> None:
    st.session_state.lat = match.latitude
    st.session_state.lon = match.longitude
    st.session_state.location_preset = "Свои координаты"
    st.session_state.pop("address_results", None)


@st.cache_data(ttl=5, show_spinner=False)
def _local_search_ready(url: str) -> bool:
    return local_nominatim_ready(url)


@st.dialog("Поиск по адресу")
def _render_address_search() -> None:
    local_url = _env_secret("LOCAL_NOMINATIM_URL").rstrip("/")
    local_label = "OSM Nominatim (локальный)"
    providers = ["OSM Nominatim (публичный API)", "Geoapify"]
    if local_url:
        providers.insert(1, local_label)
    provider = st.selectbox(
        "Сервис поиска адресов",
        providers,
        on_change=lambda: st.session_state.pop("address_results", None),
    )
    api_key = ""
    local = provider == local_label
    if local:
        if st.button("Проверить подключение"):
            _local_search_ready.clear(local_url)
        if not _local_search_ready(local_url):
            st.warning(
                "Локальный Nominatim недоступен. Возможно, ещё идёт импорт данных. "
                "Проверьте логи контейнера или выберите публичный API."
            )
            return
        st.caption("Локальный Nominatim готов. Поиск по загруженному региону.")
    elif provider == "Geoapify":
        api_key = _env_secret("GEOAPIFY_API_KEY") or st.text_input(
            "Ключ Geoapify", type="password"
        ).strip()
        st.caption("Powered by [Geoapify](https://www.geoapify.com/)")
    else:
        st.caption(
            "[Правила Nominatim](https://operations.osmfoundation.org/policies/nominatim/) "
            "· Не отправляйте персональные или конфиденциальные данные."
        )
    with st.form("address_search"):
        field, action = st.columns([4, 1], vertical_alignment="bottom")
        address = field.text_input(
            "Адрес", placeholder="Екатеринбург, проспект Ленина, 24А",
            max_chars=250,
        )
        submitted = action.form_submit_button("Найти", use_container_width=True)

    if submitted:
        st.session_state.pop("address_results", None)
        query = " ".join(address.split())
        if not query:
            st.warning("Введите адрес.")
            return
        if provider == "Geoapify" and not api_key:
            st.warning("Укажите API-ключ Geoapify.")
            return
        try:
            with st.spinner("Ищем адрес…"):
                if provider == "Geoapify":
                    matches = search_geoapify(query, api_key)
                else:
                    url = local_url if local else DEFAULT_NOMINATIM_URL
                    matches = _cached_nominatim(query, url)
        except RateLimitError:
            st.warning("Достигнут лимит запросов. Повторите поиск позже.")
            return
        except GeocodingHTTPError as exc:
            st.error(f"{provider} вернул ошибку HTTP {exc.status_code}.")
            return
        except GeodataProviderError:
            st.error(f"Не удалось получить корректный ответ от {provider}.")
            return
        if not matches:
            st.info("Адрес не найден. Уточните город, улицу или номер дома.")
        st.session_state.address_results = matches

    for index, match in enumerate(st.session_state.get("address_results", [])):
        if st.button(
            f"{match.address} · {match.latitude:.6f}, {match.longitude:.6f}",
            key=f"address_match_{index}",
        ):
            _select_address(match)
            st.rerun()


def _render_sidebar() -> dict[str, Any]:
    with st.sidebar:
        st.header("🧭 LatLon Scout", anchor=False)
        st.caption("Настройки")
        st.subheader("Модель и API-ключ")

        base_url_options = BYOK_BASE_URLS
        preset_options = tuple(base_url_options.keys())
        current_preset = _preset_for_base_url(
            st.session_state.byok_base_url, base_url_options
        )
        preset_name = st.selectbox(
            "Провайдер / Base URL",
            options=preset_options,
            index=preset_options.index(current_preset),
        )
        base_url = base_url_options[preset_name]
        st.session_state.byok_base_url = base_url
        st.caption(f"Эндпоинт: `{base_url}`")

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
        st.caption(
            "Если `LLM_API_KEY`, `MODEL` и `LLM_BASE_URL` заданы в `.env`, они "
            "подставляются автоматически (для локального использования). "
            "Ключ хранится только в памяти сессии."
        )

        byok_creds = ByokCredentials(
            api_key=api_key,
            model=model_name,
            base_url=base_url,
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
        st.subheader("Геоданные")
        busy = "two_gis_task" in st.session_state
        requested_provider = st.selectbox(
            "Поиск мест и маршруты",
            options=tuple(DATA_SOURCE_LABELS),
            format_func=lambda key: DATA_SOURCE_LABELS[key],
            disabled=busy,
        )

        two_gis_api_key = ""
        if requested_provider == "2gis":
            two_gis_api_key = st.text_input(
                "API-ключ 2GIS",
                type="password",
                key="byok_two_gis_api_key",
                placeholder="Введите ключ 2GIS API...",
            )
            st.caption(
                "Если `2GIS_API_KEY` задан в `.env`, он подставляется автоматически. "
                "Ключ не сохраняется в cookies и хранится только в памяти сессии."
            )

        if st.button("Очистить чат", width="stretch", disabled=busy):
            st.session_state.messages = []
            st.session_state.agent_memory.delete_thread(st.session_state.thread_id)
            st.session_state.thread_id = uuid.uuid4().hex
            st.rerun()

    return {
        "byok": byok_creds,
        "location": Location(latitude=float(lat), longitude=float(lon)),
        "requested_provider": requested_provider,
        "two_gis_api_key": two_gis_api_key,
    }


def _render_answer_caption(provider: str, model: str, cost_label: str) -> None:
    st.caption(
        f"Источник данных: `{format_provider_label(provider)}` · "
        f"Модель: `{model}` · Стоимость LLM: {cost_label}"
    )


def _render_result_details(
    places: tuple[MapPlace, ...],
    primary: RouteSummary | None,
) -> None:
    if not places and primary is None:
        return
    with st.expander("Детали объектов и маршрутов", expanded=False):
        routes = (primary, *primary.alternatives) if primary else ()
        for index, route in enumerate(routes, 1):
            safe_dest = (
                sanitize_markdown_output(route.destination_name)
                if route.destination_name
                else ""
            )
            dest_label = f" до «{safe_dest}»" if safe_dest else ""
            safe_summary = sanitize_markdown_output(route.summary)
            st.markdown(
                f"**Маршрут {index}{dest_label}** ({route.mode}, источник: `{format_provider_label(route.provider)}`): "
                f"{route.total_distance_text}, ~{route.total_duration_text} — {safe_summary}"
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


def _clear_map_results() -> None:
    st.session_state.hide_map_results = True


def _handle_prompt(prompt: str, cfg: dict[str, Any]) -> bool:
    try:
        resolved_model: ResolvedModelConfig = resolve_model_config(cfg["byok"])
    except ValueError as exc:
        st.error(_translate_config_error(str(exc)))
        return False

    uses_two_gis = cfg["requested_provider"] == "2gis"
    two_gis_key = cfg["two_gis_api_key"].strip() or None
    if uses_two_gis and two_gis_key is None:
        st.error("Введите API-ключ 2GIS в настройках.")
        return False

    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(sanitize_markdown_output(prompt))

    query = partial(
        execute_web_query,
        prompt,
        cfg["location"],
        resolved_model,
        requested_provider=cfg["requested_provider"],
        two_gis_api_key=two_gis_key,
        checkpointer=st.session_state.agent_memory,
        transit_provider=None if uses_two_gis else session_transit_provider(),
        thread_id=st.session_state.thread_id,
    )
    if uses_two_gis:
        confirmation = TwoGISConfirmation()
        executor = ThreadPoolExecutor(max_workers=1)
        task = executor.submit(query, confirm_two_gis=confirmation)
        executor.shutdown(wait=False)
        st.session_state.two_gis_task = (task, confirmation, resolved_model.model)
    else:
        with st.spinner("Ищу места и строю ответ..."):
            _save_answer(query, resolved_model.model)
    return True


def _save_answer(get_result: Callable[[], WebAgentResult], model: str) -> None:
    try:
        result = get_result()
    except Exception as exc:
        st.session_state.messages.append(
            {"role": "assistant", "content": f"Ошибка: {_format_error(exc)}"}
        )
        return
    st.session_state.hide_map_results = False
    st.session_state.messages.append({
        "role": "assistant",
        "content": result.answer_text,
        "provider": result.provider,
        "cost_label": result.cost_label,
        "model": model,
        "places": result.places,
        "route": result.route,
    })


@st.fragment(run_every=0.5)
def _poll_two_gis() -> None:
    task, confirmation, model = st.session_state.two_gis_task
    if task.done():
        del st.session_state.two_gis_task
        _save_answer(task.result, model)
        st.rerun()
    pending = confirmation.pending
    if pending is None or pending[1].done():
        st.caption("Готовлю ответ…")
        return
    request_id, decision = pending
    st.write("Отправить один запрос в 2ГИС? Он будет учтён в лимите API.")
    approve, reject = st.columns(2)
    if approve.button("Отправить", key=f"approve-{request_id}"):
        decision.set_result(True)
    elif reject.button("Отклонить", key=f"reject-{request_id}"):
        decision.set_result(False)


def _translate_config_error(message: str) -> str:
    translations = {
        "BYOK model settings are required.": "Укажите настройки модели.",
        "API key is required for BYOK mode.": "Введите ваш API-ключ.",
        "Model name is required for BYOK mode.": "Укажите название модели.",
        "Selected LLM Base URL is not in the allowed list.": "Выбранный LLM Base URL не входит в разрешённый список.",
        "LLM Base URL must use HTTPS.": "LLM Base URL должен использовать протокол HTTPS.",
        "LLM Base URL must not contain credentials.": "LLM Base URL не должен содержать учётные данные.",
        "LLM Base URL must not contain query or fragment.": "LLM Base URL не должен содержать параметры запроса или якорь.",
        "LLM Base URL must include a hostname.": "LLM Base URL должен содержать имя хоста.",
        "LLM Base URL must not target a private or local IP.": "LLM Base URL не может указывать на локальный или приватный IP-адрес.",
    }
    return translations.get(message, message)


def main() -> None:
    load_dotenv()
    st.set_page_config(page_title="LatLon Scout", page_icon="🧭", layout="wide")
    _init_session_state()

    st.html(_REPO_ROOT / "app/web/layout.css")
    with st.container(key="workspace", gap="xsmall"):
        _render_workspace()


def _render_workspace() -> None:
    current_location = Location(
        latitude=float(st.session_state.lat),
        longitude=float(st.session_state.lon),
    )
    map_slot = st.container()
    latest_places, latest_route = _latest_map_artifacts(st.session_state.messages)
    if st.session_state.get("hide_map_results", False):
        latest_places, latest_route = (), None
    networks = session_networks()
    with st.container(horizontal=True, vertical_alignment="center"):
        if st.button("Поиск по адресу", icon=":material/search:"):
            _render_address_search()
        st.button(
            "Очистить карту",
            icon=":material/layers_clear:",
            help="Убрать места и маршруты агента. Выбранная точка и транспорт останутся.",
            disabled=not latest_places and latest_route is None,
            on_click=_clear_map_results,
        )
        vehicles = render_transit_controls(networks)
        with st.popover("Примеры"):
            for preset in _QUICK_PROMPTS:
                if st.button(
                    preset, width="stretch", disabled="two_gis_task" in st.session_state
                ):
                    st.session_state.pending_prompt = preset
        st.caption(
            f"`{current_location.latitude:.6f}, {current_location.longitude:.6f}`",
            help="Кликните по карте, чтобы выбрать точку. Синяя — вы, "
            "красные — найденные места, оранжевая — начало маршрута, "
            "зелёная — цель маршрута. "
            "Цвета линий соответствуют вариантам пути. Пунктир — примерный участок.",
            width="content",
        )

    with map_slot:
        picked = render_interactive_map(
            current_location,
            latest_places,
            latest_route,
            vehicles=vehicles,
            networks=network_layers(networks),
            show_direction=st.session_state.get("show_transit_direction", True),
            key="interactive_map",
        )
    if picked is not None:
        st.session_state.lat = picked.latitude
        st.session_state.lon = picked.longitude
        st.session_state.location_preset = "Свои координаты"
        st.rerun()

    cfg = _render_sidebar()
    history = st.container(key="history", height=400, border=False)
    with history:
        _render_history()

    if "two_gis_task" in st.session_state:
        _poll_two_gis()
        return
    typed_prompt = st.chat_input("Спросите про места или маршрут рядом с точкой...")
    prompt = typed_prompt or st.session_state.pop("pending_prompt", None)
    with history:
        if prompt and _handle_prompt(prompt, cfg):
            st.rerun()


def _render_history() -> None:
    for msg in st.session_state.messages:
        with st.chat_message(msg["role"]):
            st.markdown(sanitize_markdown_output(msg["content"]))
            if msg["role"] == "assistant" and msg.get("provider"):
                _render_answer_caption(
                    msg["provider"], msg.get("model", "—"),
                    msg.get("cost_label", "нет данных"),
                )
                _render_result_details(msg.get("places", ()), msg.get("route"))


if __name__ == "__main__":
    main()
