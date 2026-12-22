-- A parcel can fail delivery again under a new ndr_id, so one AWB may have several NDRs.
ALTER TABLE ndr DROP CONSTRAINT IF EXISTS ndr_tenant_awb_key;
CREATE INDEX IF NOT EXISTS idx_ndr_tenant_awb ON ndr (tenant, awb);
