# Соответствие заданию (ASSIGNMENT.md): что реализовано и чем проверяется

Статус: ✅ реализовано и проверено автотестами/прогонами; 🔸 реализовано, подтверждается вашим запуском (команда указана).

## 1. Воспроизводимый запуск
| Требование | Реализация | Проверка |
|---|---|---|
| Приложение, PostgreSQL, векторное хранилище, HTTP-сервис домена, средство трасс | `docker-compose.yml`: app, postgres, qdrant, domain, jaeger (+ tools для оценки) | `make up && make health` ✅ |
| Зафиксированные зависимости и образы; версионируемая конфигурация | `requirements.txt` (==), теги образов, `configs/*.yaml`, `prompts/` | ✅ |
| Команды `up/health/seed/test/eval/load/down/clean` | `Makefile` | RUNBOOK шаги 2–8 |
| `seed` идемпотентен, не уничтожает новые обращения | `domain_service/core.py`, `app/rag/ingest.py` | `make seed` дважды (RUNBOOK шаг 2) ✅ |
| Перезапуск с сохранением диалогов | состояние в Postgres/SQLite-томах | RUNBOOK шаг 9 🔸 |
| `make clean` — последствия в README | README | ✅ |

## 2. RAG
| Фрагменты с document_id, version, chunk_id, scope, связь с текстом | `app/rag/text.py`, таблица `app.chunks` | `tests/unit/test_rag_pure.py` ✅ |
| Идемпотентная индексация; старые версии выходят из поиска | детерминированные id, `compute_active` | `make seed` ×2; `make demo-update` 🔸 |
| Фильтры доступа ДО модели | фильтр в запросе Qdrant + повторная проверка | `make retrieval` (нарушений 0) 🔸 |
| Источники в ответе (document_id, версия) | маркеры `[id@версия]`, проверка по контексту | eval: метрика «поддержка источниками» 🔸 |
| Недостаток оснований; противоречия версий | правило 2 подсказки; obsolete вне поиска | сценарии dev-23, eval-23, custom-15; dev-01 🔸 |
| Трасса: фрагменты, оценки, фильтры, версия индекса, состав контекста | `trace_events` (`retrieval.index_version`, `guard`, `context`) | `tests/integration/test_api.py::test_trace_records_index_version…` ✅ |
| Порядок отбора при переполнении бюджета | `app/agent/context.py` | `tests/unit/test_guard_context.py` ✅ |

## 3. Агент и инструменты
| 5 инструментов, схемы аргументов и результата, валидация до исполнения | `app/tools/schemas.py` (`TOOL_ARGS`, `TOOL_RESULT_SHAPES`), `registry.py` | `tests/unit/test_tools_exec.py` ✅ |
| Контролируемые ошибки; нет SQL/URL/команд от модели | `denied_unknown_tool`, `invalid_args`, `not_found`, `error` | ✅ |
| Контекст пользователя — доверенным кодом; чужой user_id/tenant_id не действует | схемы `extra=forbid`, identity из `/whoami` | ✅ |
| Права: свои обращения, оператор — организации, чужая организация недоступна | домен + `GET /v1/tickets/{id}` | `test_ticket_visibility_follows_role_and_organization` ✅ |
| Предложение + отдельное подтверждение; повторное подтверждение после изменения | `app/api/proposals.py`, `app/policy.py` | `tests/integration/test_api.py` ✅ |
| Лимит шагов/повторов, объяснимое состояние | `app/agent/loop.py` | unit-тесты; `limit_demo` 🔸 |
| Несколько инструментов и отсутствие лишнего | метрики `tools_correct`, `unneeded_tool_calls` | `make eval` 🔸 |

## 4. Память
| Диалоги, сообщения, состояния в PostgreSQL; память с поиском по смыслу | `app/schema.sql`, `app/memory/*` | ✅ |
| Сохранить/получить/изменить/удалить; владелец, id, версия, deleted | `app/api/memory.py` | интеграционный тест ✅ |
| Удалённый/заменённый факт не попадает в контекст при отставании индекса | сверка с Postgres (`reconcile_memory`) | `test_memory_crud_isolation_and_stale_index`, dev-13, custom-08 ✅ |
| Восстановление индекса без воскрешения удалённых | `make reindex-memory` | RUNBOOK шаг 9 🔸 |
| Политика для двух одновременных запросов диалога | 409 `conversation_busy` | `test_second_request_in_same_conversation…` ✅ |
| Незавершённый ответ не становится репликой | `runner.finish` | `tests/unit/test_runner.py` ✅ |

## 5. Поток, сбои, бюджеты
| SSE; служебные события отделены от текста | `app/api/chat.py` (`start/delta/tool/proposal/sources/done`) | ✅ |
| Идентификатор и состояния запроса; нет бесконечного цикла после обрыва | `requests.status`, отмена задачи, дедлайн | `test_runner.py`; RUNBOOK шаг 9 🔸 |
| 429/5xx/таймаут; неверный вызов; недоступны индекс/HTTP-инструмент; потеря ответа; обрыв | цикл агента, реестр, клиент домена | `tests/unit/test_agent_loop.py`, интеграционные тесты ✅ |
| Идемпотентность записи; ключ чата: область, конфликт содержимого; политика частичного ответа | `docs/PLAN.md`, `app/policy.py` | ✅ |
| Бюджеты: до запроса / между шагами / после ответа | `configs/*.yaml → limits`, отчёт | ✅ |

## 6. Трассировка и измерения
| Связанные трассы по общему идентификатору; вызов LLM: модель, версия подсказки, параметры, токены, время, состояние, повтор, стоимость; безопасный снимок контекста | `app/tracing.py`, Jaeger, таблицы `llm_calls/tool_calls/trace_events` | Jaeger UI 🔸; `make traces` |
| Метрики: первый непустой фрагмент, ttft вызова, длительности, доли исходов, токены, стоимость | `make metrics`, `summary.md` | 🔸 (нужен `pricing` в `configs/*.yaml`) |

## 7. Оценка и эксперимент
| baseline/candidate, одно изменение, гипотеза и критерии заранее | `docs/HYPOTHESIS.md`, `configs/candidate.yaml` | тест «одно изменение» ✅ |
| ≥12 собственных сценариев (2+ на доступ/память/повтор/инъекции) | `data/cases_custom.jsonl` (15) | `tests/unit/test_custom_cases.py` ✅ |
| Метрики поиска (k=4, + ошибки актуальности/доступа), ответа, инструментов, памяти, полного сценария, эксплуатации | `eval/*`, `scripts/check_retrieval.py` | 🔸 |
| Судья: модель, подсказка, шкала с разбором; ручная проверка ≥12 | `eval/judge.py`, `docs/JUDGE_SCALE.md`, `judge_review.md` | 🔸 (ручная часть — ваша) |
| ≥2 повтора на сценарий, различия между повторами | `--repeats 2`, «сценарии с разным исходом» | 🔸 |
| Нагрузка 1/4/8 × 30 после прогрева | `make load` | 🔸 |

## 8. Выпуск
| Версионирование кода, конфигурации, подсказок, схем, корпуса, индекса | `manifest.json` каждого прогона + `/health.versions` | 🔸 |
| Автопроверка перед выпуском (контракты на имитаторе + набор на настоящей модели) | `make release-check` | 🔸 |
| Переключение и откат без потери диалогов; версия в каждом запросе | `AGENT_CONFIG=… make up`, `GET /v1/conversations/{s}/messages` | RUNBOOK шаг 11 🔸 |
