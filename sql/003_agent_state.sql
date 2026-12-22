-- Agent memory between chat turns (pending action, partial address, step-up flags).
ALTER TABLE conversation ADD COLUMN IF NOT EXISTS agent_state jsonb NULL;
