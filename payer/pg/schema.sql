-- Payer UM operational state (Snowflake Postgres). Source of truth for auth requests, events, tasks, reviews, jobs and the
-- notice outbox. Every event is mirrored to Snowflake (WORKFLOW.UM_EVENT, AUDIT.EVENT_LEDGER) for analytics/audit.
-- Applied idempotently by pas-gateway at startup.
CREATE SCHEMA IF NOT EXISTS um;
SET search_path = um;

-- Retired with PA_UM_ORCHESTRATOR (Cortex Workflow mirror tables).
DROP TABLE IF EXISTS um.run_step, um.review_queue, um.decision CASCADE;

-- Rename (2026-11): the prior-auth request was called "claim" (claim_id) and its documents lived in @CLAIM_DOCS.
-- Migrates in place; a no-op once applied. Real claims (FHIR Claim, UM.CLAIM_HISTORY) keep their names.
DO $$
DECLARE r record;
BEGIN
  IF to_regclass('um.claim') IS NOT NULL AND to_regclass('um.auth_request') IS NULL THEN
    DROP TRIGGER IF EXISTS claim_notify ON um.claim;
    DROP TRIGGER IF EXISTS claim_touch ON um.claim;
    ALTER TABLE um.claim DROP CONSTRAINT IF EXISTS claim_status_check;
    ALTER TABLE um.claim RENAME TO auth_request;
    ALTER INDEX IF EXISTS um.claim_pkey RENAME TO auth_request_pkey;
    ALTER INDEX IF EXISTS um.claim_status_idx RENAME TO auth_request_status_idx;
    ALTER INDEX IF EXISTS um.claim_provider_case_idx RENAME TO auth_request_provider_case_idx;
    UPDATE um.auth_request SET bundle = replace(bundle::text, 'WORKFLOW.CLAIM_DOCS/', 'WORKFLOW.AUTH_DOCS/')::jsonb
      WHERE bundle::text LIKE '%WORKFLOW.CLAIM_DOCS/%';
  END IF;
  FOR r IN SELECT table_name FROM information_schema.columns
           WHERE table_schema = 'um' AND column_name = 'claim_id' LOOP
    EXECUTE format('ALTER TABLE um.%I RENAME COLUMN claim_id TO auth_id', r.table_name);
  END LOOP;
END $$;

-- One prior-authorization request received over PAS. Re-submissions (answers to a request for information)
-- update the same auth request and bump submission_seq.
CREATE TABLE IF NOT EXISTS auth_request (
  auth_id       text PRIMARY KEY,                    -- payer tracking id returned in every ClaimResponse
  provider_case  text NOT NULL,                       -- provider's PA case id (callback correlation)
  member_id      text NOT NULL,
  provider_npi   text,
  cpt            text NOT NULL,
  policy_id      text,
  urgent         boolean NOT NULL DEFAULT false,
  bundle         jsonb NOT NULL,                      -- latest inbound FHIR Bundle (documents by reference)
  status         text NOT NULL DEFAULT 'RECEIVED',
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  due_at         timestamptz NOT NULL                 -- CMS-0057-F: 72h expedited / 7 calendar days standard
);
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS submission_seq  int NOT NULL DEFAULT 1;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS review_type     text NOT NULL DEFAULT 'standard';   -- standard | expedited
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS member_name     text;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS provider_name   text;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS service         text;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS units           numeric;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS lane            text;                -- auto | nurse | md
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS route_reason    text;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS escalation_path text[] NOT NULL DEFAULT '{}';
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS context         jsonb;               -- AuthContext (facts, criteria, attempts)
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS determination   jsonb;               -- last determination sent
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS auth_number     text;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS decided_at      timestamptz;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS run_id          text;                -- active LangGraph thread (nurse lane)
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS thread_id       text;                -- physician agent thread
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS demo_batch      text;
ALTER TABLE auth_request ADD COLUMN IF NOT EXISTS clock_paused_s  int NOT NULL DEFAULT 0;   -- time spent pended for info
-- RECEIVED -> TRIAGE -> AUTO_REVIEW | NURSE_REVIEW | MD_REVIEW -> DETERMINING -> NOTIFYING -> APPROVED | MODIFIED | DENIED
-- PENDED_INFO waits for the provider's follow-up submission (-> TRIAGE). See db.TRANSITIONS.
ALTER TABLE auth_request DROP CONSTRAINT IF EXISTS auth_request_status_check;
UPDATE auth_request SET status = 'ERROR' WHERE status NOT IN ('RECEIVED','TRIAGE','AUTO_REVIEW','NURSE_REVIEW','MD_REVIEW',
  'DETERMINING','NOTIFYING','PENDED_INFO','APPROVED','MODIFIED','DENIED','WITHDRAWN','ERROR');
ALTER TABLE auth_request ADD CONSTRAINT auth_request_status_check CHECK (status IN ('RECEIVED','TRIAGE','AUTO_REVIEW','NURSE_REVIEW',
  'MD_REVIEW','DETERMINING','NOTIFYING','PENDED_INFO','APPROVED','MODIFIED','DENIED','WITHDRAWN','ERROR'));
ALTER TABLE auth_request DROP COLUMN IF EXISTS run_id_legacy;
DROP INDEX IF EXISTS um.auth_request_run_idx;
CREATE INDEX IF NOT EXISTS auth_request_status_idx ON auth_request (status, due_at);
CREATE UNIQUE INDEX IF NOT EXISTS auth_request_provider_case_idx ON auth_request (provider_case);

-- Append-only step log, hash-chained per auth request (db.emit). summary/why are PHI-masked; full payloads by reference.
CREATE TABLE IF NOT EXISTS event (
  event_id      bigserial PRIMARY KEY,
  auth_id      text NOT NULL REFERENCES auth_request(auth_id) ON DELETE CASCADE,
  ts            timestamptz NOT NULL DEFAULT now(),
  seq           int NOT NULL,
  stage         text NOT NULL CHECK (stage IN ('intake','triage','route','auto','nurse','md','determine','notice','provider')),
  node          text NOT NULL,
  via_edge      text,
  kind          text NOT NULL CHECK (kind IN ('step','tool_call','handoff','review','decision','error')),
  actor         text NOT NULL,
  agent_fqn     text,
  agent_version text,
  tool          text,
  duration_ms   int,
  summary       text,
  why           text,
  citations     jsonb NOT NULL DEFAULT '[]',
  context       jsonb,
  payload_ref   text,
  payload_hash  text,
  run_ref       text,
  tokens        int,
  credits_est   numeric(10,5),
  versions      jsonb,
  prev_hash     text,
  event_hash    text,
  UNIQUE (auth_id, seq)
);

-- Open human work items (one open task per auth request and kind).
CREATE TABLE IF NOT EXISTS task (
  task_id       bigserial PRIMARY KEY,
  auth_id      text NOT NULL REFERENCES auth_request(auth_id) ON DELETE CASCADE,
  kind          text NOT NULL CHECK (kind IN ('nurse_review','md_review','p2p','intake')),
  assignee_role text NOT NULL,
  state         text NOT NULL DEFAULT 'open' CHECK (state IN ('open','done','cancelled')),
  detail        jsonb NOT NULL DEFAULT '{}',
  created_at    timestamptz NOT NULL DEFAULT now(),
  closed_at     timestamptz,
  closed_by     text
);
CREATE UNIQUE INDEX IF NOT EXISTS task_one_open ON task (auth_id, kind) WHERE state = 'open';

-- Every human review action. The determination gate proves human policy from these rows (not from caller flags).
CREATE TABLE IF NOT EXISTS review (
  review_id      bigserial PRIMARY KEY,
  auth_id       text NOT NULL REFERENCES auth_request(auth_id) ON DELETE CASCADE,
  submission_seq int NOT NULL DEFAULT 1,
  reviewer       text NOT NULL,
  role           text NOT NULL CHECK (role IN ('nurse','physician')),
  action         text NOT NULL CHECK (action IN ('approve','request_info','refer','sign','p2p_offered','takeover')),
  outcome        text,                                -- approved | modified | denied | pended (sign/approve)
  comment        text,
  detail         jsonb NOT NULL DEFAULT '{}',
  created_at     timestamptz NOT NULL DEFAULT now()
);

-- Durable background work (auth request runs, resumes). Claimed with FOR UPDATE SKIP LOCKED; survives restarts.
CREATE TABLE IF NOT EXISTS job (
  job_id      bigserial PRIMARY KEY,
  auth_id    text NOT NULL,
  kind        text NOT NULL,                          -- triage | resume_nurse | md_seed | ...
  args        jsonb NOT NULL DEFAULT '{}',
  state       text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','done','failed')),
  attempts    int NOT NULL DEFAULT 0,
  run_after   timestamptz NOT NULL DEFAULT now(),
  locked_at   timestamptz,
  last_error  text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);
CREATE INDEX IF NOT EXISTS job_ready_idx ON job (run_after) WHERE state = 'queued';

-- Inbound PAS messages, by reference (the bundle of record is in Snowflake WORKFLOW.PAS_INBOUND).
CREATE TABLE IF NOT EXISTS inbox (
  msg_id      bigserial PRIMARY KEY,
  auth_id    text,
  provider_case text,
  kind        text NOT NULL,                          -- pas_submit | pas_update | inquire
  submission_seq int,
  bundle_sha256 text,
  outcome     text,
  received_at timestamptz NOT NULL DEFAULT now()
);

-- Determination notices to the provider (PAS ClaimResponse). One row per auth request and submission sequence.
CREATE TABLE IF NOT EXISTS outbox (
  msg_id         bigserial PRIMARY KEY,
  auth_id       text NOT NULL REFERENCES auth_request(auth_id) ON DELETE CASCADE,
  submission_seq int NOT NULL,
  kind           text NOT NULL DEFAULT 'notice',
  payload        jsonb NOT NULL,
  status         text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','SENT','FAILED')),
  attempts       int NOT NULL DEFAULT 0,
  next_at        timestamptz NOT NULL DEFAULT now(),
  last_error     text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  sent_at        timestamptz,
  UNIQUE (auth_id, submission_seq, kind)
);

-- Push every change to the UI: pas-gateway LISTENs on um_events and fans out over SSE.
CREATE OR REPLACE FUNCTION notify_um_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r jsonb := to_jsonb(NEW);
BEGIN
  PERFORM pg_notify('um_events', json_build_object(
    'table', TG_TABLE_NAME, 'auth_id', r->>'auth_id', 'case_id', r->>'auth_id', 'status', r->>'status',
    'state', r->>'state', 'event_id', r->>'event_id', 'seq', r->>'seq', 'kind', r->>'kind')::text);
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS auth_request_notify ON auth_request;
CREATE TRIGGER auth_request_notify AFTER INSERT OR UPDATE ON auth_request FOR EACH ROW EXECUTE FUNCTION notify_um_event();
DROP TRIGGER IF EXISTS event_notify ON event;
CREATE TRIGGER event_notify AFTER INSERT ON event FOR EACH ROW EXECUTE FUNCTION notify_um_event();
DROP TRIGGER IF EXISTS task_notify ON task;
CREATE TRIGGER task_notify AFTER INSERT OR UPDATE ON task FOR EACH ROW EXECUTE FUNCTION notify_um_event();

-- App settings editable from the UI (e.g. 'ai_pricing': edition, price per credit, credit rates per model).
CREATE TABLE IF NOT EXISTS um.app_setting (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- One row per Cortex Agent turn (ai_usage.py): tokens by type, estimated credits, billed credits once reconciled.
CREATE TABLE IF NOT EXISTS um.ai_usage (
  request_id         text PRIMARY KEY,               -- agent request id (same id in traces and ACCOUNT_USAGE)
  auth_id            text,
  stage              text,                           -- lane / step that made the call
  agent              text,
  model              text,
  input_tokens       bigint NOT NULL DEFAULT 0,      -- uncached input
  output_tokens      bigint NOT NULL DEFAULT 0,
  cache_read_tokens  bigint NOT NULL DEFAULT 0,
  cache_write_tokens bigint NOT NULL DEFAULT 0,
  total_tokens       bigint NOT NULL DEFAULT 0,
  credits_est        numeric(14,6),
  credits_billed     numeric(14,6),                  -- CORTEX_AGENT_USAGE_HISTORY.TOKEN_CREDITS
  duration_ms        integer,
  source             text NOT NULL,                  -- api | trace
  started_at         timestamptz NOT NULL DEFAULT now(),
  ended_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ai_usage_key_idx ON um.ai_usage (auth_id);
CREATE INDEX IF NOT EXISTS ai_usage_started_idx ON um.ai_usage (started_at);
DROP TRIGGER IF EXISTS ai_usage_notify ON um.ai_usage;
CREATE TRIGGER ai_usage_notify AFTER INSERT OR UPDATE ON um.ai_usage FOR EACH ROW EXECUTE FUNCTION notify_um_event();

CREATE OR REPLACE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;
DROP TRIGGER IF EXISTS auth_request_touch ON auth_request;
CREATE TRIGGER auth_request_touch BEFORE UPDATE ON auth_request FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

-- Demo reset (pas-gateway /admin/reset). The Snowflake audit ledger is never touched.
CREATE OR REPLACE FUNCTION um.reset_demo() RETURNS void LANGUAGE plpgsql SET search_path = um AS $$
BEGIN
  TRUNCATE um.event, um.task, um.review, um.job, um.inbox, um.outbox, um.auth_request, um.ai_usage RESTART IDENTITY CASCADE;
END $$;
