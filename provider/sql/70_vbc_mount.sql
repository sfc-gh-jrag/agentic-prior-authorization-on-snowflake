-- Give the provider the payer's VBC views and point the policy and pre-submission views at them.
-- Runs AFTER the payer side is deployed. install.sh renders VBC_ACCESS_SQL per mode:
--   two accounts:  CREATE DATABASE <VBC_DB> FROM SHARE <payer>.PA_VBC_SHARE + IMPORTED PRIVILEGES
--   one account:   VBC_DB = the payer database; SELECT on its VBC views is granted directly
USE ROLE ACCOUNTADMIN;
<% VBC_ACCESS_SQL %>

USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.WORKFLOW;
-- Live payer policy replaces POLICY_CRITERIA_SEED (kept only so a provider-only deploy still works).
CREATE OR REPLACE VIEW V_POLICY_CRITERIA AS
  SELECT POLICY_ID, CPT, TITLE, VERSION, CRITERIA, POLICY_TEXT FROM <% VBC_DB %>.VBC.POLICY_CRITERIA;
GRANT SELECT ON VIEW V_POLICY_CRITERIA TO ROLE <% PA_APP_ROLE %>;

-- Pre-submission checks that need the PAYER's data (spec: pre-validation checks 2, 4, 5, 11, 12 + frequency).
-- One row per (order, check). PASS / FAIL / UNKNOWN (UNKNOWN = the payer share has no row to judge by).
-- Only orders that came through the EHR intake (STATUS set) and need prior auth (CRD 'auth-needed') are checked;
-- 'no-auth' orders stop at CRD. The simulation corpus is not checked.
CREATE OR REPLACE VIEW V_PRESUBMISSION_FINDINGS AS
WITH o AS (
  SELECT o.ORDER_ID, o.MRN, p.FIRST_NAME || ' ' || p.LAST_NAME AS PATIENT, p.PAYER_MEMBER_ID AS MEMBER_ID,
         o.CPT, o.ICD10, o.UNITS, o.PERFORMER_NPI, o.FACILITY_NPI, o.SERVICE_START, o.SERVICE_END,
         o.CRD_RESULT:policy_id::STRING AS POLICY_ID
  FROM <% PA_DB %>.CLINICAL.ORDER_REQUEST o
  JOIN <% PA_DB %>.CLINICAL.PATIENT p ON p.MRN = o.MRN
  WHERE o.STATUS IN ('active', 'on-hold') AND o.CRD_RESULT:pa_needed::STRING = 'auth-needed'),
coverage AS (
  SELECT o.ORDER_ID, 'coverage_active' AS CHECK_ID, 'Coverage active on the service dates' AS CHECK_NAME,
         CASE WHEN e.MEMBER_ID IS NULL THEN 'UNKNOWN'
              WHEN e.STATUS = 'ACTIVE' AND o.SERVICE_START BETWEEN e.COVERAGE_START AND e.COVERAGE_END THEN 'PASS'
              ELSE 'FAIL' END AS RESULT,
         IFF(e.MEMBER_ID IS NULL, 'Member not visible in the payer share',
             'Payer status ' || e.STATUS || ', coverage ' || e.COVERAGE_START || ' to ' || e.COVERAGE_END ||
             '; service starts ' || o.SERVICE_START) AS EVIDENCE,
         '<% VBC_DB %>.VBC.MEMBER_ELIGIBILITY' AS SOURCE
  FROM o LEFT JOIN <% VBC_DB %>.VBC.MEMBER_ELIGIBILITY e ON e.MEMBER_ID = o.MEMBER_ID),
network AS (
  SELECT o.ORDER_ID, 'network_status', 'Performing provider and facility in network on the service dates',
         CASE WHEN MIN(IFF(n.NPI IS NULL, 0, 1)) = 0 THEN 'UNKNOWN'
              WHEN BOOLAND_AGG(n.NETWORK_STATUS = 'IN_NETWORK' AND o.SERVICE_START <= n.EFFECTIVE_TO) THEN 'PASS'
              ELSE 'FAIL' END,
         LISTAGG(x.ROLE_ || ' ' || x.NPI || ': ' || COALESCE(n.PROVIDER_NAME || ' ' || n.NETWORK_STATUS || ' to ' || n.EFFECTIVE_TO, 'not in share'), '; '),
         '<% VBC_DB %>.VBC.PROVIDER_NETWORK'
  FROM o
  JOIN (SELECT ORDER_ID, 'performer' ROLE_, PERFORMER_NPI NPI FROM o UNION ALL
        SELECT ORDER_ID, 'facility', FACILITY_NPI FROM o) x ON x.ORDER_ID = o.ORDER_ID
  LEFT JOIN <% VBC_DB %>.VBC.PROVIDER_NETWORK n ON n.NPI = x.NPI
  GROUP BY o.ORDER_ID, o.SERVICE_START),
dxm AS (
  SELECT o.ORDER_ID, COUNT_IF(STARTSWITH(d.value::STRING, v.value::STRING)) AS MATCHES
  FROM o JOIN <% VBC_DB %>.VBC.POLICY_EDITS pe ON pe.POLICY_ID = o.POLICY_ID,
       LATERAL FLATTEN(o.ICD10) d, LATERAL FLATTEN(pe.VALID_DX_PREFIXES) v
  GROUP BY o.ORDER_ID),
dx AS (
  SELECT o.ORDER_ID, 'dx_supports_service', 'Diagnosis on the payer''s covered list for the policy',
         CASE WHEN pe.POLICY_ID IS NULL THEN 'UNKNOWN' WHEN COALESCE(m.MATCHES, 0) > 0 THEN 'PASS' ELSE 'FAIL' END,
         'Order dx ' || ARRAY_TO_STRING(o.ICD10, ', ') || '; payer accepts ' || ARRAY_TO_STRING(pe.VALID_DX_PREFIXES, ', '),
         '<% VBC_DB %>.VBC.POLICY_EDITS'
  FROM o LEFT JOIN <% VBC_DB %>.VBC.POLICY_EDITS pe ON pe.POLICY_ID = o.POLICY_ID
         LEFT JOIN dxm m ON m.ORDER_ID = o.ORDER_ID),
benefit AS (
  SELECT o.ORDER_ID, 'benefit_remaining', 'Remaining benefit covers the requested units',
         CASE WHEN b.MEMBER_ID IS NULL THEN 'PASS' WHEN b.REMAINING >= COALESCE(o.UNITS, 1) THEN 'PASS' ELSE 'FAIL' END,
         IFF(b.MEMBER_ID IS NULL, 'No benefit limit for this service',
             b.BENEFIT || ': ' || b.USED || ' of ' || b.BENEFIT_LIMIT || ' used, ' || b.REMAINING || ' left; order requests ' || COALESCE(o.UNITS, 1)),
         '<% VBC_DB %>.VBC.BENEFIT_ACCUMULATORS'
  FROM o LEFT JOIN <% VBC_DB %>.VBC.BENEFIT_ACCUMULATORS b ON b.MEMBER_ID = o.MEMBER_ID AND b.CPT = o.CPT),
frequency AS (
  SELECT o.ORDER_ID, 'frequency_limit', 'Service not already performed within the policy frequency',
         IFF(COUNT(h.CODE) >= MAX(pe.MAX_UNITS) AND MAX(pe.UNIT_PERIOD) ILIKE '12 months%', 'FAIL', 'PASS'),
         IFF(COUNT(h.CODE) = 0, 'No paid claim for ' || o.CPT || ' in the last 12 months',
             LISTAGG(h.CODE || ' paid ' || h.SERVICE_DATE || ' by ' || h.BILLED_BY, '; ') || '; policy allows ' ||
             MAX(pe.MAX_UNITS) || ' per ' || MAX(pe.UNIT_PERIOD)),
         '<% VBC_DB %>.VBC.CLAIM_HISTORY'
  FROM o
  LEFT JOIN <% VBC_DB %>.VBC.POLICY_EDITS pe ON pe.POLICY_ID = o.POLICY_ID
  LEFT JOIN <% VBC_DB %>.VBC.CLAIM_HISTORY h ON h.MEMBER_ID = o.MEMBER_ID AND h.CODE = o.CPT AND h.STATUS = 'PAID'
  GROUP BY o.ORDER_ID, o.CPT),
duplicate AS (
  SELECT o.ORDER_ID, 'no_duplicate_auth', 'No approved authorization already covers this service window',
         IFF(COUNT(a.AUTH_ID) > 0, 'FAIL', 'PASS'),
         IFF(COUNT(a.AUTH_ID) = 0, 'No overlapping auth on file',
             LISTAGG(a.AUTH_ID || ' ' || a.STATUS || ' ' || a.VALID_FROM || ' to ' || a.VALID_TO || ', requested by ' || a.REQUESTING_NPI, '; ')),
         '<% VBC_DB %>.VBC.AUTH_ON_FILE'
  FROM o
  LEFT JOIN <% VBC_DB %>.VBC.AUTH_ON_FILE a ON a.MEMBER_ID = o.MEMBER_ID AND a.CPT = o.CPT AND a.STATUS = 'APPROVED'
       AND a.VALID_FROM <= o.SERVICE_END AND a.VALID_TO >= o.SERVICE_START
  GROUP BY o.ORDER_ID)
SELECT f.ORDER_ID, o.PATIENT, o.CPT, o.POLICY_ID, f.CHECK_ID, f.CHECK_NAME, f.RESULT, f.EVIDENCE, f.SOURCE,
       IFF(f.RESULT = 'FAIL', 'HARD', NULL) AS SEVERITY
FROM (SELECT * FROM coverage UNION ALL SELECT * FROM network UNION ALL SELECT * FROM dx
      UNION ALL SELECT * FROM benefit UNION ALL SELECT * FROM frequency UNION ALL SELECT * FROM duplicate) f
JOIN o ON o.ORDER_ID = f.ORDER_ID;
GRANT SELECT ON VIEW V_PRESUBMISSION_FINDINGS TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW V_PRESUBMISSION_FINDINGS TO ROLE PA_AGENT_RUNNER;

-- Gate input for AI.PA_GATE: structural completeness + hard payer-check failures, one row per order.
-- Lives here because findings exist only once the VBC share is mounted.
CREATE OR REPLACE VIEW <% PA_DB %>.AI.V_GATE_INPUT AS
SELECT c.ORDER_ID, c.REQUIRED_TOTAL, c.REQUIRED_UNANSWERED, c.REQUIRED_UNCITED, c.ATTACHMENTS_MISSING,
       COALESCE(h.HARD_FAILS, []) AS HARD_FAILS
FROM <% PA_DB %>.AI.V_PACKET_COMPLETENESS c
LEFT JOIN (SELECT ORDER_ID, ARRAY_AGG(CHECK_ID) AS HARD_FAILS
           FROM <% PA_DB %>.WORKFLOW.V_PRESUBMISSION_FINDINGS WHERE SEVERITY = 'HARD' GROUP BY 1) h
  ON h.ORDER_ID = c.ORDER_ID;
GRANT SELECT ON VIEW <% PA_DB %>.AI.V_GATE_INPUT TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW <% PA_DB %>.AI.V_GATE_INPUT TO ROLE PA_AGENT_RUNNER;
