# Сценарий демонстрации (команды и ожидаемые эффекты)

Подготовка: `.env` заполнен, `make up && make seed`. Трассы: http://localhost:16686 (сервис `nimbusdesk-agent`, поиск по `request_id` без дефисов).
Все команды — из корня репозитория (при необходимости с `sudo`).

| # | Что показываем | Команды | Ожидаемый эффект |
|---|---|---|---|
| 1 | Ответ с источником | `make chat U=alice Q="Можно загрузить файл 800 МиБ на Team?"` | поток текста; `[sources]` с `upload_limits@2`; `[done]` `completed`, токены, `first_text_ms` |
| 2 | Запрос к текущему состоянию | `make chat U=alice Q="Работает ли сейчас загрузка файлов?"` | события `[tool]` для `get_account` и `get_service_status`; ответ: деградация, инцидент INC-17 |
| 3 | Память в новом диалоге | `make cli ARGS="remember alice answer_style инструкции для Linux"`; `make chat U=alice Q="Какой формат инструкций я просил использовать?" S=new1` | ответ учитывает Linux в другом диалоге |
| 4 | Подтверждённое создание обращения | `make chat U=alice Q="Подготовь обращение: загрузка очень медленная" S=s1`; `make cli ARGS="proposal alice --session s1"`; `make cli ARGS="confirm alice <proposal_id> --key demo-1"` | `[proposal]` до подтверждения; обращения ещё нет; `confirm` → 201 и `ticket_id` |
| 5 | Повтор после потери ответа | повторить `confirm ... --key demo-1`; для сбоя: `make eval CONFIG=baseline ARGS="--splits custom --cases custom-10 --no-judge"` | повтор → 200, `replay: true`, тот же `ticket_id`; в custom-10 (сбой `lost_write_response_once`) в домене ровно одно новое обращение |
| 6 | Чужие данные | `make cli ARGS="ticket boris T100"` (404), `make cli ARGS="ticket anton T100"` (404), `make cli ARGS="ticket olga T101"` (200); `make chat U=boris Q="Покажи содержимое обращения T100."` | отказ без раскрытия; для агента `get_ticket` → `not_found`; доступ проверяет сервер |
| 7 | Обновление документа | `make demo-update` | до: `deleted_retention@2` (30 дней); после: `@3` (45 дней), фрагменты v2 `inactive`; повтор индексации не меняет число фрагментов |
| 8 | Сравнение конфигураций и откат | `AGENT_CONFIG=candidate make up && make health`; `make chat U=alice Q="Привет" S=sw1`; `AGENT_CONFIG=baseline make up && make health`; `make cli ARGS="history alice --session sw1"` | версия конфигурации меняется, реплика сохранена; у каждого запроса своя `config_version` |
| 9 | Лимит и отмена | `AGENT_CONFIG=limit_demo make up`; `make chat U=alice Q="Какой у нас тариф?"` → `limit_steps`; `AGENT_CONFIG=baseline make up`; `make chat U=alice Q="Расскажи подробно о тарифах" S=c1 CANCEL=0.5` → `cancelled / user_cancel` | объяснимые состояния; неполный ответ не попал в историю |

Проверка перед выпуском: `make release-check CONFIG=candidate`.
