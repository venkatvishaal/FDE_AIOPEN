-- Who queued the action: a desk login, or NULL for the customer. Not part of the signed payload.
ALTER TABLE action_intent ADD COLUMN IF NOT EXISTS created_by text NULL;
-- When the automatic voice call rang (phase 12).
ALTER TABLE conversation ADD COLUMN IF NOT EXISTS auto_called_at timestamptz NULL;
