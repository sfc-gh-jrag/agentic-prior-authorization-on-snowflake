-- Provider AI layer: evidence search + approvals semantic view.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.AI;

-- Evidence Agent: retrieves chart notes that support each policy criterion.
CREATE OR REPLACE CORTEX SEARCH SERVICE CHART_EVIDENCE_SEARCH
  ON NOTE_TEXT
  ATTRIBUTES MRN, CPT_CONTEXT, NOTE_TYPE, NOTE_DATE
  WAREHOUSE = <% PA_WH %>
  TARGET_LAG = '1 hour'
  COMMENT = 'Chart evidence for PA packets (Evidence Agent)'
AS SELECT NOTE_ID, MRN, CLINICIAN_ID, NOTE_DATE::STRING AS NOTE_DATE, NOTE_TYPE, CPT_CONTEXT, NOTE_TEXT
   FROM <% PA_DB %>.CLINICAL.CLINICAL_NOTE;

GRANT USAGE ON CORTEX SEARCH SERVICE CHART_EVIDENCE_SEARCH TO ROLE <% PA_APP_ROLE %>;

-- Packet Critic + coordinator analytics: historic approval patterns.
CREATE OR REPLACE SEMANTIC VIEW SV_PA_APPROVALS
  TABLES (
    h AS <% PA_DB %>.CLINICAL.APPROVAL_HISTORY PRIMARY KEY (CASE_ID)
      COMMENT = 'Twelve months of submitted prior authorizations and their payer outcome'
  )
  FACTS (
    h.turnaround_hours AS TURNAROUND_HOURS COMMENT = 'Hours from submission to payer decision',
    h.docs_attached    AS DOCS_ATTACHED    COMMENT = 'Number of documents attached to the packet'
  )
  DIMENSIONS (
    h.cpt               AS CPT               COMMENT = 'CPT/HCPCS code of the requested service',
    h.service           AS SERVICE           COMMENT = 'Requested service description',
    h.policy_id         AS POLICY_ID         COMMENT = 'Payer medical policy that governs the service',
    h.category          AS CATEGORY          COMMENT = 'Service category: Imaging, Surgery, Specialty drug, Therapy, DME',
    h.outcome           AS OUTCOME           COMMENT = 'APPROVED, DENIED or PENDED_INFO',
    h.criteria_complete AS CRITERIA_COMPLETE COMMENT = 'True when every policy criterion was evidenced in the packet',
    h.touchless         AS TOUCHLESS         COMMENT = 'True when the payer auto-approved without nurse review',
    h.submitted_on      AS SUBMITTED_ON      COMMENT = 'Date the request was submitted'
  )
  METRICS (
    h.requests          AS COUNT(h.CASE_ID) COMMENT = 'Number of PA requests',
    h.approval_rate     AS AVG(IFF(h.OUTCOME = 'APPROVED', 1, 0)) COMMENT = 'Share of requests approved',
    h.denial_rate       AS AVG(IFF(h.OUTCOME = 'DENIED', 1, 0)) COMMENT = 'Share of requests denied',
    h.touchless_rate    AS AVG(IFF(h.TOUCHLESS, 1, 0)) COMMENT = 'Share auto-approved without human review',
    h.avg_turnaround_hours AS AVG(h.TURNAROUND_HOURS) COMMENT = 'Mean hours to decision'
  )
  COMMENT = 'Provider-side prior authorization outcomes for the Packet Critic and coordinator questions';

GRANT SELECT ON SEMANTIC VIEW SV_PA_APPROVALS TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON TABLE <% PA_DB %>.CLINICAL.APPROVAL_HISTORY TO ROLE <% PA_APP_ROLE %>;
