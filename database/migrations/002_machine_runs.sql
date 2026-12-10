-- runs remains a gateway/data-collection session. No legacy history is inferred.
ALTER TABLE blister.runs ADD COLUMN flow_id TEXT;
ALTER TABLE blister.runs ADD CONSTRAINT runs_flow_identity UNIQUE(id, source, flow_id);
CREATE UNIQUE INDEX runs_one_live_flow ON blister.runs(source, flow_id)
    WHERE ended_at IS NULL AND flow_id IS NOT NULL;

CREATE TABLE blister.machine_runs (
    id UUID PRIMARY KEY,
    collection_run_id UUID NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('SIMULATION','REAL')),
    flow_id TEXT NOT NULL CHECK(length(trim(flow_id)) > 0),
    started_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    status TEXT NOT NULL CHECK(status IN ('ACTIVE','ENDED','INTERRUPTED')),
    end_reason TEXT CHECK(end_reason IN ('STOP','DATA_GAP','RESTART','COLLECTION_ENDED')),
    FOREIGN KEY(collection_run_id,source,flow_id) REFERENCES blister.runs(id,source,flow_id),
    UNIQUE(id,collection_run_id),
    CHECK(last_seen_at >= started_at),
    CHECK(ended_at IS NULL OR ended_at >= last_seen_at),
    CHECK((status='ACTIVE' AND ended_at IS NULL AND end_reason IS NULL)
       OR (status='ENDED' AND ended_at IS NOT NULL AND end_reason IS NOT NULL AND end_reason='STOP')
       OR (status='INTERRUPTED' AND ended_at IS NOT NULL AND end_reason IS NOT NULL AND end_reason<>'STOP'))
);
CREATE UNIQUE INDEX machine_runs_one_active_flow ON blister.machine_runs(source,flow_id)
    WHERE status='ACTIVE';
CREATE INDEX machine_runs_history ON blister.machine_runs(collection_run_id,started_at DESC,id);
ALTER TABLE blister.samples ADD COLUMN machine_run_id UUID;
ALTER TABLE blister.samples ADD CONSTRAINT samples_machine_run_fk
    FOREIGN KEY(machine_run_id,run_id) REFERENCES blister.machine_runs(id,collection_run_id);
CREATE INDEX samples_machine_run ON blister.samples(machine_run_id) WHERE machine_run_id IS NOT NULL;
