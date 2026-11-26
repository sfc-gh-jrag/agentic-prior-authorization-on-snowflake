-- Payer data published to providers through PA_VBC_SHARE (see 25_vbc_share.sql).
-- Runs after 10_data.sql. Deterministic and idempotent. Member N <-> provider patient N
-- (MER-00500100 + N  <->  LH-0048213 + N), so the shared rows line up with the provider chart.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.UM;

-- Provider organisations and the Snowflake account each one consumes the share from.
-- Every shared view filters on this, so a provider sees only its own NPIs and attributed members.
CREATE OR REPLACE TABLE PROVIDER_ORG (ORG_ID STRING, ORG_NAME STRING, CONSUMER_ACCOUNT_LOCATOR STRING) AS
SELECT * FROM VALUES
 ('ORG-LAKESIDE', 'Lakeside Health ACO', UPPER('<% PROVIDER_ACCOUNT_LOCATOR %>')),
 ('ORG-HARBOR',   'Harborview Medical Group', NULL);   -- no Snowflake account: must never be visible

CREATE OR REPLACE TABLE PROVIDER_NETWORK (NPI STRING, ORG_ID STRING, PROVIDER_NAME STRING, SPECIALTY STRING,
  NETWORK_STATUS STRING, EFFECTIVE_FROM DATE, EFFECTIVE_TO DATE) AS
SELECT * FROM VALUES
 ('1467583921','ORG-LAKESIDE','Dr. Priya Shah','Family Medicine','IN_NETWORK','2024-01-01'::DATE,'2027-12-31'::DATE),
 ('1588902341','ORG-LAKESIDE','Dr. L. Ortiz','Oncology','IN_NETWORK','2024-01-01'::DATE,'2027-12-31'::DATE),
 ('1093847562','ORG-LAKESIDE','Dr. M. Fischer','Gastroenterology','IN_NETWORK','2024-01-01'::DATE,'2027-12-31'::DATE),
 ('1730284956','ORG-LAKESIDE','Dr. A. Mensah','Orthopedics','IN_NETWORK','2024-01-01'::DATE,'2027-12-31'::DATE),
 ('1265019384','ORG-LAKESIDE','Dr. R. Kim','Cardiology','IN_NETWORK','2024-01-01'::DATE,'2027-12-31'::DATE),
 ('1902837465','ORG-LAKESIDE','Lakeside Imaging & Infusion Center','Facility','IN_NETWORK','2024-01-01'::DATE,'2027-12-31'::DATE),
 ('1841029375','ORG-HARBOR','Dr. S. Whitfield','Orthopedics','IN_NETWORK','2025-01-01'::DATE,'2027-12-31'::DATE),
 ('1356820147','ORG-HARBOR','Dr. J. Okafor','Family Medicine','IN_NETWORK','2025-01-01'::DATE,'2027-12-31'::DATE);

-- Harborview contract rows exist so the CONTRACT_TERMS row filter is provably doing work.
MERGE INTO PROVIDER_CONTRACT t USING (
  SELECT * FROM VALUES
   ('1841029375','Dr. S. Whitfield','Harborview Medical Group',FALSE,0.71,'Fee-for-service'),
   ('1356820147','Dr. J. Okafor','Harborview Medical Group',FALSE,0.83,'Upside only')
  AS v(NPI, PROVIDER_NAME, CONTRACT, GOLD_CARD, APPROVAL_RATE_12M, VBC_TIER)
) s ON t.NPI = s.NPI
WHEN NOT MATCHED THEN INSERT VALUES (s.NPI, s.PROVIDER_NAME, s.CONTRACT, s.GOLD_CARD, s.APPROVAL_RATE_12M, s.VBC_TIER);

-- Attribution: members 0-49 to Lakeside PCPs, 50-59 to Harborview. Explicit overrides keep the demo
-- patients attributed to the clinician who orders for them.
CREATE OR REPLACE TABLE MEMBER_ATTRIBUTION AS
WITH m AS (SELECT MEMBER_ID, TO_NUMBER(RIGHT(MEMBER_ID, 8)) - 500100 AS N FROM MEMBER)
SELECT MEMBER_ID,
       CASE WHEN N IN (0, 8) THEN '1467583921'          -- Maria Alvarez, Omar Larsen -> Dr. Shah
            WHEN N = 4 THEN '1265019384'                -- Elena Petrov -> Dr. Kim
            WHEN N >= 50 THEN IFF(MOD(N, 2) = 0, '1841029375', '1356820147')
            ELSE ARRAY_CONSTRUCT('1467583921','1588902341','1093847562','1730284956','1265019384')[MOD(N, 5)]::STRING
       END AS ATTRIBUTED_NPI,
       '2026-01-01'::DATE AS ATTRIBUTED_FROM
FROM m;

-- Payer edits per policy: what a clean submission must look like before clinical review.
-- Documentation requirements are NOT here: they reach the provider through the DTR Questionnaire
-- ('attachment' items), per the Da Vinci CRD/DTR model.
CREATE OR REPLACE TABLE POLICY_EDITS (POLICY_ID STRING, CPT STRING, VALID_DX_PREFIXES ARRAY, ALLOWED_POS ARRAY,
  MAX_UNITS NUMBER, UNIT_PERIOD STRING, REFERRAL_REQUIRED BOOLEAN) AS
SELECT POLICY_ID, CPT, PARSE_JSON(DX), PARSE_JSON(POS), MAX_UNITS, UNIT_PERIOD, REFERRAL FROM VALUES
 ('LBP-04','72148','["M54.1","M54.4","M54.5","M51.1","M48.06"]','["11","22","24"]',1,'episode',FALSE),
 ('GI-08','74177','["R10","K35","K65"]','["22","23","24"]',1,'episode',FALSE),
 ('ONC-02','78815','["C81","C82","C83","C85","C34","C18"]','["22","24"]',1,'episode',FALSE),
 ('ONC-19','J9271','["C34"]','["11","19","22"]',200,'21 days (mg)',FALSE),
 ('REH-03','97110','["M75","M25","S43","Z96"]','["11","22"]',12,'episode (visits)',FALSE),
 ('ORTHO-11','29881','["S83.2","M23.2"]','["22","24"]',1,'episode',TRUE),
 ('DME-02','E0601','["G47.33"]','["12"]',1,'rental',FALSE),
 ('CARD-05','93306','["R01","I35","I50","R06"]','["11","22"]',1,'12 months',FALSE)
AS v(POLICY_ID, CPT, DX, POS, MAX_UNITS, UNIT_PERIOD, REFERRAL);

-- Paid claims the payer already holds (minimum-necessary columns). Consistent with the provider chart.
CREATE OR REPLACE TABLE CLAIM_HISTORY (MEMBER_ID STRING, SERVICE_DATE DATE, CODE STRING, CODE_TYPE STRING,
  DESCRIPTION STRING, BILLING_NPI STRING, UNITS NUMBER, STATUS STRING) AS
SELECT * FROM VALUES
 ('MER-00500100','2026-07-14'::DATE,'99214','CPT','Office visit, established','1467583921',1,'PAID'),
 ('MER-00500100','2026-07-14'::DATE,'68462-0198','NDC','Naproxen 500 mg tab, 30 days','1467583921',60,'PAID'),
 ('MER-00500100','2026-07-20'::DATE,'72100','CPT','X-ray lumbar spine, 2-3 views (outside facility)','1902837400',1,'PAID'),
 ('MER-00500100','2026-08-12'::DATE,'68462-0198','NDC','Naproxen 500 mg tab, 30 days','1467583921',60,'PAID'),
 ('MER-00500100','2026-08-11'::DATE,'97110','CPT','Therapeutic exercise, 8 visits 2026-07-15..08-11 (Northside PT)','1629384756',8,'PAID'),
 ('MER-00500100','2026-09-02'::DATE,'99214','CPT','Office visit, established','1467583921',1,'PAID'),
 ('MER-00500104','2026-09-16'::DATE,'99244','CPT','Office consultation, cardiology','1265019384',1,'PAID'),
 ('MER-00500104','2026-09-16'::DATE,'93000','CPT','Electrocardiogram, 12-lead','1265019384',1,'PAID'),
 ('MER-00500108','2026-09-22'::DATE,'99213','CPT','Urgent care visit','1467583921',1,'PAID'),
 -- ORD-95102 (Olga Varga): 4 pre-operative prehab visits (separate episode before the knee replacement); 16 of 20 remain.
 ('MER-00500112','2026-08-10'::DATE,'97110','CPT','Therapeutic exercise, pre-operative prehab, 4 visits 2026-07-20..08-10 (Riverside Rehab)','1720394856',4,'PAID'),
 -- Scenario ORD-95103 (Kwame Asante): complete echo at an outside cardiology group four months ago.
 ('MER-00500121','2026-06-10'::DATE,'93306','CPT','Echocardiogram, complete (Bayview Heart Associates)','1093750284',1,'PAID')
AS v(MEMBER_ID, SERVICE_DATE, CODE, CODE_TYPE, DESCRIPTION, BILLING_NPI, UNITS, STATUS);

-- Benefit accumulators for the plan year.
CREATE OR REPLACE TABLE BENEFIT_ACCUMULATOR (MEMBER_ID STRING, BENEFIT STRING, CPT STRING, PLAN_YEAR NUMBER,
  USED NUMBER, LIMIT_ NUMBER) AS
SELECT MEMBER_ID, 'Outpatient therapy visits', '97110', 2026,
       CASE MEMBER_ID WHEN 'MER-00500100' THEN 8 WHEN 'MER-00500112' THEN 4     -- ORD-95102: 16 of 20 remain
                      ELSE MOD(ABS(HASH(MEMBER_ID, 'pt')), 9) END, 20 FROM MEMBER
UNION ALL
SELECT MEMBER_ID, 'Advanced imaging studies', '72148', 2026, 0, 4 FROM MEMBER;
-- Echo frequency (1 per 12 months) is a policy edit checked against CLAIM_HISTORY, not a plan-year benefit.

-- Authorizations already on file (any requesting provider) - drives the duplicate-auth check.
CREATE OR REPLACE TABLE AUTH_ON_FILE (AUTH_ID STRING, MEMBER_ID STRING, CPT STRING, REQUESTING_NPI STRING,
  STATUS STRING, VALID_FROM DATE, VALID_TO DATE, UNITS NUMBER) AS
SELECT * FROM VALUES
 ('AUTH-2026-0718842','MER-00500100','97110','1467583921','APPROVED','2026-07-10'::DATE,'2026-09-10'::DATE,8),
 ('AUTH-2026-0901377','MER-00500108','72148','1841029375','APPROVED','2026-09-01'::DATE,'2026-11-29'::DATE,1)
AS v(AUTH_ID, MEMBER_ID, CPT, REQUESTING_NPI, STATUS, VALID_FROM, VALID_TO, UNITS);
