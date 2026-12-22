-- Phase 01: mark seeded sample NDRs for the landing page and demo links.
ALTER TABLE ndr ADD COLUMN IF NOT EXISTS is_sample boolean NOT NULL DEFAULT false;
