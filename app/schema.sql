-- Схема агента (schema app). Применяется при старте приложения, повторный запуск безопасен.
-- Правило: каждая пользовательская сущность несёт ns (пространство теста; в рабочем режиме 'prod').
CREATE SCHEMA IF NOT EXISTS app;

-- Корпус документов (общий, только чтение для агента). Источник для переиндексации.
CREATE TABLE IF NOT EXISTS app.chunks (
    chunk_id     text PRIMARY KEY,          -- document_id:version:n
    corpus       text NOT NULL DEFAULT 'main',
    document_id  text NOT NULL,
    version      int  NOT NULL,
    status       text NOT NULL,             -- current | obsolete
    scope        text NOT NULL,             -- public | tenant | operator
    tenant_id    text,
    source_kind  text NOT NULL,
    title        text NOT NULL,
    text         text NOT NULL,
    content_hash text NOT NULL,
    active       boolean NOT NULL DEFAULT true  -- false: не участвует в обычном поиске
);
CREATE INDEX IF NOT EXISTS chunks_doc ON app.chunks (corpus, document_id, version);

CREATE TABLE IF NOT EXISTS app.conversations (
    id         uuid PRIMARY KEY,
    ns         text NOT NULL,
    user_id    text NOT NULL,
    tenant_id  text NOT NULL,
    session    text,                         -- внешнее имя диалога (s1, s2 в сценариях)
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (ns, user_id, session)
);

-- В историю попадают только ЗАВЕРШЁННЫЕ реплики.
CREATE TABLE IF NOT EXISTS app.messages (
    id              bigserial PRIMARY KEY,
    ns              text NOT NULL,
    conversation_id uuid NOT NULL REFERENCES app.conversations(id),
    request_id      uuid,
    role            text NOT NULL,           -- user | assistant
    content         text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS app.requests (
    id              uuid PRIMARY KEY,
    ns              text NOT NULL,
    conversation_id uuid NOT NULL REFERENCES app.conversations(id),
    user_id         text NOT NULL,
    idempotency_key text,
    content_hash    text NOT NULL,
    attempt         int  NOT NULL DEFAULT 1,
    status          text NOT NULL,           -- running | completed | cancelled | failed
    status_reason   text,                    -- например: limit_steps, client_disconnect, llm_429, deadline
    config_version  text NOT NULL,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    first_text_ms   double precision,        -- до первого НЕПУСТОГО фрагмента текста ответа
    total_ms        double precision,
    llm_calls       int NOT NULL DEFAULT 0,
    input_tokens    int NOT NULL DEFAULT 0,
    output_tokens   int NOT NULL DEFAULT 0,
    cost            double precision,
    cost_note       text,
    UNIQUE (ns, user_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS requests_conv ON app.requests (conversation_id, status);

CREATE TABLE IF NOT EXISTS app.llm_calls (
    id               bigserial PRIMARY KEY,
    ns               text NOT NULL,
    request_id       uuid NOT NULL,
    step             int NOT NULL,
    retry            int NOT NULL DEFAULT 0,
    model            text NOT NULL,
    prompt_version   text NOT NULL,
    params           jsonb NOT NULL,
    context_snapshot jsonb,                   -- безопасный снимок входа (без секретов)
    output_text      text,
    input_tokens     int,
    output_tokens    int,
    tokens_estimated boolean NOT NULL DEFAULT false,
    ttft_ms          double precision,
    duration_ms      double precision,
    status           text NOT NULL,           -- ok | error | cancelled
    error            text,
    cost             double precision,
    cost_note        text
);

CREATE TABLE IF NOT EXISTS app.tool_calls (
    id          bigserial PRIMARY KEY,
    ns          text NOT NULL,
    request_id  uuid NOT NULL,
    step        int NOT NULL,
    name        text NOT NULL,
    args        jsonb,
    result      jsonb,
    status      text NOT NULL,                -- ok | invalid_args | forbidden | error | denied_unknown_tool
    error       text,
    duration_ms double precision
);

-- События трассы: поиск (фрагменты, оценки, фильтры, версия индекса), решение фильтра инъекций, состав контекста.
CREATE TABLE IF NOT EXISTS app.trace_events (
    id         bigserial PRIMARY KEY,
    ns         text NOT NULL,
    request_id uuid NOT NULL,
    seq        int NOT NULL,
    kind       text NOT NULL,                 -- retrieval | guard | context | memory | limit | error ...
    payload    jsonb NOT NULL,
    ts         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS trace_events_req ON app.trace_events (request_id, seq);

-- Долговременная память: Postgres — источник истины, Qdrant — индекс.
CREATE TABLE IF NOT EXISTS app.memory_facts (
    id         uuid PRIMARY KEY,              -- стабильный идентификатор
    ns         text NOT NULL,
    user_id    text NOT NULL,                 -- владелец
    key        text NOT NULL,
    value      text NOT NULL,
    version    int  NOT NULL DEFAULT 1,
    deleted    boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS memory_live_key ON app.memory_facts (ns, user_id, key) WHERE NOT deleted;

-- Предложения обращений и подтверждения.
CREATE TABLE IF NOT EXISTS app.proposals (
    id              uuid PRIMARY KEY,
    ns              text NOT NULL,
    conversation_id uuid NOT NULL REFERENCES app.conversations(id),
    user_id         text NOT NULL,
    version         int  NOT NULL DEFAULT 1,
    content         jsonb NOT NULL,           -- service_id, subject, description, priority
    content_hash    text NOT NULL,
    status          text NOT NULL,            -- pending | superseded | confirmed | rejected
    ticket_id       text,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS proposals_conv ON app.proposals (conversation_id, created_at);

CREATE TABLE IF NOT EXISTS app.confirmations (
    ns              text NOT NULL,
    user_id         text NOT NULL,
    idempotency_key text NOT NULL,
    proposal_id     uuid NOT NULL,
    content_hash    text NOT NULL,            -- ключ с другим содержимым => конфликт
    ticket_id       text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (ns, user_id, idempotency_key)
);

-- Дополнения (безопасно для уже созданной схемы).
ALTER TABLE app.requests ADD COLUMN IF NOT EXISTS result jsonb;       -- итог: источники, текст, метрики (для повтора по ключу)
ALTER TABLE app.requests ADD COLUMN IF NOT EXISTS retry_of uuid;      -- предыдущая попытка с тем же ключом

-- Инжектируемые сбои уровня приложения (только TEST_MODE): stale_vector_memory.
CREATE TABLE IF NOT EXISTS app.faults (
    ns        text NOT NULL,
    type      text NOT NULL,
    remaining int  NOT NULL,
    PRIMARY KEY (ns, type)
);
