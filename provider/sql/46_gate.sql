-- Deterministic release gate. The critic LLM judges whether cited evidence supports each criterion;
-- structural completeness (required items answered + cited, required attachments on file) is computed
-- here from the questionnaire, never by the LLM. Runs after 42_order_model (QUESTIONNAIRE, DOCUMENT_ATTACHMENT).
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;

-- Runtime answers (agents, clinicians) never edit the seeded QUESTIONNAIRE_RESPONSE rows; they go here.
-- Effective answer = latest overlay row, else the seed. RESET_DEMO truncates the overlay.
USE SCHEMA <% PA_DB %>.CLINICAL;
CREATE TABLE IF NOT EXISTS ANSWER_OVERLAY (
  ORDER_ID STRING, ITEM_ID STRING, ANSWER VARIANT, SOURCE_DOC STRING, SOURCE_SPAN STRING,
  ANSWERED_BY STRING, CASE_ID STRING, ANSWERED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP()
);
-- ORIGIN: DTR information-origin for EHR answers (auto | override | manual); 'agent' or 'staff' for hub answers.
ALTER TABLE QUESTIONNAIRE_RESPONSE ADD COLUMN IF NOT EXISTS ORIGIN STRING;
CREATE OR REPLACE VIEW V_EFFECTIVE_RESPONSE AS
SELECT ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY, ORIGIN
FROM (
  SELECT ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY,
         IFF(ANSWERED_BY ILIKE '%AGENT%' OR ANSWERED_BY ILIKE 'coco%', 'agent', 'staff') AS ORIGIN, ANSWERED_AT AS AT, 1 AS PRI
  FROM ANSWER_OVERLAY
  UNION ALL
  SELECT ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY,
         COALESCE(ORIGIN, IFF(ANSWERED_BY = 'CQL', 'auto', 'manual')), NULL, 2 FROM QUESTIONNAIRE_RESPONSE
)
QUALIFY ROW_NUMBER() OVER (PARTITION BY ORDER_ID, ITEM_ID ORDER BY PRI, AT DESC NULLS LAST) = 1;
GRANT SELECT, INSERT ON TABLE ANSWER_OVERLAY TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW V_EFFECTIVE_RESPONSE TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW V_EFFECTIVE_RESPONSE TO ROLE PA_AGENT_RUNNER;

USE SCHEMA <% PA_DB %>.AI;

CREATE OR REPLACE VIEW V_PACKET_COMPLETENESS AS
WITH items AS (
  SELECT o.ORDER_ID, q.ITEM_ID, q.ITEM_TYPE, q.CRITERION_ID,
         r.ITEM_ID IS NOT NULL AS answered,
         -- a citation counts only if it resolves: a chart note for THIS patient or an attachment on THIS order
         IFF(n.NOTE_ID IS NOT NULL OR d.RELATIVE_PATH IS NOT NULL, r.SOURCE_DOC, NULL) AS source_doc,
         d.RELATIVE_PATH IS NOT NULL AS doc_on_file
  FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST o
  JOIN <% PA_DB %>.CLINICAL.QUESTIONNAIRE q
    ON q.POLICY_ID = o.CRD_RESULT:questionnaire::STRING AND q.REQUIRED
  LEFT JOIN <% PA_DB %>.CLINICAL.V_EFFECTIVE_RESPONSE r
    ON r.ORDER_ID = o.ORDER_ID AND r.ITEM_ID = q.ITEM_ID
  LEFT JOIN <% PA_DB %>.CLINICAL.CLINICAL_NOTE n
    ON n.NOTE_ID = r.SOURCE_DOC AND n.MRN = o.MRN
  LEFT JOIN <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT d
    ON d.ORDER_ID = o.ORDER_ID AND d.RELATIVE_PATH = r.SOURCE_DOC
)
SELECT ORDER_ID,
       COUNT(*) AS required_total,
       ARRAY_AGG(IFF(NOT answered AND ITEM_TYPE <> 'attachment', ITEM_ID, NULL)) AS required_unanswered,
       ARRAY_AGG(IFF(answered AND source_doc IS NULL AND ITEM_TYPE <> 'attachment', ITEM_ID, NULL)) AS required_uncited,
       ARRAY_AGG(IFF(ITEM_TYPE = 'attachment' AND NOT doc_on_file, ITEM_ID, NULL)) AS attachments_missing
FROM items
GROUP BY ORDER_ID;

-- Pure merge: critic verdicts + deterministic completeness -> final readiness/blocking.
CREATE OR REPLACE FUNCTION PA_GATE(critic_json VARIANT, completeness VARIANT)
RETURNS VARIANT
COMMENT = 'PA_READINESS over the critic criteria with missing_attachments replaced by the deterministic list; blocking if any required item is unanswered/uncited, an attachment is missing, or a payer check hard-fails. Pass a row of AI.V_GATE_INPUT.'
AS
$$
  SELECT OBJECT_INSERT(OBJECT_INSERT(OBJECT_INSERT(
           r, 'blocking', (r:blocking::BOOLEAN
                           OR ARRAY_SIZE(COALESCE(completeness:REQUIRED_UNANSWERED, [])) > 0
                           OR ARRAY_SIZE(COALESCE(completeness:REQUIRED_UNCITED, [])) > 0
                           OR ARRAY_SIZE(COALESCE(completeness:HARD_FAILS, [])) > 0), TRUE),
           'structural_gaps', OBJECT_CONSTRUCT(
               'unanswered', COALESCE(completeness:REQUIRED_UNANSWERED, []),
               'uncited', COALESCE(completeness:REQUIRED_UNCITED, []),
               'attachments_missing', COALESCE(completeness:ATTACHMENTS_MISSING, []),
               'payer_hard_fails', COALESCE(completeness:HARD_FAILS, [])), TRUE),
           'critic_missing_attachments', COALESCE(critic_json:missing_attachments, []), TRUE)::VARIANT
  FROM (SELECT <% PA_DB %>.AI.PA_READINESS(OBJECT_INSERT(COALESCE(critic_json, {}), 'missing_attachments',
                 COALESCE(completeness:ATTACHMENTS_MISSING, []), TRUE)) AS r)
$$;

GRANT SELECT ON VIEW V_PACKET_COMPLETENESS TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW V_PACKET_COMPLETENESS TO ROLE PA_AGENT_RUNNER;
GRANT USAGE ON FUNCTION PA_GATE(VARIANT, VARIANT) TO ROLE <% PA_APP_ROLE %>;
GRANT USAGE ON FUNCTION PA_GATE(VARIANT, VARIANT) TO ROLE PA_AGENT_RUNNER;

-- Fallback gate input until the VBC share is mounted (no payer hard-fails yet).
-- 70_vbc_mount.sql replaces it with the version that joins V_PRESUBMISSION_FINDINGS.
CREATE VIEW IF NOT EXISTS V_GATE_INPUT AS
SELECT ORDER_ID, REQUIRED_TOTAL, REQUIRED_UNANSWERED, REQUIRED_UNCITED, ATTACHMENTS_MISSING,
       []::ARRAY AS HARD_FAILS
FROM V_PACKET_COMPLETENESS;
GRANT SELECT ON VIEW V_GATE_INPUT TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW V_GATE_INPUT TO ROLE PA_AGENT_RUNNER;
