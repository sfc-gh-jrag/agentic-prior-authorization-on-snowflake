-- Provider PA hub operational state (Snowflake Postgres). Idempotent: safe to re-run as a migration.
-- Source of truth: pa_case = current state, pa_event = append-only step log (playback + metrics).
-- LangGraph checkpoint tables are engine-internal. Snowflake WORKFLOW.PA_EVENT is an analytics mirror only.
-- The UI live-updates via LISTEN pa_events (fanned out over SSE by pa-hub-api).
CREATE SCHEMA IF NOT EXISTS pa;
SET search_path = pa;

CREATE TABLE IF NOT EXISTS pa_case (
  case_id        text PRIMARY KEY,                 -- PA-2026-xxxxx
  order_id       text NOT NULL,
  mrn            text NOT NULL,
  patient_name   text NOT NULL,
  member_id      text NOT NULL,
  cpt            text NOT NULL,
  service        text NOT NULL,
  policy_id      text,
  clinician      text,
  urgent         boolean NOT NULL DEFAULT false,
  status         text NOT NULL DEFAULT 'NEW'        -- NEW, BUILDING, AWAITING_COORDINATOR, SUBMITTED, PENDED, APPROVED, DENIED
                 CHECK (status IN ('NEW','BUILDING','AWAITING_COORDINATOR','SUBMITTED','PENDED','APPROVED','DENIED','CANCELLED')),
  orchestrator   text NOT NULL DEFAULT 'controller',
  run_id         text,                              -- LangGraph thread / CoCo run / agent thread of the active lane
  readiness      int,                               -- Packet Critic score 0-100
  payer_ref      text,                              -- payer claim/tracking id after PAS submit
  decision       text,
  decision_note  text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  sla_due_at     timestamptz
);
ALTER TABLE pa_case ALTER COLUMN orchestrator SET DEFAULT 'controller';
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS lane            text CHECK (lane IN ('auto','sup','int','fix','no_pa'));
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS route_reason    text;
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS escalation_path text[] NOT NULL DEFAULT '{}';
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS sendback_count  int NOT NULL DEFAULT 0;
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS demo_batch      text;
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS metrics         jsonb NOT NULL DEFAULT '{}';
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS context         jsonb NOT NULL DEFAULT '{}';   -- CaseContext (carried across lanes)
ALTER TABLE pa_case DROP CONSTRAINT IF EXISTS pa_case_status_check;
ALTER TABLE pa_case ADD CONSTRAINT pa_case_status_check CHECK (status IN ('NEW','DECIDING','BUILDING','AWAITING_COORDINATOR',
  'AWAITING_COSIGN','FINALIZING','INTERACTIVE','NEEDS_FIX','NO_PA_REQUIRED','RELEASING','SUBMITTED','PENDED','INFO_REQUESTED','APPROVED','DENIED',
  'CANCELLED','ERROR'));
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS request_id      text;           -- pa_request that opened the case
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS submission_seq  int NOT NULL DEFAULT 0;   -- PAS submissions sent (1 = initial)
ALTER TABLE pa_case ADD COLUMN IF NOT EXISTS payer_response  jsonb;          -- last normalized ClaimResponse
CREATE INDEX IF NOT EXISTS pa_case_status_idx ON pa_case (status, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS pa_case_run_idx ON pa_case (run_id) WHERE run_id IS NOT NULL;

-- One row per workflow node execution; this is what the r1 Agent Graph renders.
CREATE TABLE IF NOT EXISTS run_step (
  case_id     text NOT NULL REFERENCES pa_case(case_id) ON DELETE CASCADE,
  step        text NOT NULL,                        -- coverage_rules, evidence, document, packet_critic, coordinator_gate, pas_submit
  agent       text NOT NULL,                        -- display name
  kind        text NOT NULL CHECK (kind IN ('agent','human','sys')),
  state       text NOT NULL CHECK (state IN ('todo','run','done','wait','skip','error')),
  output      jsonb,                                -- node result (cached; makes nodes idempotent on resume)
  tools       text[],
  confidence  numeric(4,3),
  tokens      int,
  started_at  timestamptz,
  finished_at timestamptz,
  PRIMARY KEY (case_id, step)
);

CREATE TABLE IF NOT EXISTS pa_review (                -- coordinator HITL decisions
  review_id   bigserial PRIMARY KEY,
  case_id     text NOT NULL REFERENCES pa_case(case_id) ON DELETE CASCADE,
  reviewer    text NOT NULL,
  action      text NOT NULL CHECK (action IN ('approved','sent_back','cancelled')),
  comment     text,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pa_outbox (                -- transactional outbox to the payer PAS gateway
  msg_id      bigserial PRIMARY KEY,
  case_id     text NOT NULL REFERENCES pa_case(case_id) ON DELETE CASCADE,
  kind        text NOT NULL,                        -- pas_submit, pas_update
  payload     jsonb NOT NULL,                       -- FHIR Bundle (Claim + supporting info)
  status      text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','SENT','FAILED')),
  attempts    int NOT NULL DEFAULT 0,
  last_error  text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  sent_at     timestamptz
);
CREATE INDEX IF NOT EXISTS pa_outbox_pending_idx ON pa_outbox (created_at) WHERE status = 'PENDING';

CREATE TABLE IF NOT EXISTS pa_inbox (                 -- decisions/pends pushed back from the payer
  msg_id      bigserial PRIMARY KEY,
  case_id     text NOT NULL,
  payer_ref   text,
  kind        text NOT NULL,                        -- decision, pend_info
  payload     jsonb NOT NULL,
  received_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (payer_ref, kind, received_at)
);

-- Append-only step log. summary/why are short and AI_REDACT-ed at write time; full payloads live in
-- Snowflake WORKFLOW.PA_EVENT_PAYLOAD (payload_ref), readable only with PA_TECH_VIEWER.
CREATE TABLE IF NOT EXISTS pa_event (
  event_id      bigserial PRIMARY KEY,
  case_id       text NOT NULL REFERENCES pa_case(case_id) ON DELETE CASCADE,
  ts            timestamptz NOT NULL DEFAULT now(),
  seq           int NOT NULL,
  stage         text NOT NULL CHECK (stage IN ('request','decide','route','auto','sup','int','release','submit','payer')),
  node          text NOT NULL,
  via_edge      text,
  kind          text NOT NULL CHECK (kind IN ('step','tool_call','handoff','review','decision','error')),
  actor         text NOT NULL,                      -- agent name, user, 'system', 'demo-bot'
  agent_fqn     text,
  agent_version text,
  tool          text,
  duration_ms   int,
  summary       text,
  why           text,
  citations     jsonb NOT NULL DEFAULT '[]',
  context       jsonb,                              -- CaseContext snapshot on handoffs
  payload_ref   text,
  payload_hash  text,
  run_ref       text,
  tokens        int,
  credits_est   numeric(10,5),
  UNIQUE (case_id, seq)
);
CREATE INDEX IF NOT EXISTS pa_event_case_idx ON pa_event (case_id, seq);
-- audit: versions in force, and a SHA-256 chain per case (record hash + previous event's hash); see db.emit
ALTER TABLE pa_event ADD COLUMN IF NOT EXISTS versions   jsonb;
ALTER TABLE pa_event ADD COLUMN IF NOT EXISTS prev_hash  text;
ALTER TABLE pa_event ADD COLUMN IF NOT EXISTS event_hash text;

-- Open human work items for the Business "My tasks" view.
CREATE TABLE IF NOT EXISTS pa_task (
  task_id      bigserial PRIMARY KEY,
  case_id      text NOT NULL REFERENCES pa_case(case_id) ON DELETE CASCADE,
  kind         text NOT NULL CHECK (kind IN ('approve','cosign','takeover','fix')),
  assignee_role text NOT NULL,                      -- coordinator, clinician
  assignee     text,
  state        text NOT NULL DEFAULT 'open' CHECK (state IN ('open','done','cancelled')),
  detail       jsonb NOT NULL DEFAULT '{}',
  created_at   timestamptz NOT NULL DEFAULT now(),
  closed_at    timestamptz,
  closed_by    text
);
CREATE INDEX IF NOT EXISTS pa_task_open_idx ON pa_task (kind, created_at) WHERE state = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS pa_task_one_open ON pa_task (case_id, kind) WHERE state = 'open';
ALTER TABLE pa_task DROP CONSTRAINT IF EXISTS pa_task_kind_check;
ALTER TABLE pa_task ADD CONSTRAINT pa_task_kind_check CHECK (kind IN ('approve','cosign','takeover','fix','info'));

-- PA requests received from the EHR (PAS intake). The raw FHIR bundle is the request of record in Snowflake
-- CLINICAL.PA_REQUEST; this row is the operational status the EHR polls (GET /pas/requests/{id}) or is pushed.
CREATE TABLE IF NOT EXISTS pa_request (
  request_id    text PRIMARY KEY,
  order_id      text NOT NULL,
  source        text NOT NULL,                      -- sending system (urn:ehr:...)
  case_id       text,
  status        text NOT NULL DEFAULT 'received',   -- received | in-progress | submitted | pended | info-requested | approved | denied | cancelled | rejected
  status_detail jsonb NOT NULL DEFAULT '{}',        -- auth number, approved period/units, reasons, payer requests
  callback_url  text,
  received_at   timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pa_request_order_idx ON pa_request (order_id, received_at DESC);
CREATE TABLE IF NOT EXISTS pa_status_out (            -- outbox of status updates pushed to the EHR (StatusSink)
  msg_id      bigserial PRIMARY KEY,
  request_id  text NOT NULL,
  payload     jsonb NOT NULL,
  status      text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','SENT','FAILED','SKIPPED')),
  attempts    int NOT NULL DEFAULT 0,
  last_error  text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  sent_at     timestamptz
);
CREATE INDEX IF NOT EXISTS pa_status_out_pending_idx ON pa_status_out (created_at) WHERE status = 'PENDING';

ALTER TABLE pa_review DROP CONSTRAINT IF EXISTS pa_review_action_check;
ALTER TABLE pa_review ADD CONSTRAINT pa_review_action_check
  CHECK (action IN ('approved','sent_back','cancelled','refine','handoff','cosigned','returned'));

-- Push every state change to the UI: pa-hub-api LISTENs on pa_events and fans out over SSE.
CREATE OR REPLACE FUNCTION notify_pa_event() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r jsonb := to_jsonb(NEW);   -- generic: pa_case has no step/state columns
BEGIN
  PERFORM pg_notify('pa_events', json_build_object(
    'table', TG_TABLE_NAME, 'case_id', r->>'case_id',
    'step', r->>'step', 'state', r->>'state', 'status', r->>'status',
    'event_id', r->>'event_id', 'seq', r->>'seq', 'kind', r->>'kind')::text);
  RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS pa_case_notify ON pa_case;
CREATE TRIGGER pa_case_notify AFTER INSERT OR UPDATE ON pa_case FOR EACH ROW EXECUTE FUNCTION notify_pa_event();
DROP TRIGGER IF EXISTS run_step_notify ON run_step;
CREATE TRIGGER run_step_notify AFTER INSERT OR UPDATE ON run_step FOR EACH ROW EXECUTE FUNCTION notify_pa_event();
DROP TRIGGER IF EXISTS pa_event_notify ON pa_event;
CREATE TRIGGER pa_event_notify AFTER INSERT ON pa_event FOR EACH ROW EXECUTE FUNCTION notify_pa_event();
DROP TRIGGER IF EXISTS pa_task_notify ON pa_task;
CREATE TRIGGER pa_task_notify AFTER INSERT OR UPDATE ON pa_task FOR EACH ROW EXECUTE FUNCTION notify_pa_event();

-- App settings editable from the UI (e.g. 'ai_pricing': edition, price per credit, credit rates per model).
CREATE TABLE IF NOT EXISTS pa.app_setting (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- One row per Cortex Agent turn (ai_usage.py): tokens by type, estimated credits, billed credits once reconciled.
CREATE TABLE IF NOT EXISTS pa.ai_usage (
  request_id         text PRIMARY KEY,               -- agent request id (same id in traces and ACCOUNT_USAGE)
  case_id            text,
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
CREATE INDEX IF NOT EXISTS ai_usage_key_idx ON pa.ai_usage (case_id);
CREATE INDEX IF NOT EXISTS ai_usage_started_idx ON pa.ai_usage (started_at);
DROP TRIGGER IF EXISTS ai_usage_notify ON pa.ai_usage;
CREATE TRIGGER ai_usage_notify AFTER INSERT OR UPDATE ON pa.ai_usage FOR EACH ROW EXECUTE FUNCTION notify_pa_event();

-- Reset: clear all runtime state (LangGraph checkpoint tables are truncated by reset.sh if present).
CREATE OR REPLACE FUNCTION pa.reset_demo() RETURNS void LANGUAGE plpgsql SET search_path = pa AS $$
BEGIN
  TRUNCATE pa.pa_event, pa.pa_task, pa.pa_review, pa.pa_outbox, pa.pa_inbox, pa.run_step, pa.pa_case,
           pa.pa_request, pa.pa_status_out, pa.ai_usage RESTART IDENTITY CASCADE;
END $$;

CREATE OR REPLACE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.updated_at := now(); RETURN NEW; END $$;
DROP TRIGGER IF EXISTS pa_case_touch ON pa_case;
CREATE TRIGGER pa_case_touch BEFORE UPDATE ON pa_case FOR EACH ROW EXECUTE FUNCTION touch_updated_at();
