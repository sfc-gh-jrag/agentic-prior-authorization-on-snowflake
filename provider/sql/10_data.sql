-- Provider synthetic chart mirror. Deterministic (seeded) so every deploy looks the same.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.CLINICAL;

-- Service catalog: CPT, description, payer policy id, typical criteria
CREATE OR REPLACE TABLE SERVICE_CATALOG (CPT STRING, SERVICE STRING, POLICY_ID STRING, CATEGORY STRING) AS
SELECT * FROM VALUES
 ('72148','MRI lumbar spine w/o contrast','LBP-04','Imaging'),
 ('74177','CT abdomen/pelvis w/ contrast','GI-08','Imaging'),
 ('78815','PET/CT skull base to mid-thigh','ONC-02','Imaging'),
 ('J9271','Pembrolizumab infusion','ONC-19','Specialty drug'),
 ('97110','Physical therapy, 12 visits','REH-03','Therapy'),
 ('29881','Knee arthroscopy w/ meniscectomy','ORTHO-11','Surgery'),
 ('E0601','CPAP device','DME-02','DME'),
 ('93306','Echocardiogram, complete','CARD-05','Imaging');

CREATE OR REPLACE TABLE CLINICIAN (CLINICIAN_ID STRING, NAME STRING, SPECIALTY STRING, NPI STRING) AS
SELECT * FROM VALUES
 ('C01','Dr. Priya Shah','Family Medicine','1467583921'),
 ('C02','Dr. L. Ortiz','Oncology','1588902341'),
 ('C03','Dr. M. Fischer','Gastroenterology','1093847562'),
 ('C04','Dr. A. Mensah','Orthopedics','1730284956'),
 ('C05','Dr. R. Kim','Cardiology','1265019384');

CREATE OR REPLACE TABLE PATIENT AS
WITH f AS (SELECT ARRAY_CONSTRUCT('Maria','James','Aisha','Wei','Olga','Diego','Hannah','Kofi','Elena','Raj','Sofia','Tom','Ines','Yuki','Ben','Lena','Omar','Grace','Ivan','Nora') a),
     l AS (SELECT ARRAY_CONSTRUCT('Alvarez','Chen','Okoro','Patel','Petrov','Rossi','Nguyen','Kaur','Larsen','Haddad','Novak','Brooks','Moreau','Yamamoto','Ibrahim','Mensah','Kim','Fischer','Ortiz','Santos') a),
     g AS (SELECT SEQ4() AS N FROM TABLE(GENERATOR(ROWCOUNT => 60)))
SELECT 'LH-' || LPAD(TO_VARCHAR(48213 + g.N), 7, '0')                       AS MRN,
       IFF(g.N=0,'Maria', GET(f.a, MOD(g.N*7,20))::STRING)                   AS FIRST_NAME,
       IFF(g.N=0,'Alvarez', GET(l.a, MOD(g.N*11,20))::STRING)               AS LAST_NAME,
       DATEADD(day, -(9000 + MOD(ABS(HASH(g.N,'dob')), 21000)), '2026-10-01'::DATE) AS BIRTH_DATE,
       'MER-' || LPAD(TO_VARCHAR(500100 + g.N), 8, '0')                     AS PAYER_MEMBER_ID,
       'Meridian MA PPO'                                                     AS PLAN_NAME
FROM g, f, l;

-- Clinical notes: the evidence corpus searched by the Evidence Agent.
CREATE OR REPLACE TABLE CLINICAL_NOTE (NOTE_ID STRING, MRN STRING, CLINICIAN_ID STRING, NOTE_DATE DATE, NOTE_TYPE STRING, CPT_CONTEXT STRING, NOTE_TEXT STRING);
INSERT INTO CLINICAL_NOTE
SELECT * FROM VALUES
 ('N-0001','LH-0048213','C01','2026-07-14','Office visit','72148','Patient reports low back pain radiating to the left leg for 6 weeks. No bowel or bladder changes. Straight leg raise positive on the left at 40 degrees. Plan: start physical therapy twice weekly and NSAIDs.'),
 ('N-0002','LH-0048213','C01','2026-08-11','PT progress note','72148','Physical therapy session 8 of 8. Core stabilization and McKenzie extension program completed over 4 weeks. Pain 6/10, unchanged from baseline. Radicular symptoms persist in the L5 distribution.'),
 ('N-0003','LH-0048213','C01','2026-09-02','Office visit','72148','Low back pain now 11 weeks. Failed 7 weeks of conservative therapy: 4 weeks of supervised PT, then 3 weeks of daily home exercise program, with 6 weeks NSAIDs. New numbness dorsum of left foot, EHL weakness 4/5. Red flags reviewed: none for cancer, infection, or cauda equina. Ordering MRI lumbar spine without contrast to evaluate for L4-5 disc herniation. If MRI confirms L4-5 herniation with L5 root compression, patient is a candidate for epidural steroid injection and spine surgery referral; patient agrees to this plan.'),
 ('N-0004','LH-0048213','C01','2026-09-02','Home exercise log','72148','Patient-reported home exercise program continued daily for 3 weeks after formal PT, documented in portal. Total conservative therapy including home program approximately 7 weeks.'),
 ('N-0005','LH-0048214','C02','2026-09-10','Oncology consult','J9271','Stage IIIB non-small cell lung cancer, PD-L1 TPS 65 percent, EGFR and ALK negative. ECOG 1. Plan pembrolizumab 200 mg every 3 weeks as first-line monotherapy.'),
 ('N-0006','LH-0048215','C03','2026-09-12','GI clinic','74177','Right lower quadrant pain with fever 38.4C, leukocytosis 14.2. Concern for complicated appendicitis versus abscess. CT abdomen pelvis with contrast requested.'),
 ('N-0007','LH-0048216','C04','2026-09-15','Ortho clinic','29881','Medial knee pain with locking and catching for 4 months. McMurray positive. MRI shows bucket handle medial meniscus tear. Failed 8 weeks of physical therapy. Recommend arthroscopic partial meniscectomy.'),
 ('N-0008','LH-0048217','C05','2026-09-16','Cardiology','93306','Exertional dyspnea and new systolic murmur grade 3/6. Evaluate for aortic stenosis with complete transthoracic echocardiogram.'),
 ('N-0009','LH-0048218','C01','2026-09-18','Sleep medicine','E0601','Polysomnography AHI 31 events per hour, oxygen nadir 82 percent. Severe obstructive sleep apnea. Prescribe CPAP with compliance follow-up at 90 days.'),
 ('N-0010','LH-0048219','C02','2026-09-20','Oncology','78815','Restaging after 4 cycles of chemotherapy for diffuse large B-cell lymphoma. PET/CT skull base to mid-thigh to assess interim response.'),
 ('N-0011','LH-0048220','C04','2026-09-21','PT referral','97110','Post-operative rotator cuff repair at 6 weeks. Requires 12 visits supervised physical therapy for range of motion and strengthening.'),
 ('N-0012','LH-0048221','C01','2026-09-22','Office visit','72148','Acute low back pain for 2 weeks after lifting. No neurologic deficits, no red flags. Conservative therapy not yet attempted. Patient requests MRI.');

-- Order queue as it arrives from the EHR (CRD said PA required, DTR pre-filled answers).
CREATE OR REPLACE TABLE ORDER_REQUEST (ORDER_ID STRING, MRN STRING, CLINICIAN_ID STRING, CPT STRING, ICD10 ARRAY, ORDERED_AT TIMESTAMP_NTZ, DTR_ANSWERS VARIANT, URGENT BOOLEAN);
INSERT INTO ORDER_REQUEST
SELECT 'ORD-90001','LH-0048213','C01','72148', ARRAY_CONSTRUCT('M54.51','M54.16'), '2026-09-02 10:14:00',
       PARSE_JSON('{"lbp_duration_weeks":11,"conservative_therapy_weeks":4,"red_flags":"none","neuro_deficit":"EHL weakness 4/5"}'), FALSE;

-- Historic approvals (12 months) - grounding for the Packet Critic and the approvals semantic view.
CREATE OR REPLACE TABLE APPROVAL_HISTORY AS
WITH g AS (
  SELECT SEQ4() AS N,
         MOD(ABS(HASH(SEQ4(),'crit')), 100) < 72 AS CRITERIA_COMPLETE,
         MOD(ABS(HASH(SEQ4(),'out')), 100)       AS R
  FROM TABLE(GENERATOR(ROWCOUNT => 2400))),
s AS (SELECT *, ROW_NUMBER() OVER (ORDER BY CPT) - 1 AS K FROM SERVICE_CATALOG)
SELECT 'H-' || LPAD(TO_VARCHAR(g.N), 6, '0') AS CASE_ID,
       s.CPT, s.SERVICE, s.POLICY_ID, s.CATEGORY,
       DATEADD(day, -(1 + MOD(ABS(HASH(g.N,'day')), 365)), '2026-10-01'::DATE) AS SUBMITTED_ON,
       1 + MOD(ABS(HASH(g.N,'docs')), 6) AS DOCS_ATTACHED,
       g.CRITERIA_COMPLETE,
       IFF(g.R < IFF(g.CRITERIA_COMPLETE, 93, 41), 'APPROVED',
           IFF(MOD(g.N, 2) = 0, 'DENIED', 'PENDED_INFO'))                   AS OUTCOME,
       2 + MOD(ABS(HASH(g.N,'tat')), 139) AS TURNAROUND_HOURS,
       MOD(ABS(HASH(g.N,'tl')), 100) < 35 AS TOUCHLESS
FROM g JOIN s ON s.K = MOD(g.N, 8);

-- Imaging / document stage for AI_PARSE_DOCUMENT (Document node). Files uploaded by deploy.sh.
CREATE STAGE IF NOT EXISTS CHART_DOCS DIRECTORY = (ENABLE = TRUE) ENCRYPTION = (TYPE = 'SNOWFLAKE_SSE')
  COMMENT = 'Prior imaging reports and outside records attached to PA packets';
