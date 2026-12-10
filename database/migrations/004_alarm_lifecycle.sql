-- Preserve legacy tables/events. Instances are the canonical lifecycle after this migration.
CREATE TABLE blister.alarm_instances (
    alarm_instance_id UUID PRIMARY KEY,
    code TEXT NOT NULL,
    severity TEXT NOT NULL CHECK(severity IN ('WARNING','CRITICAL')),
    description TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('SIMULATION','REAL')),
    flow_id TEXT NOT NULL CHECK(length(trim(flow_id)) > 0),
    collection_run_id UUID NOT NULL,
    machine_run_id UUID,
    raised_sample_id UUID,
    raised_at TIMESTAMPTZ NOT NULL,
    acknowledged_at TIMESTAMPTZ,
    acknowledged_by TEXT CHECK(length(trim(acknowledged_by)) BETWEEN 1 AND 200),
    cleared_at TIMESTAMPTZ,
    condition_quality TEXT NOT NULL CHECK(condition_quality IN ('KNOWN','UNKNOWN')),
    last_observed_at TIMESTAMPTZ,
    last_observed_run_id UUID,
    FOREIGN KEY(collection_run_id,source,flow_id) REFERENCES blister.runs(id,source,flow_id),
    FOREIGN KEY(machine_run_id,collection_run_id) REFERENCES blister.machine_runs(id,collection_run_id),
    FOREIGN KEY(raised_sample_id,collection_run_id) REFERENCES blister.samples(id,run_id),
    FOREIGN KEY(last_observed_run_id,source,flow_id) REFERENCES blister.runs(id,source,flow_id),
    CHECK((acknowledged_at IS NULL) = (acknowledged_by IS NULL)),
    CHECK((last_observed_at IS NULL) = (last_observed_run_id IS NULL)),
    CHECK(condition_quality='UNKNOWN' OR last_observed_at IS NOT NULL),
    CHECK(cleared_at IS NULL OR cleared_at >= raised_at)
);
CREATE UNIQUE INDEX alarm_instances_one_active_condition
    ON blister.alarm_instances(source,flow_id,code) WHERE cleared_at IS NULL;
CREATE INDEX alarm_instances_history ON blister.alarm_instances(source,flow_id,raised_at DESC,alarm_instance_id);
ALTER TABLE blister.alarm_events ADD COLUMN alarm_instance_id UUID REFERENCES blister.alarm_instances(alarm_instance_id);
CREATE UNIQUE INDEX alarm_events_instance_transition ON blister.alarm_events(alarm_instance_id,event)
    WHERE alarm_instance_id IS NOT NULL;

-- Carry unresolved legacy conditions conservatively, never infer CLEAR or machine identity.
-- Several old collections may contain the same condition: use its most recent stored raise.
-- No old row is deleted; pre-flow collections remain available through legacy snapshot reads.
INSERT INTO blister.alarm_instances
    (alarm_instance_id,code,severity,description,source,flow_id,collection_run_id,raised_at,condition_quality)
SELECT gen_random_uuid(),code,severity,description,source,flow_id,run_id,raised_at,'UNKNOWN'
FROM (
    SELECT DISTINCT ON (r.source,r.flow_id,a.code)
        a.code,a.severity,a.description,r.source,r.flow_id,a.run_id,a.raised_at
    FROM blister.active_alarms a JOIN blister.runs r ON r.id=a.run_id
    WHERE r.flow_id IS NOT NULL
    ORDER BY r.source,r.flow_id,a.code,a.raised_at DESC,a.run_id
) legacy;
