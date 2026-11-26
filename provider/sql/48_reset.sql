-- Event mirror (analytics/audit only; Postgres pa.pa_event is the source of truth) and RESET_DEMO.
-- RESET_DEMO clears runtime state, DEMO-* rows and the answer overlay. Seeds (42_, 43_) are never edited at runtime;
-- deploy/reset.sh still re-runs them as a belt-and-braces restore.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.WORKFLOW;

CREATE TABLE IF NOT EXISTS PA_EVENT (
  EVENT_ID NUMBER, CASE_ID STRING, TS TIMESTAMP_TZ, SEQ NUMBER, STAGE STRING, NODE STRING, VIA_EDGE STRING,
  KIND STRING, ACTOR STRING, AGENT_FQN STRING, AGENT_VERSION STRING, TOOL STRING, DURATION_MS NUMBER,
  SUMMARY STRING, WHY STRING, CITATIONS VARIANT, CONTEXT VARIANT, PAYLOAD_REF STRING, PAYLOAD_HASH STRING,
  RUN_REF STRING, TOKENS NUMBER, CREDITS_EST FLOAT, DEMO_BATCH STRING
) COMMENT = 'Mirror of Postgres pa.pa_event for analytics/audit. Not read by the app.';

-- Full (PHI-bearing) payloads; pa_event.payload_ref points here. Readable only via PA_TECH_VIEWER.
CREATE TABLE IF NOT EXISTS PA_EVENT_PAYLOAD (
  PAYLOAD_REF STRING PRIMARY KEY, CASE_ID STRING, CREATED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP(),
  PAYLOAD VARIANT, PAYLOAD_HASH STRING
);

-- PA_TECH_VIEWER is created in 00_setup (needs account-level CREATE ROLE).
GRANT SELECT ON TABLE PA_EVENT_PAYLOAD TO ROLE PA_TECH_VIEWER;

GRANT SELECT, INSERT ON TABLE PA_EVENT TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT, INSERT ON TABLE PA_EVENT_PAYLOAD TO ROLE <% PA_APP_ROLE %>;

CREATE OR REPLACE PROCEDURE RESET_DEMO()
RETURNS VARIANT
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
DECLARE
  n_demo_orders INTEGER DEFAULT 0;
BEGIN
  SELECT COUNT(*) INTO :n_demo_orders FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST WHERE ORDER_ID LIKE 'DEMO-%';

  -- runtime state (mirrors + triage)
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.PA_EVENT;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.PA_EVENT_PAYLOAD;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.RUN_STEP;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.PA_OUTBOX;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.PA_CASE;
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.WORKFLOW.TRIAGE_DECISION;

  -- synthetic demo-mode orders
  DELETE FROM <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE WHERE ORDER_ID LIKE 'DEMO-%';
  DELETE FROM <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID LIKE 'DEMO-%';
  -- documents a person attached in the hub (any order, templates included): bursts clone templates, so a manual test
  -- left on a template would change every later run (e.g. ORD-90002 would never need its outside reports)
  DELETE FROM <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT WHERE SOURCE = 'Chart folder (attached in PA hub)';
  DELETE FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST WHERE ORDER_ID LIKE 'DEMO-%';
  DELETE FROM <% PA_DB %>.CLINICAL.CLINICAL_NOTE WHERE NOTE_ID LIKE 'N-H%';   -- held notes filed during a demo
  -- runtime answers (agents/clinicians) live only in the overlay; seeded responses are never edited
  TRUNCATE TABLE IF EXISTS <% PA_DB %>.CLINICAL.ANSWER_OVERLAY;

  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'demo_orders_removed', :n_demo_orders, 'at', CURRENT_TIMESTAMP());
END;
$$;

GRANT USAGE ON PROCEDURE RESET_DEMO() TO ROLE <% PA_ADMIN_ROLE %>;

-- Demo mode: clone a seeded order (and its seed answers + attachments) under a new DEMO-#### id.
-- Owner's rights, so the app role needs no INSERT on the clinical tables. Only DEMO-* targets are allowed.
CREATE OR REPLACE PROCEDURE CLONE_DEMO_ORDER(P_SRC STRING, P_NEW STRING)
RETURNS VARIANT
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
BEGIN
  IF (NOT STARTSWITH(:P_NEW, 'DEMO-')) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'target id must start with DEMO-');
  END IF;
  DELETE FROM <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE WHERE ORDER_ID = :P_NEW;
  DELETE FROM <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = :P_NEW;
  DELETE FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST WHERE ORDER_ID = :P_NEW;
  -- (bind variables are not allowed inside SELECT * REPLACE, so copy via temp tables)
  CREATE OR REPLACE TEMPORARY TABLE T_ORD AS SELECT * FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST WHERE ORDER_ID = :P_SRC;
  UPDATE T_ORD SET ORDER_ID = :P_NEW, ORDERED_AT = CURRENT_TIMESTAMP()::TIMESTAMP_NTZ, SIGNED_AT = CURRENT_TIMESTAMP()::TIMESTAMP_NTZ;
  INSERT INTO <% PA_DB %>.CLINICAL.ORDER_REQUEST SELECT * FROM T_ORD;
  CREATE OR REPLACE TEMPORARY TABLE T_QR AS SELECT * FROM <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE WHERE ORDER_ID = :P_SRC;
  UPDATE T_QR SET ORDER_ID = :P_NEW;
  INSERT INTO <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE SELECT * FROM T_QR;
  CREATE OR REPLACE TEMPORARY TABLE T_DOC AS SELECT * FROM <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = :P_SRC;
  UPDATE T_DOC SET ORDER_ID = :P_NEW;
  INSERT INTO <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT SELECT * FROM T_DOC;
  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'order_id', :P_NEW, 'from', :P_SRC);
END;
$$;
GRANT USAGE ON PROCEDURE CLONE_DEMO_ORDER(STRING, STRING) TO ROLE <% PA_APP_ROLE %>;

-- Burst: clone many templates in one call, set-based: one guard query + 3 INSERTs (no temp table, no DELETEs:
-- demo._next_n hands out fresh DEMO ids, so the targets never exist; the guard refuses if one does).
-- P_PAIRS = [["ORD-95002","DEMO-0001"], ...]; targets must start with DEMO-.
CREATE OR REPLACE PROCEDURE CLONE_DEMO_ORDERS(P_PAIRS ARRAY)
RETURNS VARIANT
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
DECLARE
  n NUMBER;
  taken NUMBER;
BEGIN
  SELECT COUNT(*) INTO :taken FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST
    WHERE ORDER_ID IN (SELECT VALUE[1]::STRING FROM TABLE(FLATTEN(INPUT => :P_PAIRS)));
  IF (taken > 0) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'target DEMO id already exists');
  END IF;
  INSERT INTO <% PA_DB %>.CLINICAL.ORDER_REQUEST
    SELECT o.* REPLACE (m.NEW AS ORDER_ID, CURRENT_TIMESTAMP()::TIMESTAMP_NTZ AS ORDERED_AT, CURRENT_TIMESTAMP()::TIMESTAMP_NTZ AS SIGNED_AT)
    FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST o
    JOIN (SELECT VALUE[0]::STRING SRC, VALUE[1]::STRING NEW FROM TABLE(FLATTEN(INPUT => :P_PAIRS))
          WHERE STARTSWITH(VALUE[1]::STRING, 'DEMO-')) m ON o.ORDER_ID = m.SRC;
  n := SQLROWCOUNT;
  INSERT INTO <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE
    SELECT r.* REPLACE (m.NEW AS ORDER_ID) FROM <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE r
    JOIN (SELECT VALUE[0]::STRING SRC, VALUE[1]::STRING NEW FROM TABLE(FLATTEN(INPUT => :P_PAIRS))
          WHERE STARTSWITH(VALUE[1]::STRING, 'DEMO-')) m ON r.ORDER_ID = m.SRC;
  INSERT INTO <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT
    SELECT d.* REPLACE (m.NEW AS ORDER_ID) FROM <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT d
    JOIN (SELECT VALUE[0]::STRING SRC, VALUE[1]::STRING NEW FROM TABLE(FLATTEN(INPUT => :P_PAIRS))
          WHERE STARTSWITH(VALUE[1]::STRING, 'DEMO-')) m ON d.ORDER_ID = m.SRC;
  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'orders', :n);
END;
$$;
GRANT USAGE ON PROCEDURE CLONE_DEMO_ORDERS(ARRAY) TO ROLE <% PA_APP_ROLE %>;

-- Demo scenario 8: an outside lab "sends" a report that was missing from the chart. Only the held documents
-- below (staged by generate_chart_docs.py HELD, never in the seed manifest) can be attached, only to a DEMO-*
-- order for the same patient. Owner's rights like CLONE_DEMO_ORDER; RESET_DEMO already deletes DEMO-* rows.
CREATE OR REPLACE PROCEDURE ATTACH_DEMO_DOCUMENT(P_ORDER STRING, P_PATH STRING)
RETURNS VARIANT
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
DECLARE
  n NUMBER;
BEGIN
  IF (NOT STARTSWITH(:P_ORDER, 'DEMO-')) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'order id must start with DEMO-');
  END IF;
  DELETE FROM <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = :P_ORDER AND RELATIVE_PATH = :P_PATH;
  INSERT INTO <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT (ORDER_ID, MRN, RELATIVE_PATH, DOC_TYPE, DOC_DATE, SOURCE, AUTHOR, TITLE)
  SELECT :P_ORDER, h.MRN, h.RELATIVE_PATH, h.DOC_TYPE, h.DOC_DATE::DATE, h.SOURCE, h.AUTHOR, h.TITLE
  FROM (SELECT * FROM VALUES
    ('LH-0048214','LH-0048214/2026-09-03_surgical_pathology.pdf','Pathology report','2026-09-03',
     'Riverbend Pathology Associates (outside lab)','Anita Desai, MD - Anatomic Pathology','Surgical Pathology Report - Lung Biopsy'),
    ('LH-0048214','LH-0048214/2026-09-05_pdl1_22c3_report.pdf','Biomarker report','2026-09-05',
     'Riverbend Pathology Associates (outside lab)','Anita Desai, MD - Anatomic Pathology','PD-L1 IHC 22C3 pharmDx Report')
    AS t(MRN, RELATIVE_PATH, DOC_TYPE, DOC_DATE, SOURCE, AUTHOR, TITLE)) h
  JOIN <% PA_DB %>.CLINICAL.ORDER_REQUEST o ON o.ORDER_ID = :P_ORDER AND o.MRN = h.MRN
  WHERE h.RELATIVE_PATH = :P_PATH;
  n := SQLROWCOUNT;
  IF (n = 0) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'not a held document for this order''s patient');
  END IF;
  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'order_id', :P_ORDER, 'path', :P_PATH);
END;
$$;
GRANT USAGE ON PROCEDURE ATTACH_DEMO_DOCUMENT(STRING, STRING) TO ROLE <% PA_APP_ROLE %>;

-- Demo: the coordinator files a note that was not in the chart when the order was signed (a telephone nursing
-- intake for the grey-zone echo). Only the held notes below, only for a DEMO-* order of the same patient.
CREATE OR REPLACE PROCEDURE FILE_DEMO_NOTE(P_ORDER STRING, P_NOTE STRING)
RETURNS VARIANT
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
DECLARE
  n NUMBER;
BEGIN
  IF (NOT STARTSWITH(:P_ORDER, 'DEMO-')) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'order id must start with DEMO-');
  END IF;
  DELETE FROM <% PA_DB %>.CLINICAL.CLINICAL_NOTE WHERE NOTE_ID = :P_NOTE;
  INSERT INTO <% PA_DB %>.CLINICAL.CLINICAL_NOTE (NOTE_ID, MRN, CLINICIAN_ID, NOTE_DATE, NOTE_TYPE, CPT_CONTEXT, NOTE_TEXT)
  SELECT h.NOTE_ID, h.MRN, h.CLINICIAN_ID, CURRENT_DATE(), h.NOTE_TYPE, h.CPT, h.NOTE_TEXT
  FROM (SELECT * FROM VALUES
    ('N-H0105','LH-0048239','C05','Nursing intake','93306',
     'Pre-operative nursing intake, in clinic. Patient reports new exertional dyspnea climbing one flight of stairs over the past 2 months (NYHA class II) and evening ankle swelling. Exam: bilateral 1+ pitting ankle edema; grade 2/6 systolic murmur, louder than the 2019 description. Assessment by Dr. R. Kim: symptoms suggestive of heart failure and suspected valvular heart disease; transthoracic echocardiogram indicated before elective hernia repair.')
    AS t(NOTE_ID, MRN, CLINICIAN_ID, NOTE_TYPE, CPT, NOTE_TEXT)) h
  JOIN <% PA_DB %>.CLINICAL.ORDER_REQUEST o ON o.ORDER_ID = :P_ORDER AND o.MRN = h.MRN
  WHERE h.NOTE_ID = :P_NOTE;
  n := SQLROWCOUNT;
  IF (n = 0) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'not a held note for this order''s patient');
  END IF;
  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'order_id', :P_ORDER, 'note_id', :P_NOTE);
END;
$$;
GRANT USAGE ON PROCEDURE FILE_DEMO_NOTE(STRING, STRING) TO ROLE <% PA_APP_ROLE %>;

-- Interactive lane: attach a file that is already in the patient's chart folder (@CHART_DOCS/<MRN>/...) to the order.
-- Owner's rights; the app role keeps SELECT-only on DOCUMENT_ATTACHMENT. Refuses paths outside the order's MRN folder
-- and files that are not on the stage. Idempotent.
CREATE OR REPLACE PROCEDURE ATTACH_CHART_DOCUMENT(P_ORDER STRING, P_PATH STRING, P_DOC_TYPE STRING, P_TITLE STRING,
                                                  P_DOC_DATE STRING, P_BY STRING)
RETURNS VARIANT
LANGUAGE SQL
EXECUTE AS OWNER
AS
$$
DECLARE
  mrn STRING;
  n NUMBER;
BEGIN
  SELECT MAX(MRN) INTO :mrn FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST WHERE ORDER_ID = :P_ORDER;
  IF (mrn IS NULL) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'unknown order');
  END IF;
  IF (NOT STARTSWITH(:P_PATH, :mrn || '/') OR CONTAINS(:P_PATH, '..')) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'file is not in this patient''s chart folder');
  END IF;
  SELECT COUNT(*) INTO :n FROM DIRECTORY(@<% PA_DB %>.CLINICAL.CHART_DOCS) WHERE RELATIVE_PATH = :P_PATH;
  IF (n = 0) THEN
    RETURN OBJECT_CONSTRUCT('ok', FALSE, 'error', 'file not found in the chart folder');
  END IF;
  DELETE FROM <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = :P_ORDER AND RELATIVE_PATH = :P_PATH;
  INSERT INTO <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT (ORDER_ID, MRN, RELATIVE_PATH, DOC_TYPE, DOC_DATE, SOURCE, AUTHOR, TITLE)
  SELECT :P_ORDER, :mrn, :P_PATH, :P_DOC_TYPE, TRY_TO_DATE(:P_DOC_DATE), 'Chart folder (attached in PA hub)', :P_BY, :P_TITLE;
  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'order_id', :P_ORDER, 'path', :P_PATH);
END;
$$;
GRANT USAGE ON PROCEDURE ATTACH_CHART_DOCUMENT(STRING, STRING, STRING, STRING, STRING, STRING) TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON PROCEDURE RESET_DEMO() TO ROLE <% PA_APP_ROLE %>;
