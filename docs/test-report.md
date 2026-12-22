# Отчёт о тестировании LatLon Scout

- **Хеш коммита:** `635c13a` (`main`)
- **Модель агента:** `deepseek/deepseek-v4.1-flash@reasoning_effort=none`
- **Инструменты:** `pytest`, `pytest-cov`, `Langfuse 5.2.0`

## Модульные тесты (`pytest`)

- **Результат:** `166 passed, 0 failed` (`3.24 с`).
- **Покрытие:** `54%`.
- Сеть, ключи и 2GIS API замоканы (`tests/conftest.py`).

## Оценка агента в Langfuse

Тест-кейсы (10 сценариев на локальном каталоге OSM SQLite: поиск по категории, названию и теме, пустая выдача, неподдерживаемый запрос о загруженности парковок) лежат в [data/agent_eval_cases.json](../data/agent_eval_cases.json). Перед прогоном они загружаются в датасет Langfuse `latlon-scout-eval` командой `sync`.

Подробные результаты сохранены в `docs/langfuse_test_results/`:
- [eval-no-judge.json](langfuse_test_results/eval-no-judge.json) — прогон `simple-run` (без LLM-судьи, ID `5dc24b55c55580fd`)
- [eval-judge.json](langfuse_test_results/eval-judge.json) — прогон `judge-run` (с `--judge`, ID `f657d6f07e34de45`)

| Метрика | `simple-run` (без судьи) | `judge-run` (с судьёй) | Цель |
| --- | --- | --- | --- |
| `task_success_rate` | `0.9` (9/10) | `0.9` (9/10) | > 0.85 |
| `tool_match_rate` | `0.7` (7/10) | `0.8` (8/10) | > 0.85 |
| `critical_error_count` | `0` | `0` | 0 |
| `error_count` | `0` | `0` | 0 |
| `latency_p90_s` | `4.53 с` | `8.42 с` | < 25 с |
| `rubric_score_avg` | — | `0.99` | — |

## Команды запуска

```bash
# Юнит-тесты с покрытием
.venv/bin/pytest --cov=app --cov=scripts --cov-report=term-missing

# Langfuse
.venv/bin/python -m scripts.evaluate_langfuse sync
.venv/bin/python -m scripts.evaluate_langfuse run --run-name simple-run --out docs/langfuse_test_results/eval-no-judge.json
.venv/bin/python -m scripts.evaluate_langfuse run --run-name judge-run --judge --out docs/langfuse_test_results/eval-judge.json
```