-- Simulation corpus: 1,000 deterministic PA scenarios that exercise every pathway of the solution.
-- Each scenario = patient + payer member + EHR order + chart notes whose evidence quality drives the
-- agents, plus the scripted human decisions (coordinator / UM nurse) the simulator replays.
--
-- Pathways (share of corpus)            evidence   coordinator              payer route     nurse       expected
--   GOLD_AUTO         22%  gold-card MD  COMPLETE   approved                 AUTO_APPROVE    -           APPROVED
--   NURSE_APPROVE     22%  standard MD   COMPLETE   approved                 nurse gate      approved    APPROVED
--   SENDBACK_APPROVE  12%                PARTIAL    sent_back -> approved    nurse gate      approved    APPROVED
--   MULTI_SENDBACK     5%                PARTIAL    sent_back x2 -> approved nurse gate      approved    APPROVED
--   PEND_INFO         10%                PARTIAL    approved                 nurse gate      pend_info   PENDED
--   MD_REFERRAL        8%                NOT_MET    approved                 nurse gate      refer_md    PENDED (AWAITING_MD)
--   NURSE_DENY         8%                NOT_MET    approved                 nurse gate      denied      DENIED
--   INELIGIBLE         6%  termed member COMPLETE   approved                 DENY_INELIGIBLE denied      DENIED
--   COORD_CANCEL       7%                NOT_MET    cancelled                -               -           CANCELLED
-- ~10% of all scenarios are flagged URGENT (expedited). Agents decide from the notes; the expected
-- columns are the *intended* route, and SIM_RESULTS compares them with what actually happened.
--
-- Id ranges (kept disjoint from the 60 demo patients): MRN LH-0049213.. , ORDER ORD-S0001..S1000,
-- members MER-00501100.. (active) and MER-00509000.. (termed; payer/sql/15_corpus.sql creates both).
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.CLINICAL;

-- Extra clinicians so every CPT has a non-gold-card ordering provider (payer contracts: standard review)
MERGE INTO CLINICIAN t USING (SELECT * FROM VALUES
  ('C06','Dr. N. Okafor','Family Medicine','1902837465'),
  ('C07','Dr. S. Brandt','Sleep Medicine','1356790284'),
  ('C08','Dr. T. Vega','Cardiology','1648203957')) s (CLINICIAN_ID, NAME, SPECIALTY, NPI)
ON t.CLINICIAN_ID = s.CLINICIAN_ID WHEN NOT MATCHED THEN INSERT VALUES (s.CLINICIAN_ID, s.NAME, s.SPECIALTY, s.NPI);

CREATE OR REPLACE TABLE SIM_SCENARIO AS
WITH g AS (SELECT SEQ4() AS K, MOD(ABS(HASH(SEQ4(), 'pathway')), 100) AS B FROM TABLE(GENERATOR(ROWCOUNT => 1000))),
p AS (
  SELECT K, CASE WHEN B < 22 THEN 'GOLD_AUTO' WHEN B < 44 THEN 'NURSE_APPROVE' WHEN B < 56 THEN 'SENDBACK_APPROVE'
                 WHEN B < 61 THEN 'MULTI_SENDBACK' WHEN B < 71 THEN 'PEND_INFO' WHEN B < 79 THEN 'MD_REFERRAL'
                 WHEN B < 87 THEN 'NURSE_DENY' WHEN B < 93 THEN 'INELIGIBLE' ELSE 'COORD_CANCEL' END AS PATHWAY
  FROM g),
c AS (
  SELECT p.*,
         IFF(PATHWAY = 'GOLD_AUTO',
             GET(ARRAY_CONSTRUCT('72148','93306','E0601','97110'), MOD(ABS(HASH(K,'cpt')), 4)),
             GET(ARRAY_CONSTRUCT('72148','74177','78815','J9271','97110','29881','E0601','93306'), MOD(ABS(HASH(K,'cpt')), 8)))::STRING AS CPT,
         CASE WHEN PATHWAY IN ('GOLD_AUTO','NURSE_APPROVE','INELIGIBLE') THEN 'COMPLETE'
              WHEN PATHWAY IN ('SENDBACK_APPROVE','MULTI_SENDBACK','PEND_INFO') THEN 'PARTIAL' ELSE 'NOT_MET' END AS EVIDENCE_PROFILE
  FROM p)
SELECT 'S' || LPAD(TO_VARCHAR(K + 1), 4, '0')                         AS SCENARIO_ID,
       K + 1                                                          AS SEQ,
       PATHWAY, CPT, EVIDENCE_PROFILE,
       CASE WHEN PATHWAY = 'GOLD_AUTO' THEN IFF(CPT = '93306', 'C05', 'C01')
            ELSE DECODE(CPT, '72148','C06', '74177','C03', '78815','C02', 'J9271','C02',
                             '97110','C04', '29881','C04', 'E0601','C07', '93306','C08') END AS CLINICIAN_ID,
       MOD(ABS(HASH(K,'urgent')), 100) < 10                           AS URGENT,
       'LH-' || LPAD(TO_VARCHAR(49213 + K), 7, '0')                   AS MRN,
       'MER-' || LPAD(TO_VARCHAR(IFF(PATHWAY = 'INELIGIBLE', 509000, 501100) + K), 8, '0') AS MEMBER_ID,
       'ORD-S' || LPAD(TO_VARCHAR(K + 1), 4, '0')                     AS ORDER_ID,
       DATEADD(minute, -MOD(ABS(HASH(K,'t')), 600), DATEADD(day, -MOD(K, 20), '2026-10-09 17:00:00'::TIMESTAMP_NTZ)) AS ORDERED_AT,
       CASE PATHWAY
         WHEN 'COORD_CANCEL' THEN ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('action','cancelled','comment','Does not meet criteria; discussed alternatives with ordering provider.'))
         WHEN 'SENDBACK_APPROVE' THEN ARRAY_CONSTRUCT(
              OBJECT_CONSTRUCT('action','sent_back','comment','Cite the specific chart notes for each unmet criterion and state any remaining gap explicitly.'),
              OBJECT_CONSTRUCT('action','approved','comment','Gaps acknowledged; submit with current documentation.'))
         WHEN 'MULTI_SENDBACK' THEN ARRAY_CONSTRUCT(
              OBJECT_CONSTRUCT('action','sent_back','comment','Cite the specific chart notes for each unmet criterion.'),
              OBJECT_CONSTRUCT('action','sent_back','comment','Summarize conservative care dates and duration in one line for the reviewer.'),
              OBJECT_CONSTRUCT('action','approved','comment','Submit.'))
         ELSE ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('action','approved','comment','Packet reviewed; submit to payer.')) END AS COORD_ACTIONS,
       DECODE(PATHWAY, 'NURSE_APPROVE','approved', 'SENDBACK_APPROVE','approved', 'MULTI_SENDBACK','approved',
                       'PEND_INFO','pend_info', 'MD_REFERRAL','refer_md', 'NURSE_DENY','denied', 'INELIGIBLE','denied') AS NURSE_ACTION,
       DECODE(PATHWAY, 'PEND_INFO','Please send documentation for the criteria marked unclear.',
                       'MD_REFERRAL','Criteria not met on submitted evidence; referring for physician review.',
                       'NURSE_DENY','Medical necessity criteria not met per policy.',
                       'INELIGIBLE','Member coverage terminated on date of service.',
                       'Criteria met per policy.') AS NURSE_COMMENT,
       DECODE(PATHWAY, 'COORD_CANCEL','CANCELLED', 'PEND_INFO','PENDED', 'MD_REFERRAL','PENDED',
                       'NURSE_DENY','DENIED', 'INELIGIBLE','DENIED', 'APPROVED') AS EXPECTED_STATUS,
       DECODE(PATHWAY, 'GOLD_AUTO','AUTO_APPROVE', 'COORD_CANCEL','NONE', 'NURSE_GATE') AS EXPECTED_PAYER_ROUTE
FROM c;

-- Patients for the corpus (re-runnable: replace the corpus range only)
DELETE FROM PATIENT WHERE MRN BETWEEN 'LH-0049213' AND 'LH-0050212';
INSERT INTO PATIENT (MRN, FIRST_NAME, LAST_NAME, BIRTH_DATE, PAYER_MEMBER_ID, PLAN_NAME)
WITH f AS (SELECT ARRAY_CONSTRUCT('Maria','James','Aisha','Wei','Olga','Diego','Hannah','Kofi','Elena','Raj','Sofia','Tom','Ines','Yuki','Ben',
                                  'Lena','Omar','Grace','Ivan','Nora','Amara','Lucas','Mei','Tariq','Zoe','Arjun','Chloe','Mateo','Fatima','Leo') a),
     l AS (SELECT ARRAY_CONSTRUCT('Alvarez','Chen','Okoro','Patel','Petrov','Rossi','Nguyen','Kaur','Larsen','Haddad','Novak','Brooks','Moreau',
                                  'Yamamoto','Ibrahim','Mensah','Kim','Fischer','Ortiz','Santos','Walsh','Bauer','Silva','Hughes','Ahmed','Kowalski','Reyes','Dubois','Murphy','Cohen') a)
SELECT s.MRN, GET(f.a, MOD(ABS(HASH(s.SEQ,'fn')), 30))::STRING, GET(l.a, MOD(ABS(HASH(s.SEQ,'ln')), 30))::STRING,
       DATEADD(day, -(7300 + MOD(ABS(HASH(s.SEQ,'dob')), 22000)), '2026-10-01'::DATE), s.MEMBER_ID, 'Meridian MA PPO'
FROM SIM_SCENARIO s, f, l;

-- Chart-note templates per CPT x evidence profile. Tokens: {W} symptom weeks, {T} therapy weeks,
-- {A} AHI, {P} PD-L1 %, {C} cycles, {X} single digit -- varied per scenario so notes aren't identical.
CREATE OR REPLACE TABLE SIM_NOTE_TEMPLATE (CPT STRING, PROFILE STRING, SEQ INT, DAYS_BEFORE INT, NOTE_TYPE STRING, TEXT STRING) AS
SELECT * FROM VALUES
 ('72148','COMPLETE',1,60,'Office visit','Low back pain radiating to the left leg for {W} weeks. Straight leg raise positive at 40 degrees. Start supervised physical therapy and NSAIDs.'),
 ('72148','COMPLETE',2,14,'PT progress note','Completed {T} weeks of supervised physical therapy and daily home exercise program with NSAIDs. Pain unchanged at 7/10, radicular symptoms persist in L5 distribution.'),
 ('72148','COMPLETE',3,1,'Office visit','Low back pain now {W} weeks despite {T} weeks of failed conservative therapy. Red flags assessed: no history of cancer, fever, weight loss or saddle anesthesia. New EHL weakness 4/5 and dorsal foot numbness. Ordering MRI lumbar spine without contrast; surgical consult if disc herniation confirmed.'),
 ('72148','PARTIAL',1,30,'Office visit','Low back pain for {W} weeks with intermittent left leg tingling. Started NSAIDs and referred to physical therapy.'),
 ('72148','PARTIAL',2,1,'Office visit','Back pain persists. Attended 3 weeks of physical therapy so far. Neurologic exam normal. Red flags reviewed and absent. Patient anxious and requests MRI.'),
 ('72148','NOT_MET',1,1,'Office visit','Acute low back pain for 2 weeks after lifting boxes. No neurologic deficits and no red flags. Conservative therapy not yet attempted. Patient requests MRI.'),
 ('74177','COMPLETE',1,1,'ED / GI clinic','Right lower quadrant pain for 2 days with fever 38.{X}C and WBC 1{X}.2. Rebound tenderness. Concern for complicated appendicitis versus abscess; CT abdomen and pelvis with contrast requested.'),
 ('74177','PARTIAL',1,1,'GI clinic','Diffuse abdominal pain for 3 days. Afebrile, labs pending. Rule out appendicitis.'),
 ('74177','NOT_MET',1,1,'GI clinic','Intermittent bloating for 6 months. Afebrile, normal CBC and CMP. No acute findings. Patient requests CT for reassurance.'),
 ('78815','COMPLETE',1,90,'Pathology','Excisional lymph node biopsy: diffuse large B-cell lymphoma, FDG-avid on baseline PET.'),
 ('78815','COMPLETE',2,1,'Oncology','DLBCL after {C} cycles of R-CHOP. Interim PET/CT skull base to mid-thigh to assess response and guide therapy.'),
 ('78815','PARTIAL',1,1,'Oncology','Enlarged cervical lymph nodes, suspected lymphoma. Biopsy scheduled next week. Requesting PET/CT for staging.'),
 ('78815','NOT_MET',1,1,'Oncology','Hodgkin lymphoma in complete remission for 3 years. Asymptomatic, normal exam. Annual surveillance PET/CT requested.'),
 ('J9271','COMPLETE',1,20,'Pathology','Lung adenocarcinoma, PD-L1 tumor proportion score {P} percent. EGFR, ALK and ROS1 negative on NGS.'),
 ('J9271','COMPLETE',2,1,'Oncology consult','Stage IV non-small cell lung cancer, ECOG 1. PD-L1 TPS {P} percent, no EGFR or ALK driver. Plan first-line pembrolizumab 200 mg every 3 weeks monotherapy per NCCN category 1.'),
 ('J9271','PARTIAL',1,1,'Oncology consult','Stage IV NSCLC, ECOG 1. EGFR negative; PD-L1 and ALK results pending. Plan pembrolizumab first line.'),
 ('J9271','NOT_MET',1,1,'Oncology consult','Stage IV NSCLC with EGFR exon 19 deletion. PD-L1 TPS 20 percent. Requesting pembrolizumab monotherapy.'),
 ('97110','COMPLETE',1,3,'Ortho clinic','Rotator cuff repair 6 weeks ago. Shoulder flexion 90 degrees, goal 160 degrees within 12 weeks; strength 3/5, goal 5/5.'),
 ('97110','COMPLETE',2,1,'PT plan of care','Plan of care: 12 visits supervised physical therapy for range of motion and strengthening with measurable goals. Signed by treating surgeon.'),
 ('97110','PARTIAL',1,1,'PT referral','Shoulder stiffness after rotator cuff repair. Refer to physical therapy. Plan of care not yet signed.'),
 ('97110','NOT_MET',1,1,'PT referral','Chronic stable knee osteoarthritis. Independent with home program, no new functional deficit. Requests ongoing maintenance therapy.'),
 ('29881','COMPLETE',1,70,'Ortho clinic','Medial knee pain with locking and catching for 4 months. McMurray positive. Start physical therapy.'),
 ('29881','COMPLETE',2,1,'Ortho clinic','MRI confirms bucket-handle medial meniscus tear. Failed {T} weeks of physical therapy with persistent mechanical locking. Recommend arthroscopic partial meniscectomy.'),
 ('29881','PARTIAL',1,1,'Ortho clinic','Knee catching for 6 weeks, MRI shows medial meniscus tear. Physical therapy started 3 weeks ago. Requests arthroscopy.'),
 ('29881','NOT_MET',1,1,'Ortho clinic','Kellgren-Lawrence grade 3 knee osteoarthritis with degenerative meniscal fraying. No locking or catching. Requests arthroscopic debridement.'),
 ('E0601','COMPLETE',1,40,'Sleep medicine','Face-to-face evaluation: loud snoring, witnessed apneas, Epworth 15. Ordered polysomnography.'),
 ('E0601','COMPLETE',2,1,'Sleep study','Polysomnography AHI {A} events per hour, oxygen nadir 8{X} percent. Obstructive sleep apnea. Prescribe CPAP with 90-day compliance follow-up.'),
 ('E0601','PARTIAL',1,1,'Sleep study','Home sleep test AHI 9 events per hour. Symptoms not documented and no prior face-to-face visit on file. Prescribe CPAP.'),
 ('E0601','NOT_MET',1,1,'Sleep study','Home sleep test AHI 3 events per hour, normal study. Patient requests CPAP for snoring.'),
 ('93306','COMPLETE',1,1,'Cardiology','Exertional dyspnea and new systolic murmur grade 3/6 at right upper sternal border. Evaluate for aortic stenosis with complete transthoracic echocardiogram.'),
 ('93306','PARTIAL',1,1,'Cardiology','Mild fatigue. Soft murmur noted, unclear if new. Requesting echocardiogram.'),
 ('93306','NOT_MET',1,1,'Cardiology','Asymptomatic, normal exam, no murmur. Normal echocardiogram 6 months ago. Requests repeat screening echo.');

DELETE FROM CLINICAL_NOTE WHERE NOTE_ID LIKE 'SN-%';
INSERT INTO CLINICAL_NOTE (NOTE_ID, MRN, CLINICIAN_ID, NOTE_DATE, NOTE_TYPE, CPT_CONTEXT, NOTE_TEXT)
SELECT 'SN-' || s.SCENARIO_ID || '-' || t.SEQ, s.MRN, s.CLINICIAN_ID, DATEADD(day, -t.DAYS_BEFORE, s.ORDERED_AT::DATE), t.NOTE_TYPE, s.CPT,
       REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(t.TEXT,
         '{W}', TO_VARCHAR(8 + MOD(ABS(HASH(s.SEQ,'w')), 9))),
         '{T}', TO_VARCHAR(6 + MOD(ABS(HASH(s.SEQ,'tw')), 5))),
         '{A}', TO_VARCHAR(16 + MOD(ABS(HASH(s.SEQ,'a')), 30))),
         '{P}', TO_VARCHAR(50 + MOD(ABS(HASH(s.SEQ,'p')), 41))),
         '{C}', TO_VARCHAR(2 + MOD(ABS(HASH(s.SEQ,'c')), 3))),
         '{X}', TO_VARCHAR(1 + MOD(ABS(HASH(s.SEQ,'x')), 8)))
FROM SIM_SCENARIO s JOIN SIM_NOTE_TEMPLATE t ON t.CPT = s.CPT AND t.PROFILE = s.EVIDENCE_PROFILE;

DELETE FROM ORDER_REQUEST WHERE ORDER_ID LIKE 'ORD-S%';
INSERT INTO ORDER_REQUEST (ORDER_ID, MRN, CLINICIAN_ID, CPT, ICD10, ORDERED_AT, DTR_ANSWERS, URGENT)
SELECT ORDER_ID, MRN, CLINICIAN_ID, CPT,
       DECODE(CPT, '72148',ARRAY_CONSTRUCT('M54.51','M54.16'), '74177',ARRAY_CONSTRUCT('R10.31'), '78815',ARRAY_CONSTRUCT('C83.30'),
                   'J9271',ARRAY_CONSTRUCT('C34.90'), '97110',ARRAY_CONSTRUCT('M75.101','Z98.890'), '29881',ARRAY_CONSTRUCT('S83.241A'),
                   'E0601',ARRAY_CONSTRUCT('G47.33'), '93306',ARRAY_CONSTRUCT('R01.1','R06.09')),
       ORDERED_AT, OBJECT_CONSTRUCT('source','simulation','scenario',SCENARIO_ID), URGENT
FROM SIM_SCENARIO;

-- Pick up the new notes in the evidence search service now instead of waiting for TARGET_LAG
ALTER CORTEX SEARCH SERVICE <% PA_DB %>.AI.CHART_EVIDENCE_SEARCH REFRESH;

-- Simulator run log + expected-vs-actual report
USE SCHEMA <% PA_DB %>.WORKFLOW;
CREATE TABLE IF NOT EXISTS SIM_RUN (
  SCENARIO_ID STRING, RUN_LABEL STRING, CASE_ID STRING, CLAIM_ID STRING, COORD_STEP INT DEFAULT 0,
  LAST_COORD_AT TIMESTAMP_NTZ, NURSE_DONE BOOLEAN DEFAULT FALSE, PAYER_ROUTE STRING, FINAL_STATUS STRING,
  NOTE STRING, STARTED_AT TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(), FINISHED_AT TIMESTAMP_NTZ);

CREATE OR REPLACE VIEW SIM_RESULTS AS
SELECT r.RUN_LABEL, s.SCENARIO_ID, s.PATHWAY, s.CPT, s.EVIDENCE_PROFILE, s.URGENT, r.CASE_ID, r.CLAIM_ID,
       c.READINESS, s.EXPECTED_STATUS, COALESCE(r.FINAL_STATUS, c.STATUS) AS ACTUAL_STATUS,
       s.EXPECTED_PAYER_ROUTE, COALESCE(r.PAYER_ROUTE, 'NONE') AS ACTUAL_PAYER_ROUTE,
       (s.EXPECTED_STATUS = r.FINAL_STATUS) AS STATUS_MATCH,
       (s.EXPECTED_PAYER_ROUTE = COALESCE(r.PAYER_ROUTE, 'NONE')) AS ROUTE_MATCH,
       DATEDIFF(second, r.STARTED_AT, r.FINISHED_AT) AS E2E_SECONDS, r.NOTE
FROM SIM_RUN r JOIN <% PA_DB %>.CLINICAL.SIM_SCENARIO s USING (SCENARIO_ID)
LEFT JOIN PA_CASE c ON c.CASE_ID = r.CASE_ID;
