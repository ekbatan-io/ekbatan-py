-- The framework's outbox: `wallet_eventlog.events`, and `wallet_eventlog.event_notifications`
-- for the in-process handlers, in the `wallet_eventlog` database V0000 creates.
-- Generated once with ekbatan.migrations.emit_ddl(metadata, "mysql"), the two tables declared
-- with schema="wallet_eventlog", and pasted - its first
-- statement, the CREATE DATABASE, is V0000 - rather than built from schema.py at migration time:
-- a migration has to mean the same thing forever.
-- An applied migration is never edited; a change goes in the next file.

CREATE TABLE wallet_eventlog.event_notifications (
    id CHAR(36) NOT NULL,
    event_id CHAR(36) NOT NULL,
    handler_name VARCHAR(255) NOT NULL,
    namespace VARCHAR(255) NOT NULL,
    action_id CHAR(36) NOT NULL,
    action_name VARCHAR(255) NOT NULL,
    action_params LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    started_date DATETIME(6) NOT NULL,
    completion_date DATETIME(6) NOT NULL,
    model_id VARCHAR(255),
    model_type VARCHAR(255),
    event_type VARCHAR(255) NOT NULL,
    payload LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin,
    event_date DATETIME(6) NOT NULL,
    state VARCHAR(24) NOT NULL,
    attempts INTEGER NOT NULL,
    next_retry_at DATETIME(6) NOT NULL,
    created_date DATETIME(6) NOT NULL,
    updated_date DATETIME(6) NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_event_notifications_event_handler UNIQUE (event_id, handler_name),
    CONSTRAINT ck_event_notifications_action_params_json CHECK (JSON_VALID(action_params)),
    CONSTRAINT ck_event_notifications_payload_json CHECK (JSON_VALID(payload))
);

CREATE INDEX ix_event_notifications_due ON wallet_eventlog.event_notifications (state, next_retry_at);

CREATE TABLE wallet_eventlog.events (
    id CHAR(36) NOT NULL,
    namespace VARCHAR(255) NOT NULL,
    action_id CHAR(36) NOT NULL,
    action_name VARCHAR(255) NOT NULL,
    action_params LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    started_date DATETIME(6) NOT NULL,
    completion_date DATETIME(6) NOT NULL,
    model_id VARCHAR(255),
    model_type VARCHAR(255),
    event_type VARCHAR(255),
    payload LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin,
    event_date DATETIME(6) NOT NULL,
    delivered BOOL NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_events_action_params_json CHECK (JSON_VALID(action_params)),
    CONSTRAINT ck_events_payload_json CHECK (JSON_VALID(payload))
);

CREATE INDEX ix_events_undelivered ON wallet_eventlog.events (delivered, event_type, event_date);

CREATE INDEX ix_events_action_id ON wallet_eventlog.events (action_id);
