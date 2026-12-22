-- Customer details live in pii_vault. These copies were never read.
UPDATE ndr SET raw = raw - 'customer' - 'address' WHERE raw ?| array['customer', 'address'];

ALTER TABLE message ALTER COLUMN masked_text DROP NOT NULL;
UPDATE message SET masked_text = NULL WHERE masked_text IS NOT NULL;

-- A finished chat no longer needs the address draft.
UPDATE conversation SET agent_state = agent_state - 'partial_address'
WHERE state IN ('resolved', 'opted_out') AND agent_state ? 'partial_address';
