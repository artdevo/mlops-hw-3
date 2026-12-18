# NimbusDesk support agent. Команды из ASSIGNMENT.md (раздел 1).
# На хосте нужны только docker (compose v2), make и python3 (стандартная библиотека). ВСЕ инструменты оценки работают в контейнерах.
# Если docker у вас требует sudo — запускайте КАЖДУЮ команду через sudo (sudo make ...) и не смешивайте.
CONFIG ?= baseline
CONCURRENCY ?= 4
DC = docker compose -p nimbusdesk
GIT_COMMIT := $(shell git rev-parse --short HEAD 2>/dev/null)
# «Лабораторный» режим для оценки/нагрузки/тестов: включает /_test/* и изолированные пространства; конфигурацию задаёт CONFIG.
LAB = TEST_MODE=1 AGENT_CONFIG=$(CONFIG) GIT_COMMIT=$(GIT_COMMIT)

.PHONY: env up health seed test eval load down clean lab-up tools-build llm-smoke retrieval reindex-memory release-check demo-update metrics \
        explain rejudge traces chat cli

env:            ## создать .env (случайные токены для всех пользователей из data/service_state.json); существующие значения не меняются
	@python3 scripts/make_env.py

up: env         ## собрать и запустить окружение в ОБЫЧНОМ режиме; данные сохраняются
	@mkdir -p results
	$(DC) up -d --build --wait

health:         ## приложение и обязательные зависимости; LLM — отдельной строкой
	@python3 scripts/health.py

seed:           ## идемпотентная загрузка данных (состояние домена, документы и индекс)
	$(DC) exec -T domain python -m domain_service.seed
	$(DC) exec -T app python -m scripts.seed

test: env       ## автоматические проверки без платных вызовов и без ключей (LLM_PROVIDER=fake), включая сбои
	@mkdir -p results
	TEST_MODE=1 $(DC) build app
	TEST_MODE=1 $(DC) up -d --build --wait postgres qdrant domain
	TEST_MODE=1 $(DC) run --rm -T --no-deps -e LLM_PROVIDER=fake app pytest -q tests

lab-up: env     ## (служебная) поднять стек в лабораторном режиме с конфигурацией CONFIG
	@mkdir -p results
	$(LAB) $(DC) build tools
	$(LAB) $(DC) up -d --build --wait

eval: lab-up    ## make eval CONFIG=baseline ARGS="--splits dev --repeats 2" — настоящая модель, результаты в results/eval/
	$(LAB) $(DC) run --rm -T --no-deps tools python -m eval.runner --config $(CONFIG) $(ARGS)

load: lab-up    ## make load CONFIG=baseline CONCURRENCY=4 — по 30 запросов после прогрева, результаты в results/load/
	$(LAB) $(DC) run --rm -T --no-deps tools python -m eval.load --config $(CONFIG) --concurrency $(CONCURRENCY) $(ARGS)

release-check: test lab-up  ## допуск к выпуску: make release-check CONFIG=candidate (тесты + компактный набор на настоящей модели)
	$(LAB) $(DC) run --rm -T --no-deps tools python -m eval.runner --config $(CONFIG) --splits dev,custom --categories access,actions,memory,replay,injection --gate

tools-build:    ## (служебная) пересобрать образ инструментов, чтобы не запускать устаревший код
	$(DC) build tools

explain: tools-build  ## разбор попыток: make explain RUN=results/eval/<версия>/<run_id> [ARGS="--cases dev-05,dev-10"]
	$(DC) run --rm -T --no-deps tools python -m eval.explain $(RUN) $(ARGS)

rejudge: tools-build  ## повторная оценка судьёй готового прогона без вызова агента: make rejudge RUN=results/eval/<версия>/<run_id>
	$(DC) run --rm -T --no-deps tools python -m eval.rejudge $(RUN) $(ARGS)

traces: tools-build  ## экспорт трасс из прогона: make traces RUN=results/eval/<версия>/<run_id> CASES=dev-01,dev-08,dev-19
	$(DC) run --rm -T --no-deps tools python -m eval.export_traces $(RUN) --cases $(CASES)

chat:           ## один вопрос агенту: make chat U=alice Q="Можно загрузить файл 800 МиБ на Team?" [S=сессия] [CANCEL=секунды]
	$(DC) exec -T app python scripts/chat_cli.py chat $(U) "$(Q)" --session $(or $(S),default) $(if $(CANCEL),--cancel-after $(CANCEL))

cli:            ## другие команды клиента: make cli ARGS="remember alice язык_инструкций Linux" (см. scripts/chat_cli.py)
	$(DC) exec -T app python scripts/chat_cli.py $(ARGS)

llm-smoke:      ## возможности модели из .env: стрим, usage, tool calling (make llm-smoke ARGS="--probe 8")
	@mkdir -p results
	$(DC) exec -T app python -m scripts.llm_smoke $(ARGS)

retrieval:      ## быстрая проверка поиска на сценариях без LLM: make retrieval ARGS="--config candidate"
	@mkdir -p results
	$(DC) exec -T app python -m scripts.check_retrieval $(ARGS)

reindex-memory: ## пересобрать индекс памяти из Postgres (удалённые факты не воскрешаются)
	$(DC) exec -T app python -m scripts.reindex_memory

demo-update:    ## демонстрация обновления документа (копия данных, отдельный корпус; рабочий корпус не меняется)
	$(DC) exec -T app python -m scripts.doc_update_demo

metrics:        ## доли ошибок, отмен, повторов, лимитов; токены, задержки по данным Postgres (make metrics ARGS="--ns-prefix ev-")
	$(DC) exec -T app python -m scripts.metrics_report $(ARGS)

down:           ## остановить сервисы, данные сохранить
	$(DC) down

clean:          ## УДАЛЯЕТ тома Postgres, Qdrant и домена ЭТОГО проекта (диалоги, память, обращения, индекс) — см. README
	$(DC) down -v --remove-orphans
