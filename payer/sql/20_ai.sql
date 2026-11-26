-- Payer AI layer: policy search and UM semantic view.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.AI;

CREATE OR REPLACE CORTEX SEARCH SERVICE POLICY_SEARCH
  ON POLICY_TEXT
  ATTRIBUTES POLICY_ID, CPT
  WAREHOUSE = <% PA_WH %>
  TARGET_LAG = '1 hour'
  COMMENT = 'Medical policy text (Policy Adjudication agent)'
AS SELECT POLICY_ID, CPT, TITLE, VERSION, POLICY_TEXT FROM <% PA_DB %>.UM.MEDICAL_POLICY;
GRANT USAGE ON CORTEX SEARCH SERVICE POLICY_SEARCH TO ROLE <% PA_APP_ROLE %>;

CREATE OR REPLACE SEMANTIC VIEW SV_UM_OPERATIONS
  TABLES (
    u AS <% PA_DB %>.UM.UM_HISTORY PRIMARY KEY (REVIEW_ID) COMMENT = 'Utilization management determinations, last 12 months'
  )
  FACTS (
    u.hours_to_decision AS HOURS_TO_DECISION COMMENT = 'Hours from receipt to determination'
  )
  DIMENSIONS (
    u.cpt           AS CPT           COMMENT = 'CPT/HCPCS code',
    u.determination AS DETERMINATION COMMENT = 'AUTO_APPROVED, NURSE_APPROVED, MD_DENIED or PENDED',
    u.appealed      AS APPEALED      COMMENT = 'Denial was appealed',
    u.overturned    AS OVERTURNED    COMMENT = 'Appeal overturned the denial',
    u.received_on   AS RECEIVED_ON   COMMENT = 'Date the request was received'
  )
  METRICS (
    u.reviews        AS COUNT(u.REVIEW_ID) COMMENT = 'Number of reviews',
    u.auto_rate      AS AVG(IFF(u.DETERMINATION = 'AUTO_APPROVED', 1, 0)) COMMENT = 'Share auto-approved',
    u.denial_rate    AS AVG(IFF(u.DETERMINATION = 'MD_DENIED', 1, 0)) COMMENT = 'Share denied by medical director',
    u.overturn_rate  AS SUM(IFF(u.OVERTURNED, 1, 0)) / NULLIF(SUM(IFF(u.APPEALED, 1, 0)), 0) COMMENT = 'Overturned appeals over appeals',
    u.avg_hours      AS AVG(u.HOURS_TO_DECISION) COMMENT = 'Mean hours to decision'
  )
  COMMENT = 'Payer UM operations for nurse reviewers and medical directors';
GRANT SELECT ON SEMANTIC VIEW SV_UM_OPERATIONS TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON TABLE <% PA_DB %>.UM.UM_HISTORY TO ROLE <% PA_APP_ROLE %>;

-- The VBC share to the provider is defined in 25_vbc_share.sql.
