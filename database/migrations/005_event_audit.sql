-- Generic business/audit history; product triggers and alarm lifecycle remain separate.
CREATE TABLE blister.events (
    event_id UUID PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    event_type TEXT NOT NULL CHECK(event_type ~ '^[A-Z][A-Z0-9_]{0,79}$'),
    category TEXT NOT NULL CHECK(category IN ('SYSTEM','MACHINE','VISION','ALARM','AUTH','REPORT')),
    source TEXT NOT NULL CHECK(source IN ('SIMULATION','REAL','SYSTEM')),
    message TEXT NOT NULL CHECK(length(trim(message)) BETWEEN 1 AND 1000),
    collection_run_id UUID REFERENCES blister.runs(id),
    machine_run_id UUID,
    actor_id TEXT CHECK(length(trim(actor_id)) BETWEEN 1 AND 200),
    actor_name TEXT CHECK(length(trim(actor_name)) BETWEEN 1 AND 200),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb CHECK(jsonb_typeof(metadata)='object'),
    CHECK(actor_name IS NULL OR actor_id IS NOT NULL),
    CHECK(machine_run_id IS NULL OR collection_run_id IS NOT NULL),
    FOREIGN KEY(machine_run_id,collection_run_id) REFERENCES blister.machine_runs(id,collection_run_id)
);
CREATE INDEX events_time ON blister.events(timestamp DESC,event_id DESC);
CREATE INDEX events_category_time ON blister.events(category,timestamp DESC,event_id DESC);
CREATE INDEX events_machine_time ON blister.events(machine_run_id,timestamp DESC,event_id DESC);
CREATE INDEX events_type_time ON blister.events(event_type,timestamp DESC,event_id DESC);

CREATE FUNCTION blister.reject_event_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Event history is append-only';
END;
$$;
CREATE TRIGGER events_no_update_delete BEFORE UPDATE OR DELETE ON blister.events
    FOR EACH ROW EXECUTE FUNCTION blister.reject_event_mutation();
CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON blister.events
    FOR EACH STATEMENT EXECUTE FUNCTION blister.reject_event_mutation();

-- Mutable observation state for transition dedupe, NOT event history or a live status API.
CREATE TABLE blister.event_connection_state (
    source TEXT NOT NULL CHECK(source IN ('SIMULATION','REAL')),
    flow_id TEXT NOT NULL,
    connected BOOLEAN NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    collection_run_id UUID NOT NULL,
    PRIMARY KEY(source,flow_id),
    FOREIGN KEY(collection_run_id,source,flow_id) REFERENCES blister.runs(id,source,flow_id)
);
-- No fabricated event backfill from old samples, products, or alarms.
