-- A durable product identity is created only after its trigger sample has a machine run.
CREATE TABLE blister.product_events (
    id VARCHAR(50) PRIMARY KEY,
    sample_id UUID NOT NULL REFERENCES blister.samples(id),
    ordinal INTEGER NOT NULL DEFAULT 0 CHECK(ordinal>=0),
    UNIQUE(sample_id,ordinal),
    UNIQUE(id,sample_id)
);
-- Existing historical rows are not fabricated into new triggers. New writes are checked.
ALTER TABLE blister.samples ADD CONSTRAINT samples_collection_identity UNIQUE(id,run_id);
ALTER TABLE blister.products ADD CONSTRAINT products_same_collection
    FOREIGN KEY(sample_id,run_id) REFERENCES blister.samples(id,run_id) NOT VALID;
ALTER TABLE blister.products ADD CONSTRAINT products_trigger_identity
    FOREIGN KEY(id,sample_id) REFERENCES blister.product_events(id,sample_id) NOT VALID;

CREATE FUNCTION blister.check_product_trigger() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM blister.samples s
        JOIN blister.machine_runs m ON m.id=s.machine_run_id AND m.collection_run_id=s.run_id
        WHERE s.id=NEW.sample_id AND m.status='ACTIVE'
          AND (s.payload->>'connected')::boolean IS TRUE
          AND (s.payload->>'running')::boolean IS TRUE
    ) THEN
        RAISE EXCEPTION 'Product trigger requires a running sample in an active machine run';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER product_trigger_guard BEFORE INSERT ON blister.product_events
    FOR EACH ROW EXECUTE FUNCTION blister.check_product_trigger();
