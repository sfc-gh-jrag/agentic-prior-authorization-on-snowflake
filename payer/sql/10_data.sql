-- Payer synthetic UM data. Deterministic: HASH()-based, no RANDOM().
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.UM;

-- Members: same member ids the provider chart carries (MER-00500100 = Maria Alvarez).
CREATE OR REPLACE TABLE MEMBER AS
WITH g AS (SELECT SEQ4() AS N FROM TABLE(GENERATOR(ROWCOUNT => 60)))
SELECT 'MER-' || LPAD(TO_VARCHAR(500100 + N), 8, '0') AS MEMBER_ID,
       'Meridian MA PPO' AS PLAN_NAME,
       IFF(MOD(ABS(HASH(N,'lob')), 10) < 7, 'Medicare Advantage', 'Commercial') AS LOB,
       '2026-01-01'::DATE AS COVERAGE_START,
       IFF(N = 37, '2026-08-31'::DATE, '2026-12-31'::DATE) AS COVERAGE_END,     -- one lapsed member
       IFF(N = 37, 'TERMED', 'ACTIVE') AS STATUS
FROM g;

CREATE OR REPLACE TABLE BENEFIT (CPT STRING, PA_REQUIRED BOOLEAN, GOLD_CARD_ELIGIBLE BOOLEAN, IN_NETWORK_ONLY BOOLEAN) AS
SELECT * FROM VALUES
 ('72148',TRUE,TRUE,TRUE), ('74177',TRUE,TRUE,TRUE), ('78815',TRUE,FALSE,TRUE), ('J9271',TRUE,FALSE,TRUE),
 ('97110',TRUE,TRUE,FALSE), ('29881',TRUE,FALSE,TRUE), ('E0601',TRUE,TRUE,FALSE), ('93306',TRUE,TRUE,TRUE);

-- Medical policy: criteria the Policy Adjudication agent tests one by one.
CREATE OR REPLACE TABLE MEDICAL_POLICY (POLICY_ID STRING, CPT STRING, TITLE STRING, VERSION STRING, CRITERIA ARRAY, POLICY_TEXT STRING);
INSERT INTO MEDICAL_POLICY
SELECT 'LBP-04','72148','Advanced imaging for low back pain','2026.2',
  ARRAY_CONSTRUCT(
    OBJECT_CONSTRUCT('id','C1','text','Low back pain duration of at least 6 weeks'),
    OBJECT_CONSTRUCT('id','C2','text','At least 6 weeks of conservative therapy (PT, NSAIDs, home exercise) has failed'),
    OBJECT_CONSTRUCT('id','C3','text','Red flags assessed and documented'),
    OBJECT_CONSTRUCT('id','C4','text','New or progressive neurologic deficit OR candidate for intervention')),
  'MRI of the lumbar spine is medically necessary when low back pain has persisted at least 6 weeks AND the member has failed at least 6 weeks of conservative therapy including physical therapy, NSAIDs or a documented home exercise program, AND red flags (malignancy, infection, cauda equina) have been assessed. Imaging is indicated earlier when there is a new or progressive neurologic deficit. Imaging for acute uncomplicated low back pain under 6 weeks is not medically necessary.'
UNION ALL SELECT 'GI-08','74177','CT abdomen and pelvis','2026.1',
  ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Acute abdominal pain with fever or leukocytosis'), OBJECT_CONSTRUCT('id','C2','text','Suspected abscess, perforation or complicated appendicitis')),
  'CT of the abdomen and pelvis with contrast is medically necessary for acute abdominal pain with fever or leukocytosis when abscess, perforation or complicated appendicitis is suspected.'
UNION ALL SELECT 'ONC-02','78815','PET/CT oncologic imaging','2026.1',
  ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Biopsy-proven FDG-avid malignancy'), OBJECT_CONSTRUCT('id','C2','text','Initial staging, interim or end-of-therapy response assessment')),
  'PET/CT is medically necessary for biopsy-proven FDG-avid malignancy such as lymphoma for initial staging, interim response assessment after 2 to 4 cycles, or end-of-therapy evaluation.'
UNION ALL SELECT 'ONC-19','J9271','Pembrolizumab','2026.3',
  ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','FDA-approved or NCCN 1/2A indication'), OBJECT_CONSTRUCT('id','C2','text','PD-L1 TPS at least 50 percent for first-line NSCLC monotherapy'), OBJECT_CONSTRUCT('id','C3','text','No EGFR or ALK driver mutation')),
  'Pembrolizumab monotherapy is covered first-line for metastatic or stage III unresectable NSCLC when PD-L1 tumor proportion score is at least 50 percent and there is no EGFR or ALK genomic aberration, with ECOG 0 to 2.'
UNION ALL SELECT 'REH-03','97110','Outpatient physical therapy','2026.1',
  ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Functional deficit with measurable goals'), OBJECT_CONSTRUCT('id','C2','text','Plan of care signed by treating provider')),
  'Outpatient physical therapy is covered up to 12 visits per episode when there is a functional deficit with measurable goals and a signed plan of care, including post-operative rehabilitation.'
UNION ALL SELECT 'ORTHO-11','29881','Knee arthroscopy with meniscectomy','2026.2',
  ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Mechanical symptoms (locking, catching)'), OBJECT_CONSTRUCT('id','C2','text','MRI-confirmed meniscal tear'), OBJECT_CONSTRUCT('id','C3','text','At least 6 weeks failed conservative therapy')),
  'Arthroscopic meniscectomy is medically necessary with mechanical symptoms such as locking or catching, MRI-confirmed meniscal tear, and failure of at least 6 weeks of conservative therapy. Not covered for degenerative tears with osteoarthritis alone.'
UNION ALL SELECT 'DME-02','E0601','CPAP for obstructive sleep apnea','2026.1',
  ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','AHI at least 15, or AHI 5-14 with symptoms'), OBJECT_CONSTRUCT('id','C2','text','Face-to-face evaluation before sleep test')),
  'CPAP is covered when polysomnography shows AHI of at least 15 events per hour, or 5 to 14 with documented symptoms, following a face-to-face clinical evaluation. Continued coverage requires 90-day compliance.'
UNION ALL SELECT 'CARD-05','93306','Transthoracic echocardiogram','2026.1',
  ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','New murmur, symptoms of heart failure, or suspected valvular disease')),
  'Complete transthoracic echocardiography is medically necessary for a new murmur, symptoms suggestive of heart failure, or suspected valvular heart disease.';

-- Provider contract / gold-card status (feeds the Provider Context agent and the VBC share).
CREATE OR REPLACE TABLE PROVIDER_CONTRACT (NPI STRING, PROVIDER_NAME STRING, CONTRACT STRING, GOLD_CARD BOOLEAN, APPROVAL_RATE_12M FLOAT, VBC_TIER STRING) AS
SELECT * FROM VALUES
 ('1467583921','Dr. Priya Shah','Lakeside Health ACO',TRUE,0.94,'Upside+Downside'),
 ('1588902341','Dr. L. Ortiz','Lakeside Health ACO',FALSE,0.88,'Upside+Downside'),
 ('1093847562','Dr. M. Fischer','Lakeside Health ACO',FALSE,0.86,'Upside only'),
 ('1730284956','Dr. A. Mensah','Lakeside Health ACO',FALSE,0.79,'Upside only'),
 ('1265019384','Dr. R. Kim','Lakeside Health ACO',TRUE,0.92,'Upside+Downside');

-- 12 months of UM decisions (grounding for the UM semantic view).
CREATE OR REPLACE TABLE UM_HISTORY AS
WITH g AS (SELECT SEQ4() AS N, MOD(ABS(HASH(SEQ4(),'p')), 100) AS P FROM TABLE(GENERATOR(ROWCOUNT => 6000))),
     c AS (SELECT CPT, ROW_NUMBER() OVER (ORDER BY CPT) - 1 AS K FROM BENEFIT)
SELECT 'UM-' || LPAD(TO_VARCHAR(N), 6, '0') AS REVIEW_ID,
       c.CPT,
       DATEADD(day, -(1 + MOD(ABS(HASH(N,'d')), 365)), '2026-10-01'::DATE) AS RECEIVED_ON,
       IFF(P < 38, 'AUTO_APPROVED', IFF(P < 84, 'NURSE_APPROVED', IFF(P < 94, 'MD_DENIED', 'PENDED'))) AS DETERMINATION,
       IFF(P < 38, 0.05 + MOD(ABS(HASH(N,'t')), 20) / 100.0, 6 + MOD(ABS(HASH(N,'t')), 66)) AS HOURS_TO_DECISION,
       MOD(ABS(HASH(N,'a')), 100) < 22 AND P >= 84 AND P < 94 AS APPEALED,
       MOD(ABS(HASH(N,'o')), 100) < 46 AND MOD(ABS(HASH(N,'a')), 100) < 22 AND P >= 84 AND P < 94 AS OVERTURNED
FROM g JOIN c ON c.K = MOD(g.N, 8);
