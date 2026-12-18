# NimbusDesk support agent (ДЗ 3)

Агент поддержки: RAG, долговременная память, инструменты, потоковый ответ (SSE), трассировка. Условие: `ASSIGNMENT.md`.

**Начните с [docs/RUNBOOK.md](docs/RUNBOOK.md)** — пошаговая инструкция запуска и проверки с нуля. Соответствие заданию: [docs/COMPLIANCE.md](docs/COMPLIANCE.md).
Гипотеза и критерии эксперимента: [docs/HYPOTHESIS.md](docs/HYPOTHESIS.md). Шкала судьи: [docs/JUDGE_SCALE.md](docs/JUDGE_SCALE.md).
Сценарий демонстрации: [docs/DEMO.md](docs/DEMO.md). Принятые решения: [docs/PLAN.md](docs/PLAN.md). Черновик отчёта: [reports/REPORT.md](reports/REPORT.md).

## Команды

| Команда | Что делает |
|---|---|
| `make env` | создаёт `.env` (токены для всех пользователей из `data/service_state.json`); затем впишите `LLM_*` |
| `make up` / `make down` | запуск (сборка) / остановка, данные сохраняются |
| `make health` | приложение и зависимости; LLM — отдельной строкой; режим (обычный/лабораторный) |
| `make seed` | идемпотентная загрузка данных (повтор не создаёт дублей и не удаляет новые обращения) |
| `make test` | автотесты без ключей (имитатор LLM со сбоями) |
| `make eval CONFIG=baseline ARGS="--splits dev --repeats 2"` | оценка с настоящей моделью |
| `make load CONFIG=baseline CONCURRENCY=4` | нагрузка: 30 запросов после прогрева |
| `make release-check CONFIG=candidate` | допуск к выпуску |
| `make chat U=alice Q="вопрос"` / `make cli ARGS="..."` | клиент (CLI) |
| `make explain / rejudge / traces / metrics / retrieval / llm-smoke / demo-update / reindex-memory` | разбор результатов и проверки (см. RUNBOOK) |
| `make clean` | **удаляет тома Postgres, Qdrant и домена этого проекта**: диалоги, память, обращения, индекс. Образы и файлы репозитория не затрагиваются; после `make clean` нужны `make up` и `make seed` |

На хосте нужны только docker (compose v2), make и python3. Инструменты оценки работают в контейнере `tools`. Команды `eval/load/test/release-check` сами включают
лабораторный режим (`TEST_MODE=1`: маршруты `/_test/*` и изолированные пространства); `make up` возвращает обычный режим.

## Архитектура
`app` (FastAPI, агент) · `domain` (учебный HTTP-сервис состояния NimbusDesk, SQLite) · `postgres` (диалоги, запросы, память, предложения, трассы) ·
`qdrant` (индексы документов и памяти) · `jaeger` (трассы OpenTelemetry) · `tools` (оценка и нагрузка). Конфигурации агента: `configs/*.yaml`, подсказки: `prompts/`.

## API (аутентификация: `Authorization: Bearer <токен>`)
| Метод | Путь | Назначение |
|---|---|---|
| POST | `/v1/chat` | SSE-ответ (`start`, `delta`, `tool`, `proposal`, `sources`, `done`); `{"message", "session"}`, заголовок `Idempotency-Key` необязателен |
| GET | `/v1/conversations/{session}/messages` | история своего диалога |
| POST / GET | `/v1/requests/{id}/cancel`, `/v1/requests/{id}` | отмена и состояние запроса |
| POST/PUT/DELETE/GET | `/v1/memory[/{key}]` | память пользователя |
| GET | `/v1/proposals/latest?session=` · POST `/v1/proposals/{id}/confirm` | предложение обращения и его подтверждение (`Idempotency-Key` обязателен) |
| GET | `/v1/tickets/{id}` | обращение (права проверяет доменный сервис) |
