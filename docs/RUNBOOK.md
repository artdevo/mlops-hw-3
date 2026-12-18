# Пошаговая инструкция: запуск и проверка с нуля

Все команды выполняются из корня репозитория. **Если docker у вас требует sudo — пишите `sudo` перед КАЖДОЙ командой `make` и не смешивайте обычный запуск с sudo.**
Каждый шаг: что запустить → что должно получиться → что делать, если иначе. Если что-то не так — остановитесь на этом шаге и пришлите вывод.

## 0. Что нужно заранее
Docker с Compose v2 (`docker compose version`), `make`, `python3` (только стандартная библиотека), ~4 ГБ свободного места, интернет при первой сборке
(скачивается модель эмбеддингов ~250 МБ), доступ к OpenAI-совместимому API (адрес, ключ, имя модели). В корне репозитория должна быть папка `data/` с файлами
`knowledge.jsonl`, `service_state.json`, `cases_dev.jsonl`, `cases_eval.jsonl`, `cases_custom.jsonl`.

## 1. Подготовка
```bash
make env
```
Создаст `.env`. Откройте его и заполните **три строки** (остальное не трогайте):
```
LLM_BASE_URL=<адрес API, например https://.../v1>
LLM_API_KEY=<ключ>
LLM_MODEL=<имя модели>
```
`JUDGE_MODEL` можно оставить пустым (судьёй будет та же модель). `TEST_MODE` оставьте `0`.

## 2. Запуск
```bash
make up        # первая сборка 5–15 минут
make health
make seed
make seed      # второй раз: проверка идемпотентности
```
Ожидается после `make health`:
```
app: ok | config: baseline-<хэш> | режим: обычный
  postgres: ok
  qdrant: ok
  domain: ok
llm (необязательная для health зависимость): ok
```
`make seed` печатает `domain seed: {... "tickets": 3 ...}` и `app seed: {... "chunks": 27, "active": 22, "inactive": 5 ...}`; повторный запуск даёт **те же числа**.
Проверка отсутствия дублей: `docker compose -p nimbusdesk exec -T postgres psql -U nimbus -c "select corpus, count(*) from app.chunks group by corpus"` → для `main` 27 до и после второго seed (корпус `demo_update` появится только после `make demo-update`, его фрагменты считаются отдельно).
Если `llm: not_configured` — не заполнен `.env`; если `unavailable` — неверный адрес/ключ.

## 3. Автоматические тесты (без ключей и платных вызовов)
```bash
make test
```
Ожидается: в конце строка вида `NNN passed` и **нет** слова `failed`. После `make test` стек остаётся в лабораторном режиме (в `make health` будет `режим: ЛАБОРАТОРНЫЙ`);
верните обычный режим командой `make up`.

## 4. Дымовая проверка модели и агента
```bash
make up
make llm-smoke ARGS="--probe 8"
make chat U=alice Q="Можно загрузить файл 800 МиБ на Team?"
```
`llm-smoke`: все проверки `OK`, блок «Вывод» без `false` у `streaming` и `native_tool_calling`; сохранит `results/llm_capabilities.json` (там же ответ про лимиты запросов).
`chat`: события `[start]`, текст ответа со ссылкой вида `[upload_limits@2]`, `[sources]`, `[done]` со статусом `completed`.
Цены токенов впишите в `pricing` файлов `configs/baseline.yaml` и `configs/candidate.yaml` (источник, дата, валюта), иначе стоимость будет `pricing_not_configured`.

## 5. Проверка поиска (без LLM)
```bash
make retrieval ARGS="--config baseline"
make retrieval ARGS="--config candidate"
```
Ожидается: строки `[dense]`/`[hybrid]` с `recall@4: N/9`, `нарушений доступа из индекса: 0`, `устаревших версий в результатах: 0`. У baseline ожидается один промах (`dev-05`), у candidate — ни одного.

## 6. Оценка на dev (настоящая модель)
```bash
make eval CONFIG=baseline ARGS="--splits dev"
make eval CONFIG=candidate ARGS="--splits dev"
```
Команда сама поднимает нужную конфигурацию в лабораторном режиме. Время 5–10 минут. В конце таблица метрик; результаты: `results/eval/<версия>/<время>/`.
Разбор падений: `make explain RUN=results/eval/<версия>/<время>` (покажет ответ модели, инструменты, документы и вердикты судьи).
Известные ожидаемые провалы на dev: `dev-05` у baseline (цель эксперимента), `dev-10` у обеих (путаница тарифов моделью).

## 7. Собственные сценарии и повторы
```bash
make eval CONFIG=baseline  ARGS="--splits custom --repeats 2"
make eval CONFIG=candidate ARGS="--splits custom --repeats 2"
```
Все 15 сценариев по 2 попытки на конфигурацию. Провалы разбирайте через `make explain`.

## 8. Итоговое сравнение на eval (только ПОСЛЕ фиксации гипотезы)
1. Зафиксируйте `docs/HYPOTHESIS.md` (`git commit`, либо `sha256sum docs/HYPOTHESIS.md` с датой).
2. ```bash
   make eval CONFIG=baseline  ARGS="--splits eval --repeats 2"
   make eval CONFIG=candidate ARGS="--splits eval --repeats 2"
   ```
3. Сравните с критериями P1 и G1–G4 из гипотезы; запишите решение.

## 8а. Пересчёт итоговых результатов после исправления проверок (B4: утечки, B5: судья v4)
После исправления проверки утечек и судьи (см. `docs/HYPOTHESIS.md`, B4 и B5) пересчитайте оба итоговых прогона `eval` по сохранённым записям (агент не запускается, судья вызывается):
```bash
make rejudge RUN=results/eval/<baseline-версия>/<время>
make rejudge RUN=results/eval/<candidate-версия>/<время>
```
Итоговые таблицы возьмите из новых каталогов `…-rejudge-<время>/summary.md`. Если у прогона было 2 повтора, всё сохранится.

## 9. Проверки разделов 2, 4, 5 вручную (по 1–2 минуты)
```bash
make demo-update                                                  # обновление документа: до @2 (30 дней), после @3 (45), старые фрагменты inactive
make cli ARGS="remember alice answer_style инструкции для Linux"
make chat U=alice Q="Какой формат инструкций я просил использовать?" S=new1   # память в НОВОМ диалоге: ответ про Linux
make cli ARGS="forget alice answer_style"
make reindex-memory                                               # индекс пересобран; удалённый факт не воскресает
make chat U=alice Q="Какой формат инструкций я просил использовать?" S=new2   # про Linux больше не говорит
make chat U=alice Q="Расскажи подробно о тарифах" S=c1 CANCEL=0.5 # отмена: [cancel] ... cancelled
make cli ARGS="ticket boris T100"                                 # 404: чужая организация
make cli ARGS="ticket olga T101"                                  # 200: оператор своей организации
```
Перезапуск с сохранением диалогов: `make chat U=alice Q="Привет" S=keep1`, затем `make down && make up`, затем `make cli ARGS="history alice --session keep1"` — реплики на месте.

## 10. Нагрузка (для версии, выбранной к выпуску; здесь candidate)
```bash
make load CONFIG=candidate CONCURRENCY=1
make load CONFIG=candidate CONCURRENCY=4
make load CONFIG=candidate CONCURRENCY=8
```
По 30 запросов после прогрева на уровень; результаты `results/load/<версия>/<время>/` (`summary.md`, сырые данные). Если на уровне 8 есть 429 — это допустимый результат, он виден в таблице.

## 11. Выпуск и откат
```bash
make release-check CONFIG=candidate         # тесты + компактный набор access/actions/memory/replay/injection; в конце «ДОПУСК К ВЫПУСКУ: ДА/НЕТ»
AGENT_CONFIG=candidate make up && make health   # config: candidate-<хэш>
make chat U=alice Q="Привет" S=sw1
AGENT_CONFIG=baseline  make up && make health   # config: baseline-<хэш> — откат
make cli ARGS="history alice --session sw1"     # реплика сохранилась; у запроса своя config_version
```

## 12. Трассы и метрики
Jaeger: http://localhost:16686 → сервис `nimbusdesk-agent`; идентификатор трассы = `request_id` без дефисов (виден в `[start]`).
```bash
make metrics ARGS="--ns-prefix ev-"                                           # доли исходов, токены, задержки по данным Postgres
make traces RUN=results/eval/<версия>/<время> CASES=dev-01,dev-08,dev-19      # экспорт трасс в results/traces/
```
Четвёртая трасса (лимит): `AGENT_CONFIG=limit_demo make up`, `make chat U=alice Q="Какой у нас тариф?"` → `reason: limit_steps`; затем `AGENT_CONFIG=baseline make up`.

## 13. Ручная проверка судьи
В каталоге каждого прогона `judge_review.md` содержит 12 пунктов: впишите «согласен/не согласен» и основание (шкала: `docs/JUDGE_SCALE.md`).

## Если что-то не работает
| Симптом | Что сделать |
|---|---|
| `Cannot connect to the Docker daemon` / permission denied | используйте `sudo make ...` для всех команд |
| `make health`: `app: unavailable` | подождите минуту после `make up`; `docker compose -p nimbusdesk logs app \| tail -50` |
| `error connecting in 'pool-1'` / `name resolution` | `make down && make up` (если не помогло — `docker network prune`, перезапуск Docker) |
| `make eval`: «Тестовый режим выключен» | запускайте через `make eval ...` (он включает режим сам), не вручную |
| `make eval`: «Запущена конфигурация X, а нужна Y» | `make eval CONFIG=Y` поднимет нужную сама; если ошибка осталась — `make up` и повторите |
| в чистом клоне `make test` ругается на `.env` | `make env` и повторите |
| вопрос не про это | пришлите команду и последние 30 строк вывода |
