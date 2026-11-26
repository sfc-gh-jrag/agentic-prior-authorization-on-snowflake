-- Provider orchestration objects for the PA_PACKET_ORCHESTRATOR Cortex Workflow automation.
-- The automation can only reach Snowflake (ctx.query), so it writes run steps and the PAS outbox
-- here; pa-hub-api mirrors them into Snowflake Postgres (run_step + NOTIFY) and relays the outbox.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.WORKFLOW;

CREATE TABLE IF NOT EXISTS PA_CASE (
  CASE_ID STRING PRIMARY KEY, ORDER_ID STRING, MRN STRING, MEMBER_ID STRING, PATIENT_NAME STRING,
  CPT STRING, SERVICE STRING, POLICY_ID STRING, CLINICIAN STRING, NPI STRING, URGENT BOOLEAN,
  STATUS STRING DEFAULT 'NEW', RUN_ID STRING, READINESS NUMBER, PAYER_REF STRING,
  DECISION STRING, DECISION_NOTE STRING,
  CREATED_AT TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(), UPDATED_AT TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP());

CREATE TABLE IF NOT EXISTS RUN_STEP (
  CASE_ID STRING, STEP STRING, AGENT STRING, KIND STRING, STATE STRING, OUTPUT VARIANT,
  TOOLS ARRAY, CONFIDENCE FLOAT, TOKENS NUMBER, STARTED_AT TIMESTAMP_NTZ, FINISHED_AT TIMESTAMP_NTZ,
  UPDATED_AT TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP());

CREATE TABLE IF NOT EXISTS PA_OUTBOX (
  MSG_ID NUMBER AUTOINCREMENT, CASE_ID STRING, KIND STRING, PAYLOAD VARIANT,
  STATUS STRING DEFAULT 'PENDING', ATTEMPTS NUMBER DEFAULT 0, LAST_ERROR STRING,
  CREATED_AT TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP(), SENT_AT TIMESTAMP_NTZ);

-- Payer policy criteria as seen by the provider. deploy re-points this view at the VBC share
-- (PA_VBC.VBC.POLICY_CRITERIA) once the payer share is mounted; until then it uses the seed.
CREATE TABLE IF NOT EXISTS POLICY_CRITERIA_SEED (POLICY_ID STRING, CPT STRING, TITLE STRING, VERSION STRING, CRITERIA ARRAY, POLICY_TEXT STRING);
-- Mirrors the payer's MEDICAL_POLICY (payer/sql/10_data.sql) for all 8 catalog services.
MERGE INTO POLICY_CRITERIA_SEED t USING (
  SELECT 'LBP-04' POLICY_ID, '72148' CPT, 'Advanced imaging for low back pain' TITLE, '2026.2' VERSION,
    ARRAY_CONSTRUCT(
      OBJECT_CONSTRUCT('id','C1','text','Low back pain duration of at least 6 weeks'),
      OBJECT_CONSTRUCT('id','C2','text','At least 6 weeks of conservative therapy (PT, NSAIDs, home exercise) has failed'),
      OBJECT_CONSTRUCT('id','C3','text','Red flags assessed and documented'),
      OBJECT_CONSTRUCT('id','C4','text','New or progressive neurologic deficit OR candidate for intervention')) CRITERIA,
    'MRI of the lumbar spine is medically necessary when low back pain has persisted at least 6 weeks AND the member has failed at least 6 weeks of conservative therapy including physical therapy, NSAIDs or a documented home exercise program, AND red flags have been assessed.' POLICY_TEXT
  UNION ALL SELECT 'GI-08','74177','CT abdomen and pelvis','2026.1',
    ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Acute abdominal pain with fever or leukocytosis'), OBJECT_CONSTRUCT('id','C2','text','Suspected abscess, perforation or complicated appendicitis')),
    'CT of the abdomen and pelvis with contrast is medically necessary for acute abdominal pain with fever or leukocytosis when abscess, perforation or complicated appendicitis is suspected.'
  UNION ALL SELECT 'ONC-02','78815','PET/CT oncologic imaging','2026.1',
    ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Biopsy-proven FDG-avid malignancy'), OBJECT_CONSTRUCT('id','C2','text','Initial staging, interim or end-of-therapy response assessment')),
    'PET/CT is medically necessary for biopsy-proven FDG-avid malignancy for initial staging, interim response assessment after 2 to 4 cycles, or end-of-therapy evaluation.'
  UNION ALL SELECT 'ONC-19','J9271','Pembrolizumab','2026.3',
    ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','FDA-approved or NCCN 1/2A indication'), OBJECT_CONSTRUCT('id','C2','text','PD-L1 TPS at least 50 percent for first-line NSCLC monotherapy'), OBJECT_CONSTRUCT('id','C3','text','No EGFR or ALK driver mutation')),
    'Pembrolizumab monotherapy is covered first-line for metastatic or stage III unresectable NSCLC when PD-L1 TPS is at least 50 percent and there is no EGFR or ALK aberration, with ECOG 0 to 2.'
  UNION ALL SELECT 'REH-03','97110','Outpatient physical therapy','2026.1',
    ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Functional deficit with measurable goals'), OBJECT_CONSTRUCT('id','C2','text','Plan of care signed by treating provider')),
    'Outpatient physical therapy is covered up to 12 visits per episode with a functional deficit, measurable goals and a signed plan of care.'
  UNION ALL SELECT 'ORTHO-11','29881','Knee arthroscopy with meniscectomy','2026.2',
    ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','Mechanical symptoms (locking, catching)'), OBJECT_CONSTRUCT('id','C2','text','MRI-confirmed meniscal tear'), OBJECT_CONSTRUCT('id','C3','text','At least 6 weeks failed conservative therapy')),
    'Arthroscopic meniscectomy is medically necessary with mechanical symptoms, MRI-confirmed meniscal tear, and failure of at least 6 weeks of conservative therapy. Not covered for degenerative tears with osteoarthritis alone.'
  UNION ALL SELECT 'DME-02','E0601','CPAP for obstructive sleep apnea','2026.1',
    ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','AHI at least 15, or AHI 5-14 with symptoms'), OBJECT_CONSTRUCT('id','C2','text','Face-to-face evaluation before sleep test')),
    'CPAP is covered when polysomnography shows AHI of at least 15, or 5 to 14 with documented symptoms, following a face-to-face clinical evaluation.'
  UNION ALL SELECT 'CARD-05','93306','Transthoracic echocardiogram','2026.1',
    ARRAY_CONSTRUCT(OBJECT_CONSTRUCT('id','C1','text','New murmur, symptoms of heart failure, or suspected valvular disease')),
    'Complete transthoracic echocardiography is medically necessary for a new murmur, symptoms suggestive of heart failure, or suspected valvular heart disease.'
) s ON t.POLICY_ID = s.POLICY_ID
WHEN MATCHED THEN UPDATE SET CPT = s.CPT, TITLE = s.TITLE, VERSION = s.VERSION, CRITERIA = s.CRITERIA, POLICY_TEXT = s.POLICY_TEXT
WHEN NOT MATCHED THEN INSERT VALUES (s.POLICY_ID, s.CPT, s.TITLE, s.VERSION, s.CRITERIA, s.POLICY_TEXT);
CREATE OR REPLACE VIEW V_POLICY_CRITERIA AS SELECT * FROM POLICY_CRITERIA_SEED;


GRANT SELECT, INSERT, UPDATE ON TABLE PA_CASE TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE RUN_STEP TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT, INSERT, UPDATE ON TABLE PA_OUTBOX TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON VIEW V_POLICY_CRITERIA TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON TABLE POLICY_CRITERIA_SEED TO ROLE <% PA_APP_ROLE %>;
GRANT READ ON STAGE <% PA_DB %>.CLINICAL.CHART_DOCS TO ROLE <% PA_APP_ROLE %>;
