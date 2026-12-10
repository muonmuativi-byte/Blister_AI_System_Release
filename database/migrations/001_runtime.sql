CREATE SCHEMA IF NOT EXISTS blister;
CREATE TABLE IF NOT EXISTS blister.runs (
    id UUID PRIMARY KEY, name TEXT NOT NULL, source TEXT NOT NULL CHECK(source IN ('SIMULATION','REAL')),
    started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), ended_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS blister.samples (
    id UUID PRIMARY KEY, run_id UUID NOT NULL REFERENCES blister.runs(id), seq BIGINT NOT NULL CHECK(seq>=0),
    timestamp TIMESTAMPTZ NOT NULL, received_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    payload JSONB NOT NULL, UNIQUE(run_id,seq)
);
CREATE INDEX IF NOT EXISTS samples_latest ON blister.samples(run_id,seq DESC);
CREATE TABLE IF NOT EXISTS blister.products (
    id VARCHAR(50) PRIMARY KEY, run_id UUID NOT NULL REFERENCES blister.runs(id),
    sample_id UUID NOT NULL REFERENCES blister.samples(id), timestamp TIMESTAMPTZ NOT NULL,
    result TEXT NOT NULL CHECK(result IN ('OK','NG','ERROR','TIMEOUT')),
    sorted_to TEXT NOT NULL CHECK(sorted_to IN ('OK','NG','UNKNOWN')),
    payload JSONB NOT NULL,
    CHECK(result NOT IN ('ERROR','TIMEOUT') OR sorted_to='UNKNOWN')
);
CREATE INDEX IF NOT EXISTS products_run_time ON blister.products(run_id,timestamp);
CREATE TABLE IF NOT EXISTS blister.active_alarms (
    run_id UUID NOT NULL REFERENCES blister.runs(id), code TEXT NOT NULL,
    severity TEXT NOT NULL CHECK(severity IN ('WARNING','CRITICAL')), description TEXT NOT NULL,
    raised_at TIMESTAMPTZ NOT NULL, PRIMARY KEY(run_id,code)
);
CREATE TABLE IF NOT EXISTS blister.alarm_events (
    id BIGSERIAL PRIMARY KEY, run_id UUID NOT NULL REFERENCES blister.runs(id),
    sample_id UUID NOT NULL REFERENCES blister.samples(id), timestamp TIMESTAMPTZ NOT NULL,
    code TEXT NOT NULL, severity TEXT NOT NULL CHECK(severity IN ('WARNING','CRITICAL')),
    description TEXT NOT NULL, event TEXT NOT NULL CHECK(event IN ('RAISED','CLEARED')),
    UNIQUE(sample_id,code,event)
);
CREATE INDEX IF NOT EXISTS alarm_events_run ON blister.alarm_events(run_id,id DESC);
