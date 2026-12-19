# LatLon Scout

ИИ-агент ищет места поблизости по названию, категории или теме, монитори общественный транспорт и строит маршруты. Основным источником данных является [OpenStreetMap](https://www.openstreetmap.org/copyright).

## Локальный запуск в Docker Compose

1. Создайте `.env` из примера и заполните ключи:

```bash
cp .env.example .env
chmod 600 .env
```

Задайте в `.env` `LLM_API_KEY`, `MODEL`, `LLM_BASE_URL` (и при необходимости `2GIS_API_KEY`). Эти значения автоматически подставляются в поля веб-интерфейса при открытии страницы (удобно для локального запуска; не используйте `.env` с личными ключами на публичном многопользовательском сервере).

2. Соберите и запустите контейнер:

```bash
docker compose up --build -d
```

Веб-интерфейс будет доступен только локально по адресу `http://127.0.0.1:8501`.

Полезные команды:

```bash
# Скачать и собрать локальный каталог OSM в ./data
docker compose exec latlon-scout python -m app.osm_import --download

# Запустить разовый CLI-запрос внутри контейнера
docker compose exec latlon-scout python -m app ask \
  --lat 56.838011 --lon 60.597474 'Найди три ближайшие аптеки в радиусе 300 м.'

# Логи и остановка
docker compose logs -f
docker compose down
```

Если Langfuse запущен на хосте (`127.0.0.1:3000`), для доступа из контейнера укажите в `.env` `LANGFUSE_BASE_URL=http://host.docker.internal:3000`.

## Локальная установка (без Docker)

```bash
uv venv --python 3.12
uv pip install -r requirements.txt
```

Для `ask` задайте `MODEL` и `LLM_API_KEY` в `.env` или окружении. Для OpenAI-совместимого сервиса укажите `LLM_BASE_URL`. Пример настроек есть в [.env.example](.env.example).

## Подготовка и обновление данных OSM

Для локального каталога установите `osmium-tool`.

Автоматически скачать актуальный дамп Уральского федерального округа с Geofabrik и собрать все нужные данные (вырезку города, объекты, R-tree индекс и маршруты транспорта):

```bash
.venv/bin/python -m app.osm_import --download
```

Если нужно сохранить исходный PBF округа на диске, добавьте `--keep-source`:

```bash
.venv/bin/python -m app.osm_import --download \
  --keep-source data/ural-fed-district/ural-fed-district-latest.osm.pbf
```

Импорт из уже скачанного локального PBF-файла:

```bash
.venv/bin/python -m app.osm_import data/ural-fed-district/ural-fed-district-261127.osm.pbf
```

По умолчанию создаются `data/ekb/ekb-objects.sqlite3` и `data/ekb/ekb.osm.pbf`. Пути можно переопределить через флаги `--database` и `--city-pbf`, а путь к рабочей базе — через `OSM_SQLITE_PATH` (бэкенд OSM выбирается через `OSM_DATA_PROVIDER`: `auto`, `osm_sqlite`, `osm_geojson` или `overpass`). SQLite и PBF исключены из Git через `.gitignore`. [Актуальный PBF УрФО.](https://download.geofabrik.de/russia/ural-fed-district/index.html)

## Основные команды

```bash
# Запрос к агенту
.venv/bin/python -m app ask --lat 56.831126 --lon 60.544944 \
  'Найди три ближайшие аптеки в радиусе 200 м.'

# Поиск трамвайных платформ напрямую в SQLite
.venv/bin/python -m app search --provider osm_sqlite \
  --lat 56.839 --lon 60.56 --kind stop --transport-mode tram --radius-m 400 --limit 2

# Выгрузка всех объектов в радиусе в JSON
.venv/bin/python -m app collect --lat 56.830612 --lon 60.553470 \
  --radius-m 280 > /tmp/objects.json

# Построение маршрута (OSRM / Valhalla / локальный транспорт OSM / 2ГИС)
.venv/bin/python -m app route --provider osm --mode walking \
  --lat 56.831126 --lon 60.544944 --to-lat 56.830612 --to-lon 60.553470

# Запрос маршрута через агента
.venv/bin/python -m app ask --lat 56.831126 --lon 60.544944 \
  'Построй пеший маршрут до ближайшей аптеки.'
```

Чтобы получить ответ агента с ID объектов, добавьте `--json` к `ask`.

По умолчанию `ask` и `search` используют OpenStreetMap. Приложение
выбирает настроенный SQLite или GeoJSON, затем стандартный каталог SQLite,
а при его отсутствии — Overpass, где доступны только организации.

Чтобы указать источник, добавьте `--provider osm_sqlite` или назовите его в
вопросе, например «Найди три ближайшие аптеки по данным 2ГИС». Если источники
в CLI и в вопросе расходятся, агент сообщает о конфликте.

`collect` по умолчанию читает SQLite. Для сборки списка организаций через
Overpass укажите `--provider overpass --kind organization`. Для поиска через
2ГИС укажите `--provider 2gis`. Каждый запрос к 2ГИС требует подтверждения
в терминале.
В Langfuse выбранный провайдер записывается в поле `provider` метаданных
трейса `ask`.

## Веб-прототип (Streamlit)

```bash
.venv/bin/python -m app.web
# или напрямую через Streamlit:
.venv/bin/streamlit run app/web/streamlit_app.py
```

Веб-интерфейс ([app/web/streamlit_app.py](app/web/streamlit_app.py)) позволяет выбрать точку кликом по интерактивной карте (локально встроенный Leaflet + тайлы OpenStreetMap) или ввести координаты вручную, выбрать провайдера LLM из разрешённого списка и ввести модель и API-ключ (BYOK). Если `LLM_API_KEY`, `MODEL`, `LLM_BASE_URL` и `2GIS_API_KEY` заданы в `.env`, они подставляются автоматически (предназначено для локального использования). Ключи не сохраняются в cookies и живут только в памяти текущей сессии.

Для построения маршрутов (`route` и инструмент агента `build_route`)
поддерживаются режимы `walking`, `driving`, `cycling` и `public_transit`.
В семействе OSM маршрутизация опирается на Valhalla / OSRM (`--routing-provider valhalla`
или `osrm`) и локальную сеть маршрутов общественного транспорта из SQLite
(`osm_transit`); при выборе `2gis` используются API маршрутизации 2ГИС (с
подтверждением каждого запроса).
