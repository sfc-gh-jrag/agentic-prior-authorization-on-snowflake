-- Payer UM operational state (Snowflake Postgres). Source of truth for claims, events, tasks, reviews, jobs and the
-- notice outbox. Every event is mirrored to Snowflake (WORKFLOW.UM_EVENT, AUDIT.EVENT_LEDGER) for analytics/audit.
-- Applied idempotently by pas-gateway at startup.
CREATE SCHEMA IF NOT EXISTS um;
SET search_path = um;

-- Retired with PA_UM_ORCHESTRATOR (Cortex Workflow mirror tables).
DROP TABLE IF EXISTS um.run_step, um.review_queue, um.decision CASCADE;

-- One prior-authorization request received over PAS. Re-submissions (answers to a request for information)
-- update the same claim and bump submission_seq.
CREATE TABLE IF NOT EXISTS claim (
  claim_id       text PRIMARY KEY,                    -- payer tracking id returned in every ClaimResponse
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
ALTER TABLE claim ADD COLUMN IF NOT EXISTS submission_seq  int NOT NULL DEFAULT 1;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS review_type     text NOT NULL DEFAULT 'standard';   -- standard | expedited
ALTER TABLE claim ADD COLUMN IF NOT EXISTS member_name     text;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS provider_name   text;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS service         text;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS units           numeric;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS lane            text;                -- auto | nurse | md
ALTER TABLE claim ADD COLUMN IF NOT EXISTS route_reason    text;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS escalation_path text[] NOT NULL DEFAULT '{}';
ALTER TABLE claim ADD COLUMN IF NOT EXISTS context         jsonb;               -- ClaimContext (facts, criteria, attempts)
ALTER TABLE claim ADD COLUMN IF NOT EXISTS determination   jsonb;               -- last determination sent
ALTER TABLE claim ADD COLUMN IF NOT EXISTS auth_number     text;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS decided_at      timestamptz;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS run_id          text;                -- active LangGraph thread (nurse lane)
ALTER TABLE claim ADD COLUMN IF NOT EXISTS thread_id       text;                -- physician agent thread
ALTER TABLE claim ADD COLUMN IF NOT EXISTS demo_batch      text;
ALTER TABLE claim ADD COLUMN IF NOT EXISTS clock_paused_s  int NOT NULL DEFAULT 0;   -- time spent pended for info
-- RECEIVED -> TRIAGE -> AUTO_REVIEW | NURSE_REVIEW | MD_REVIEW -> DETERMINING -> NOTIFYING -> APPROVED | MODIFIED | DENIED
-- PENDED_INFO waits for the provider's follow-up submission (-> TRIAGE). See db.TRANSITIONS.
ALTER TABLE claim DROP CONSTRAINT IF EXISTS claim_status_check;
UPDATE claim SET status = 'ERROR' WHERE status NOT IN ('RECEIVED','TRIAGE','AUTO_REVIEW','NURSE_REVIEW','MD_REVIEW',
  'DETERMINING','NOTIFYING','PENDED_INFO','APPROVED','MODIFIED','DENIED','WITHDRAWN','ERROR');
ALTER TABLE claim ADD CONSTRAINT claim_status_check CHECK (status IN ('RECEIVED','TRIAGE','AUTO_REVIEW','NURSE_REVIEW',
  'MD_REVIEW','DETERMINING','NOTIFYING','PENDED_INFO','APPROVED','MODIFIED','DENIED','WITHDRAWN','ERROR'));
ALTER TABLE claim DROP COLUMN IF EXISTS run_id_legacy;
DROP INDEX IF EXISTS um.claim_run_idx;
CREATE INDEX IF NOT EXISTS claim_status_idx ON claim (status, due_at);
CREATE UNIQUE INDEX IF NOT EXISTS claim_provider_case_idx ON claim (provider_case);

-- Append-only step log, hash-chained per claim (db.emit). summary/why are PHI-masked; full payloads by reference.
CREATE TABLE IF NOT EXISTS event (
  event_id      bigserial PRIMARY KEY,
  claim_id      text NOT NULL REFERENCES claim(claim_id) ON DELETE CASCADE,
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
  UNIQUE (claim_id, seq)
);

-- Open human work items (one open task per claim and kind).
CREATE TABLE IF NOT EXISTS task (
  task_id       bigserial PRIMARY KEY,
  claim_id      text NOT NULL REFERENCES claim(claim_id) ON DELETE CASCADE,
  kind          text NOT NULL CHECK (kind IN ('nurse_review','md_review','p2p','intake')),
  assignee_role text NOT NULL,
  state         text NOT NULL DEFAULT 'open' CHECK (state IN ('open','done','cancelled')),
  detail        jsonb NOT NULL DEFAULT '{}',
  created_at    timestamptz NOT NULL DEFAULT now(),
  closed_at     timestamptz,
  closed_by     text
);
CREATE UNIQUE INDEX IF NOT EXISTS task_one_open ON task (claim_id, kind) WHERE state = 'open';

-- Every human review action. The determination gate proves human policy from these rows (not from caller flags).
CREATE TABLE IF NOT EXISTS review (
  review_id      bigserial PRIMARY KEY,
  claim_id       text NOT NULL REFERENCES claim(claim_id) ON DELETE CASCADE,
  submission_seq int NOT NULL DEFAULT 1,
  reviewer       text NOT NULL,
  role           text NOT NULL CHECK (role IN ('nurse','physician')),
  action         text NOT NULL CHECK (action IN ('approve','request_info','refer','sign','p2p_offered','takeover')),
  outcome        text,                                -- approved | modified | denied | pended (sign/approve)
  comment        text,
  detail         jsonb NOT NULL DEFAULT '{}',
  created_at     timestamptz NOT NULL DEFAULT now()
);

-- Durable background work (claim runs, resumes). Claimed with FOR UPDATE SKIP LOCKED; survives restarts.
CREATE TABLE IF NOT EXISTS job (
  job_id      bigserial PRIMARY KEY,
  claim_id    text NOT NULL,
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
  claim_id    text,
  provider_case text,
  kind        text NOT NULL,                          -- pas_submit | pas_update | inquire
  submission_seq int,
  bundle_sha256 text,
  outcome     text,
  received_at timestamptz NOT NULL DEFAULT now()
);

-- Determination notices to the provider (PAS ClaimResponse). One row per claim and submission sequence.
CREATE TABLE IF NOT EXISTS outbox (
  msg_id         bigserial PRIMARY KEY,
  claim_id       text NOT NULL REFERENCES claim(claim_id) ON DELETE CASCADE,
  submission_seq int NOT NULL,
  kind           text NOT NULL DEFAULT 'notice',
  payload        jsonb NOT NULL,
  status         text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','SENT','FAILED')),
  attempts       int NOT NULL DEFAULT 0,
  next_at        timestamptz NOT NULL DEFAULT now(),
  last_error     text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  sent_at        timestamptz,
  UNIQUE (claim_id, submission_seq, kind)
);

-- Push every change to the UI: pas-gateway LISTENs on um_events and fans out over SSE.
CREATE OR REPLACE FUNCTION notify_um_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r jsonb := to_jsonb(NEW);
BEGIN
  PERFORM pg_notify('um_events', json_build_object(
    'table', TG_TABLE_NAME, 'claim_id', r->>'claim_id', 'case_id', r->>'claim_id', 'status', r->>'status',
    'state', r->>'state', 'event_id', r->>'event_id', 'seq', r->>'seq', 'kind', r->>'kind')::text);
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS claim_notify ON claim;
CREATE TRIGGER claim_notify AFTER INSERT OR UPDATE ON claim FOR EACH ROW EXECUTE FUNCTION notify_um_event();
DROP TRIGGER IF EXISTS event_notify ON event;
CREATE TRIGGER event_notify AFTER INSERT ON event FOR EACH ROW EXECUTE FUNCTION notify_um_event();
DROP TRIGGER IF EXISTS task_notify ON task;
CREATE TRIGGER task_notify AFTER INSERT OR UPDATE ON task FOR EACH ROW EXECUTE FUNCTION notify_um_event();

CREATE OR REPLACE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;
DROP TRIGGER IF EXISTS claim_touch ON claim;
CREATE TRIGGER claim_touch BEFORE UPDATE ON claim FOR EACH ROW EXECUTE FUNCTION touch_updated_at();

-- Demo reset (pas-gateway /admin/reset). The Snowflake audit ledger is never touched.
CREATE OR REPLACE FUNCTION um.reset_demo() RETURNS void LANGUAGE plpgsql SET search_path = um AS $$
BEGIN
  TRUNCATE um.event, um.task, um.review, um.job, um.inbox, um.outbox, um.claim RESTART IDENTITY CASCADE;
END $$;
