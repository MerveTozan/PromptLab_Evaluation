CREATE SCHEMA IF NOT EXISTS promptlab;
CREATE TABLE IF NOT EXISTS promptlab.participants (
 token_hash text PRIMARY KEY,
 experiment text NOT NULL CHECK (experiment IN ('base','advanced')),
 rater_id text UNIQUE NOT NULL,
 answers jsonb NOT NULL DEFAULT '{}'::jsonb,
 submitted boolean NOT NULL DEFAULT false,
 created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE promptlab.participants ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON SCHEMA promptlab FROM PUBLIC;
REVOKE ALL ON TABLE promptlab.participants FROM PUBLIC;
