-- Payer UM hub (controller architecture, mirrors the provider hub). Replaces PA_UM_ORCHESTRATOR (Cortex Workflow).
-- Postgres um.* holds operational state; this file creates the Snowflake side: audit ledger, event mirrors,
-- triage/determination records, versioned UM config, the deterministic criteria score and the criteria agent.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;

-- Rename (2026-11): the prior-auth request was keyed CLAIM_ID and its documents lived in @CLAIM_DOCS. Migrates in
-- place (a no-op once applied); ledger RECORD strings and hashes are untouched, so the chain still verifies.
EXECUTE IMMEDIATE $$
DECLARE
  c CURSOR FOR SELECT TABLE_SCHEMA, TABLE_NAME FROM <% PA_DB %>.INFORMATION_SCHEMA.COLUMNS
               WHERE COLUMN_NAME = 'CLAIM_ID' AND TABLE_SCHEMA IN ('AUDIT', 'WORKFLOW')
                 AND TABLE_NAME IN ('EVENT_LEDGER', 'UM_EVENT', 'UM_EVENT_PAYLOAD', 'PAS_INBOUND', 'TRIAGE_DECISION', 'DETERMINATION');
  n INTEGER DEFAULT 0;
BEGIN
  FOR r IN c DO
    EXECUTE IMMEDIATE 'ALTER TABLE <% PA_DB %>.' || r.TABLE_SCHEMA || '.' || r.TABLE_NAME || ' RENAME COLUMN CLAIM_ID TO AUTH_ID';
  END FOR;
  SELECT COUNT(*) INTO :n FROM <% PA_DB %>.INFORMATION_SCHEMA.STAGES WHERE STAGE_SCHEMA = 'WORKFLOW' AND STAGE_NAME = 'AUTH_DOCS';
  IF (n = 0) THEN
    ALTER STAGE IF EXISTS <% PA_DB %>.WORKFLOW.CLAIM_DOCS RENAME TO <% PA_DB %>.WORKFLOW.AUTH_DOCS;
  END IF;
  RETURN 'ok';
END;
$$;
CREATE STAGE IF NOT EXISTS <% PA_DB %>.WORKFLOW.AUTH_DOCS DIRECTORY = (ENABLE = TRUE) ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')
  COMMENT = 'Documents a provider embeds in a PAS auth request (saved by pas-gateway on receipt)';

-- ---------------------------------------------------------------- audit ledger (append-only, hash-chained)
CREATE SCHEMA IF NOT EXISTS <% PA_DB %>.AUDIT COMMENT = 'Append-only audit trail of UM auth request events';
CREATE TABLE IF NOT EXISTS <% PA_DB %>.AUDIT.EVENT_LEDGER (
  AUTH_ID STRING NOT NULL, SEQ NUMBER NOT NULL, TS TIMESTAMP_TZ NOT NULL,
  EVENT_HASH STRING NOT NULL, PREV_HASH STRING NOT NULL, RECORD STRING NOT NULL,
  PAYLOAD_HASH STRING, PAYLOAD_JSON STRING,
  WRITTEN_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP()
) COMMENT = 'Append-only. EVENT_HASH = SHA-256(RECORD); RECORD.prev_hash chains events per auth request (genesis = 64 zeros).';
CREATE OR REPLACE SECURE VIEW <% PA_DB %>.AUDIT.V_LEDGER_BREAKS AS
SELECT AUTH_ID, SEQ, TS,
       SHA2(RECORD, 256) <> EVENT_HASH                                             AS HASH_MISMATCH,
       PARSE_JSON(RECORD):prev_hash::STRING <> PREV_HASH                            AS RECORD_LINK_MISMATCH,
       PREV_HASH <> COALESCE(LAG(EVENT_HASH) OVER (PARTITION BY AUTH_ID ORDER BY SEQ), REPEAT('0', 64)) AS CHAIN_BREAK
FROM <% PA_DB %>.AUDIT.EVENT_LEDGER
QUALIFY HASH_MISMATCH OR RECORD_LINK_MISMATCH OR CHAIN_BREAK;
GRANT USAGE ON SCHEMA <% PA_DB %>.AUDIT TO ROLE <% PA_APP_ROLE %>;
GRANT INSERT, SELECT ON TABLE <% PA_DB %>.AUDIT.EVENT_LEDGER TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW <% PA_DB %>.AUDIT.V_LEDGER_BREAKS TO ROLE <% PA_APP_ROLE %>;

-- ---------------------------------------------------------------- event mirror + payloads (analytics)
USE SCHEMA <% PA_DB %>.WORKFLOW;
CREATE TABLE IF NOT EXISTS UM_EVENT (
  EVENT_ID NUMBER, AUTH_ID STRING, TS TIMESTAMP_TZ, SEQ NUMBER, STAGE STRING, NODE STRING, VIA_EDGE STRING,
  KIND STRING, ACTOR STRING, AGENT_FQN STRING, AGENT_VERSION STRING, TOOL STRING, DURATION_MS NUMBER,
  SUMMARY STRING, WHY STRING, CITATIONS VARIANT, PAYLOAD_REF STRING, PAYLOAD_HASH STRING, RUN_REF STRING,
  TOKENS NUMBER, CREDITS_EST NUMBER(10,5)) COMMENT = 'Mirror of um.event (PHI-masked text)';
CREATE TABLE IF NOT EXISTS UM_EVENT_PAYLOAD (
  PAYLOAD_REF STRING, AUTH_ID STRING, PAYLOAD VARIANT, PAYLOAD_HASH STRING,
  WRITTEN_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP()) COMMENT = 'Full step payloads (PHI-bearing)';
-- Request of record: every PAS bundle received, as received (documents by stage reference).
CREATE TABLE IF NOT EXISTS PAS_INBOUND (
  AUTH_ID STRING, PROVIDER_CASE STRING, SUBMISSION_SEQ NUMBER, BUNDLE VARIANT, BUNDLE_SHA256 STRING,
  RECEIVED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP());
CREATE TABLE IF NOT EXISTS TRIAGE_DECISION (
  AUTH_ID STRING, SUBMISSION_SEQ NUMBER, PATH STRING, PROBS VARIANT, GATE_CHECKS VARIANT, LANE STRING,
  LATENCY_MS NUMBER, CONFIG_VERSION STRING, DECIDED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP());
CREATE TABLE IF NOT EXISTS DETERMINATION (
  AUTH_ID STRING, PROVIDER_CASE STRING, SUBMISSION_SEQ NUMBER, OUTCOME STRING, REVIEW_ACTION STRING,
  AUTH_NUMBER STRING, APPROVED_UNITS NUMBER, APPROVED_PERIOD VARIANT, REASON_CODE STRING, RATIONALE STRING,
  CITATIONS VARIANT, REQUESTED VARIANT, LANE STRING, DECIDED_BY STRING, REVIEWER_ROLE STRING, GATE_CHECKS VARIANT,
  NOTICE VARIANT, SLA_DUE_AT TIMESTAMP_TZ, DECIDED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP())
  COMMENT = 'Every determination sent, with the gate checks that allowed it';
-- Demo PAS bundles for the payer's standalone burst (captured from real provider submissions; documents in
-- @AUTH_DOCS/_demo/<cpt>/). Never reset.
CREATE TABLE IF NOT EXISTS DEMO_FIXTURE (CPT STRING, LABEL STRING, BUNDLE VARIANT, CAPTURED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP());
UPDATE DEMO_FIXTURE SET BUNDLE = PARSE_JSON(REPLACE(TO_JSON(BUNDLE), 'WORKFLOW.CLAIM_DOCS/', 'WORKFLOW.AUTH_DOCS/'))
  WHERE CONTAINS(TO_JSON(BUNDLE), 'WORKFLOW.CLAIM_DOCS/');
GRANT SELECT ON TABLE DEMO_FIXTURE TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT, INSERT ON TABLE UM_EVENT TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT, INSERT ON TABLE UM_EVENT_PAYLOAD TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON TABLE PAS_INBOUND TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON TABLE TRIAGE_DECISION TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON TABLE DETERMINATION TO ROLE <% PA_APP_ROLE %>;
GRANT READ, WRITE ON STAGE AUTH_DOCS TO ROLE <% PA_APP_ROLE %>;

-- Writes to the records of request / routing / determination go through owner's-rights procedures (the app role
-- has no direct DML on them).
CREATE OR REPLACE PROCEDURE RECORD_INBOUND(P_AUTH STRING, P_CASE STRING, P_SEQ NUMBER, P_BUNDLE VARIANT, P_SHA STRING)
RETURNS BOOLEAN LANGUAGE SQL EXECUTE AS OWNER AS
$$
BEGIN
  INSERT INTO PAS_INBOUND (AUTH_ID, PROVIDER_CASE, SUBMISSION_SEQ, BUNDLE, BUNDLE_SHA256)
    SELECT :P_AUTH, :P_CASE, :P_SEQ, :P_BUNDLE, :P_SHA;
  RETURN TRUE;
END;
$$;
CREATE OR REPLACE PROCEDURE RECORD_TRIAGE(P_AUTH STRING, P_SEQ NUMBER, P_PATH STRING, P_PROBS VARIANT, P_CHECKS VARIANT,
                                          P_LANE STRING, P_MS NUMBER, P_CFG STRING)
RETURNS BOOLEAN LANGUAGE SQL EXECUTE AS OWNER AS
$$
BEGIN
  INSERT INTO TRIAGE_DECISION (AUTH_ID, SUBMISSION_SEQ, PATH, PROBS, GATE_CHECKS, LANE, LATENCY_MS, CONFIG_VERSION)
    SELECT :P_AUTH, :P_SEQ, :P_PATH, :P_PROBS, :P_CHECKS, :P_LANE, :P_MS, :P_CFG;
  RETURN TRUE;
END;
$$;
CREATE OR REPLACE PROCEDURE RECORD_DETERMINATION(P VARIANT)
RETURNS BOOLEAN LANGUAGE SQL EXECUTE AS OWNER AS
$$
BEGIN
  INSERT INTO DETERMINATION (AUTH_ID, PROVIDER_CASE, SUBMISSION_SEQ, OUTCOME, REVIEW_ACTION, AUTH_NUMBER, APPROVED_UNITS,
                             APPROVED_PERIOD, REASON_CODE, RATIONALE, CITATIONS, REQUESTED, LANE, DECIDED_BY, REVIEWER_ROLE,
                             GATE_CHECKS, NOTICE, SLA_DUE_AT)
    SELECT :P:auth_id::STRING, :P:provider_case::STRING, :P:submission_seq::NUMBER, :P:outcome::STRING,
           :P:review_action::STRING, :P:auth_number::STRING, :P:approved_units::NUMBER, :P:approved_period,
           :P:reason_code::STRING, :P:rationale::STRING, :P:citations, :P:requested, :P:lane::STRING,
           :P:decided_by::STRING, :P:reviewer_role::STRING, :P:gate_checks, :P:notice, :P:sla_due_at::TIMESTAMP_TZ;
  RETURN TRUE;
END;
$$;
GRANT USAGE ON PROCEDURE RECORD_INBOUND(STRING, STRING, NUMBER, VARIANT, STRING) TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON PROCEDURE RECORD_TRIAGE(STRING, NUMBER, STRING, VARIANT, VARIANT, STRING, NUMBER, STRING) TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON PROCEDURE RECORD_DETERMINATION(VARIANT) TO ROLE <% PA_APP_ROLE %>;

-- Demo reset: runtime records only. AUDIT.EVENT_LEDGER and reference data are never touched.
CREATE OR REPLACE PROCEDURE RESET_DEMO()
RETURNS VARIANT LANGUAGE SQL EXECUTE AS OWNER AS
$$
DECLARE
  n INTEGER DEFAULT 0;
BEGIN
  SELECT COUNT(DISTINCT AUTH_ID) INTO :n FROM <% PA_DB %>.WORKFLOW.PAS_INBOUND;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.PAS_INBOUND;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.TRIAGE_DECISION;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.DETERMINATION;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.UM_EVENT;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.UM_EVENT_PAYLOAD;
  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'auth_requests_removed', :n, 'at', CURRENT_TIMESTAMP());
END;
$$;
GRANT USAGE ON PROCEDURE RESET_DEMO() TO ROLE <% PA_APP_ROLE %>;


-- ---------------------------------------------------------------- versioned UM configuration
USE SCHEMA <% PA_DB %>.AI;
CREATE TABLE IF NOT EXISTS UM_CONFIG (KEY STRING, VALUE VARIANT, VERSION STRING, NOTE STRING,
                                      UPDATED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP());
MERGE INTO UM_CONFIG t USING (SELECT K AS KEY, PARSE_JSON(V) AS VALUE, VER AS VERSION, N AS NOTE FROM (VALUES
  ('auto_threshold',            '0.50',    'um-cfg-1', 'snowflake-decision p(auto) confirming threshold'),
  ('min_criterion_confidence',  '0.70',    'um-cfg-1', 'criteria agent confidence a met verdict needs'),
  ('sla_hours_standard',        '168',     'um-cfg-1', 'CMS-0057-F standard: 7 calendar days'),
  ('sla_hours_expedited',       '72',      'um-cfg-1', 'CMS-0057-F expedited: 72 hours'),
  ('gold_card_exempt',          'true',    'um-cfg-1', 'gold-card providers skip criteria review when edits are clean'),
  ('max_rfi_rounds',            '2',       'um-cfg-1', 'requests for information per auth request before physician review'),
  ('rubric_version',            '"um-r1"', 'um-cfg-1', 'criteria agent rubric'),
  ('policy_review_level',       '{"ONC-19":"md","REH-03":"nurse"}', 'um-cfg-1',
   'minimum review level by policy (specialty drugs: physician; therapy episodes: nurse)')
  ) AS v (K, V, VER, N)) s
ON t.KEY = s.KEY
WHEN MATCHED AND t.VERSION <> s.VERSION THEN UPDATE SET VALUE = s.VALUE, VERSION = s.VERSION, NOTE = s.NOTE, UPDATED_AT = CURRENT_TIMESTAMP()
WHEN NOT MATCHED THEN INSERT (KEY, VALUE, VERSION, NOTE) VALUES (s.KEY, s.VALUE, s.VERSION, s.NOTE);
GRANT SELECT ON TABLE UM_CONFIG TO ROLE <% PA_APP_ROLE %>;

-- Deterministic criteria score: the agent grades each criterion; SQL decides what counts as met.
-- met = verdict 'met' AND a citation into the submission AND confidence >= threshold.
CREATE OR REPLACE FUNCTION UM_CRITERIA_SCORE(VERDICTS ARRAY, POLICY_CRITERIA ARRAY, MIN_CONF FLOAT)
RETURNS OBJECT LANGUAGE SQL AS
$$
  SELECT OBJECT_CONSTRUCT(
    'total',      ARRAY_SIZE(POLICY_CRITERIA),
    'graded',     (SELECT COUNT(*) FROM TABLE(FLATTEN(INPUT => VERDICTS))),
    'met',        (SELECT COUNT(*) FROM TABLE(FLATTEN(INPUT => VERDICTS)) v
                    WHERE v.value:status::STRING = 'met' AND NULLIF(v.value:citation::STRING, '') IS NOT NULL
                      AND COALESCE(v.value:confidence::FLOAT, 0) >= MIN_CONF),
    'not_met',    (SELECT COUNT(*) FROM TABLE(FLATTEN(INPUT => VERDICTS)) v WHERE v.value:status::STRING = 'not_met'),
    'unclear',    (SELECT COUNT(*) FROM TABLE(FLATTEN(INPUT => VERDICTS)) v
                    WHERE v.value:status::STRING NOT IN ('met', 'not_met')
                       OR (v.value:status::STRING = 'met' AND (NULLIF(v.value:citation::STRING, '') IS NULL
                           OR COALESCE(v.value:confidence::FLOAT, 0) < MIN_CONF))),
    'ungraded',   (SELECT ARRAY_AGG(p.value:id::STRING) FROM TABLE(FLATTEN(INPUT => POLICY_CRITERIA)) p
                    WHERE p.value:id::STRING NOT IN (SELECT v.value:id::STRING FROM TABLE(FLATTEN(INPUT => VERDICTS)) v)))
$$;
GRANT USAGE ON FUNCTION UM_CRITERIA_SCORE(ARRAY, ARRAY, FLOAT) TO ROLE <% PA_APP_ROLE %>;

-- Specialist: per-criterion verdicts strictly from what the provider submitted. Never decides the case.
CREATE OR REPLACE AGENT PA_UM_CRITERIA_AGENT
  COMMENT = 'Specialist: grades each medical-policy criterion against the submitted evidence, with citations'
  PROFILE = '{"display_name":"UM Criteria Reviewer","color":"blue"}'
  FROM SPECIFICATION
$$
models:
  orchestration: <% LLM_MODEL %>
orchestration:
  budget:
    seconds: 120
    tokens: 50000
instructions:
  orchestration: "You review a prior-authorization request for a health plan. Look up the policy text with policy_search (filter on POLICY_ID). Judge only from the SUBMITTED EVIDENCE in the request; never assume facts that are not there."
  response: "Return only JSON: {criteria:[{id, status: met|not_met|unclear, citation, quote, confidence, why}], summary}. citation = the evidence ref exactly as given in the request (e.g. 'qr:q3' or 'doc:doc-2'); null when nothing supports the criterion. quote = the words from that evidence that support or contradict it. confidence 0..1. Use not_met only when the evidence affirmatively shows the criterion is not satisfied; use unclear when evidence is missing or ambiguous. summary = one sentence for a UM nurse. Do not recommend approval or denial."
tools:
  - tool_spec:
      type: cortex_search
      name: policy_search
      description: "Medical policy text by POLICY_ID and CPT."
tool_resources:
  policy_search:
    search_service: <% PA_DB %>.AI.POLICY_SEARCH
    id_column: POLICY_ID
    title_column: TITLE
    max_results: 2
$$;
GRANT USAGE ON AGENT PA_UM_CRITERIA_AGENT TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON AGENT PA_UM_REVIEWER_AGENT TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON CORTEX SEARCH SERVICE POLICY_SEARCH TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON ALL TABLES IN SCHEMA <% PA_DB %>.UM TO ROLE <% PA_APP_ROLE %>;
