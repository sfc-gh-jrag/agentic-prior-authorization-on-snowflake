-- Agentic PA Composer data model (spec: docs/superpowers/specs/2026-10-27-agentic-pa-composer-design.md §5).
-- Additive and idempotent: runs after 10_data.sql (which recreates ORDER_REQUEST) and 40_workflow.sql.
-- Order status follows FHIR ServiceRequest: draft at sign, active / on-hold while auth is pending. Never 'completed'.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.CLINICAL;

ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS STATUS STRING;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS SIGNED_AT TIMESTAMP_NTZ;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS PERFORMER_NPI STRING;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS FACILITY_NPI STRING;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS SERVICE_START DATE;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS SERVICE_END DATE;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS CRD_RESULT VARIANT;

ALTER TABLE PATIENT ADD COLUMN IF NOT EXISTS GROUP_NUMBER STRING;
UPDATE PATIENT SET GROUP_NUMBER = 'GRP-' || LPAD(TO_VARCHAR(7100 + MOD(ABS(HASH(MRN)), 40)), 5, '0')
 WHERE GROUP_NUMBER IS NULL;

-- Demo orders. ORD-90001 = the LBP-04 hero case (questionnaire 7/9 -> Lane B);
-- ORD-95002 = echo with complete documentation (Lane A candidate; new ID - ORD-90002 is an existing urgent
--             pembrolizumab order, so it only gets its own ONC-19 CRD card here);
-- ORD-90003 = existing acute LBP order (LH-0048221), no conservative therapy (gaps -> Lane B).
MERGE INTO ORDER_REQUEST t USING (
  SELECT 'ORD-90001' ORDER_ID, 'LH-0048213' MRN, 'C01' CLINICIAN_ID, '72148' CPT,
         ARRAY_CONSTRUCT('M54.51','M54.16') ICD10, '2026-09-02 10:14:00'::TIMESTAMP_NTZ ORDERED_AT,
         PARSE_JSON('{"lbp_duration_weeks":11,"conservative_therapy_weeks":4,"red_flags":"none","neuro_deficit":"EHL weakness 4/5"}') DTR_ANSWERS,
         FALSE URGENT, 'on-hold' STATUS, '2026-09-02 10:16:00'::TIMESTAMP_NTZ SIGNED_AT,
         '1467583921' PERFORMER_NPI, '1902837465' FACILITY_NPI, '2026-09-09'::DATE SERVICE_START, '2026-12-08'::DATE SERVICE_END,
         PARSE_JSON('{"hook":"order-sign","coverage":"covered","pa_needed":"auth-needed","doc_needed":"clinical","policy_id":"LBP-04","questionnaire":"LBP-04"}') CRD_RESULT
  UNION ALL
  SELECT 'ORD-95002','LH-0048217','C05','93306', ARRAY_CONSTRUCT('R01.1','R06.09'), '2026-09-16 09:40:00'::TIMESTAMP_NTZ,
         PARSE_JSON('{"new_murmur":"grade 3/6 systolic","symptoms":"exertional dyspnea"}'),
         FALSE, 'on-hold', '2026-09-16 09:42:00'::TIMESTAMP_NTZ,
         '1265019384', '1902837465', '2026-09-23'::DATE, '2026-12-22'::DATE,
         PARSE_JSON('{"hook":"order-sign","coverage":"covered","pa_needed":"auth-needed","doc_needed":"clinical","policy_id":"CARD-05","questionnaire":"CARD-05"}')
  UNION ALL
  SELECT 'ORD-90002','LH-0048214','C02','J9271', ARRAY_CONSTRUCT('C34.90'), '2026-10-09 08:10:00'::TIMESTAMP_NTZ,
         NULL, TRUE, 'on-hold', '2026-10-09 08:12:00'::TIMESTAMP_NTZ,
         '1588902341', '1902837465', '2026-10-13'::DATE, '2027-01-11'::DATE,
         PARSE_JSON('{"hook":"order-sign","coverage":"covered","pa_needed":"auth-needed","doc_needed":"clinical","policy_id":"ONC-19","questionnaire":"ONC-19"}')
  UNION ALL
  SELECT 'ORD-90003','LH-0048221','C01','72148', ARRAY_CONSTRUCT('M54.50'), '2026-09-22 14:05:00'::TIMESTAMP_NTZ,
         PARSE_JSON('{"lbp_duration_weeks":2,"conservative_therapy_weeks":0,"red_flags":"none"}'),
         FALSE, 'on-hold', '2026-09-22 14:07:00'::TIMESTAMP_NTZ,
         '1467583921', '1902837465', '2026-09-29'::DATE, '2026-12-28'::DATE,
         PARSE_JSON('{"hook":"order-sign","coverage":"covered","pa_needed":"auth-needed","doc_needed":"clinical","policy_id":"LBP-04","questionnaire":"LBP-04"}')
) s ON t.ORDER_ID = s.ORDER_ID
WHEN MATCHED THEN UPDATE SET STATUS = s.STATUS, SIGNED_AT = s.SIGNED_AT, PERFORMER_NPI = s.PERFORMER_NPI,
  FACILITY_NPI = s.FACILITY_NPI, SERVICE_START = s.SERVICE_START, SERVICE_END = s.SERVICE_END, CRD_RESULT = s.CRD_RESULT
WHEN NOT MATCHED THEN INSERT (ORDER_ID, MRN, CLINICIAN_ID, CPT, ICD10, ORDERED_AT, DTR_ANSWERS, URGENT, STATUS, SIGNED_AT,
  PERFORMER_NPI, FACILITY_NPI, SERVICE_START, SERVICE_END, CRD_RESULT)
  VALUES (s.ORDER_ID, s.MRN, s.CLINICIAN_ID, s.CPT, s.ICD10, s.ORDERED_AT, s.DTR_ANSWERS, s.URGENT, s.STATUS, s.SIGNED_AT,
  s.PERFORMER_NPI, s.FACILITY_NPI, s.SERVICE_START, s.SERVICE_END, s.CRD_RESULT);

-- DTR Questionnaire per payer policy. CQL_EXPR documents the prepopulation rule; LCD_REF stays NULL until
-- the CMS LCD mapping is verified (spec §9.2).
-- ITEM_TYPE follows FHIR Questionnaire.item.type: 'attachment' items are how a payer's DTR form asks for supporting
-- documents (DTR spec §10.4: "the 'attachment' question type can be used"). A policy whose form has no required
-- attachment items can be decided on the questionnaire answers alone -- the triage gate reads it from here.
CREATE TABLE IF NOT EXISTS QUESTIONNAIRE (
  POLICY_ID STRING, ITEM_ID STRING, SEQ NUMBER, TEXT STRING, REQUIRED BOOLEAN, CRITERION_ID STRING,
  CQL_EXPR STRING, LCD_REF STRING);
ALTER TABLE QUESTIONNAIRE ADD COLUMN IF NOT EXISTS ITEM_TYPE STRING;   -- boolean | integer | string | attachment
MERGE INTO QUESTIONNAIRE t USING (
  SELECT * FROM VALUES
   ('LBP-04','q1',1,'Duration of low back pain (weeks)',TRUE,'C1','DurationWeeks([Condition: "Low back pain"])',NULL,'integer'),
   ('LBP-04','q2',2,'Radicular symptoms present?',TRUE,'C4','Exists([Observation: "Straight leg raise"] O where O.value = positive)',NULL,'boolean'),
   ('LBP-04','q3',3,'Weeks of supervised physical therapy',TRUE,'C2','Sum([Procedure: "Physical therapy"].weeks)',NULL,'integer'),
   ('LBP-04','q4',4,'NSAID trial documented (weeks)',TRUE,'C2','DurationWeeks([MedicationStatement: "NSAID"])',NULL,'integer'),
   ('LBP-04','q5',5,'Home exercise program documented?',FALSE,'C2','Exists([DocumentReference: "Home exercise log"])',NULL,'boolean'),
   ('LBP-04','q6',6,'Red flags assessed (cauda equina, cancer, infection, fracture)',TRUE,'C3','Exists([Observation: "Red flag review"])',NULL,'boolean'),
   ('LBP-04','q7',7,'New or progressive neurologic deficit',TRUE,'C4','Exists([Observation: "Motor strength"] O where O.value < 5)',NULL,'boolean'),
   ('LBP-04','q8',8,'Prior lumbar imaging in last 12 months',FALSE,NULL,'Exists([ImagingStudy: "Lumbar"] I where I.started during 12 months)',NULL,'boolean'),
   ('LBP-04','q9',9,'Candidate for surgery or injection if imaging positive',TRUE,'C4',NULL,NULL,'boolean'),
   ('LBP-04','q10',10,'Attach physical therapy documentation (progress notes or discharge summary)',TRUE,'C2','[DocumentReference: "Physical therapy note"]',NULL,'attachment'),
   ('LBP-04','q11',11,'Attach prior lumbar imaging report, if performed',FALSE,NULL,'[DiagnosticReport: "Lumbar imaging"]',NULL,'attachment'),
   ('CARD-05','q1',1,'New murmur documented',TRUE,'C1','Exists([Observation: "Heart murmur"])',NULL,'boolean'),
   ('CARD-05','q2',2,'Symptoms of heart failure or valvular disease',TRUE,'C1','Exists([Condition: "Dyspnea"])',NULL,'boolean'),
   ('CARD-05','q3',3,'Prior echocardiogram in last 12 months',FALSE,NULL,'Exists([Procedure: "Echocardiogram"] P where P.performed during 12 months)',NULL,'boolean'),
   ('ONC-19','q1',1,'Histology and stage',TRUE,'C1','[Condition: "Lung cancer"].stage',NULL,'string'),
   ('ONC-19','q2',2,'PD-L1 tumor proportion score (%)',TRUE,'C1','[Observation: "PD-L1 TPS"].value',NULL,'integer'),
   ('ONC-19','q3',3,'Attach pathology report',TRUE,'C1','[DiagnosticReport: "Surgical pathology"]',NULL,'attachment'),
   ('ONC-19','q4',4,'Attach PD-L1 assay report',TRUE,'C1','[DiagnosticReport: "PD-L1 IHC"]',NULL,'attachment')
  AS v(POLICY_ID, ITEM_ID, SEQ, TEXT, REQUIRED, CRITERION_ID, CQL_EXPR, LCD_REF, ITEM_TYPE)
) s ON t.POLICY_ID = s.POLICY_ID AND t.ITEM_ID = s.ITEM_ID
WHEN MATCHED THEN UPDATE SET SEQ = s.SEQ, TEXT = s.TEXT, REQUIRED = s.REQUIRED, CRITERION_ID = s.CRITERION_ID, CQL_EXPR = s.CQL_EXPR,
  ITEM_TYPE = s.ITEM_TYPE
WHEN NOT MATCHED THEN INSERT (POLICY_ID, ITEM_ID, SEQ, TEXT, REQUIRED, CRITERION_ID, CQL_EXPR, LCD_REF, ITEM_TYPE)
  VALUES (s.POLICY_ID, s.ITEM_ID, s.SEQ, s.TEXT, s.REQUIRED, s.CRITERION_ID, s.CQL_EXPR, s.LCD_REF, s.ITEM_TYPE);

-- Prepopulated answers with their source note (citation). A missing row = unanswered item.
-- Attachment items are answered by a DOCUMENT_ATTACHMENT row: SOURCE_DOC holds its RELATIVE_PATH.
CREATE TABLE IF NOT EXISTS QUESTIONNAIRE_RESPONSE (
  ORDER_ID STRING, ITEM_ID STRING, ANSWER VARIANT, SOURCE_DOC STRING, SOURCE_SPAN STRING, ANSWERED_BY STRING);
DELETE FROM QUESTIONNAIRE_RESPONSE WHERE ORDER_ID IN ('ORD-90001','ORD-90002','ORD-90003','ORD-95002');
INSERT INTO QUESTIONNAIRE_RESPONSE
SELECT ORDER_ID, ITEM_ID, PARSE_JSON(ANSWER), SOURCE_DOC, SOURCE_SPAN, 'CQL' FROM VALUES
 -- ORD-90001: 7 of 9 answered (q8 prior imaging and q9 intervention candidacy unanswered)
 ('ORD-90001','q1','11','N-0003','Low back pain now 11 weeks'),
 ('ORD-90001','q2','true','N-0001','Straight leg raise positive on the left at 40 degrees'),
 ('ORD-90001','q3','4','N-0002','session 8 of 8 ... over 4 weeks'),
 ('ORD-90001','q4','6','N-0003','6 weeks NSAIDs'),
 ('ORD-90001','q5','true','N-0004','home exercise program continued daily for 3 weeks'),
 ('ORD-90001','q6','true','N-0003','Red flags reviewed'),
 ('ORD-90001','q7','true','N-0003','EHL weakness 4/5'),
 ('ORD-90001','q10','"PT discharge summary"','LH-0048213/2026-08-11_pt_discharge_summary.pdf','Physical Therapy Discharge Summary'),
 ('ORD-90001','q11','"Lumbar radiograph report"','LH-0048213/2026-07-20_xray_lumbar_outside.pdf','Radiograph Lumbar Spine, 2 views'),
 -- ORD-90002: urgent oncology; pathology and PD-L1 reports are not yet in the chart (attachments unmet)
 -- ORD-95002: all 3 answered
 ('ORD-95002','q1','true','N-0008','new systolic murmur grade 3/6'),
 ('ORD-95002','q2','true','N-0008','Exertional dyspnea'),
 ('ORD-95002','q3','false','N-0008','no prior echocardiogram referenced'),
 -- ORD-90003: 3 of 9 answered, conservative therapy absent
 ('ORD-90003','q1','2','N-0012','Acute low back pain for 2 weeks'),
 ('ORD-90003','q3','0','N-0012','Conservative therapy not yet attempted'),
 ('ORD-90003','q6','true','N-0012','no red flags')
AS v(ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN);

GRANT SELECT ON TABLE QUESTIONNAIRE TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT, INSERT, UPDATE ON TABLE QUESTIONNAIRE_RESPONSE TO ROLE <% PA_APP_ROLE %>;

USE SCHEMA <% PA_DB %>.WORKFLOW;
ALTER TABLE PA_CASE ADD COLUMN IF NOT EXISTS LANE STRING;            -- 'A_AUTOMATED' | 'B_SUPERVISED'
ALTER TABLE PA_CASE ADD COLUMN IF NOT EXISTS SENDBACK_COUNT NUMBER;  -- persisted, survives resume; NULL = 0 (DEFAULT breaks IF NOT EXISTS reruns)

CREATE TABLE IF NOT EXISTS TRIAGE_DECISION (
  CASE_ID STRING, ORDER_ID STRING, PATH STRING,          -- 'rest' (AI Gateway System One) | 'gate_only'
  PROBS VARIANT, GATE_CHECKS VARIANT, LANE STRING, LATENCY_MS NUMBER,
  DECIDED_AT TIMESTAMP_NTZ DEFAULT CURRENT_TIMESTAMP());
GRANT SELECT, INSERT ON TABLE TRIAGE_DECISION TO ROLE <% PA_APP_ROLE %>;

-- Supporting documents attached to each order (PDFs from provider/docs/generate_chart_docs.py, uploaded to
-- @CLINICAL.CHART_DOCS/<MRN>/ by deploy.sh). Regenerate this block from docs_manifest.csv if documents change.
USE SCHEMA <% PA_DB %>.CLINICAL;
CREATE OR REPLACE TABLE DOCUMENT_ATTACHMENT (ORDER_ID STRING, MRN STRING, RELATIVE_PATH STRING, DOC_TYPE STRING,
  DOC_DATE DATE, SOURCE STRING, AUTHOR STRING, TITLE STRING) AS
SELECT * FROM VALUES
 ('ORD-90001','LH-0048213','LH-0048213/2026-09-02_office_visit_shah.pdf','Progress note','2026-09-02','Lakeside Health Family Medicine','Priya Shah, MD (NPI 1467583921)','Office Visit - Low Back Pain Follow-up'),
 ('ORD-90001','LH-0048213','LH-0048213/2026-08-11_pt_discharge_summary.pdf','PT discharge summary','2026-08-11','Northside Physical Therapy','Daniel Reyes, PT, DPT','Physical Therapy Discharge Summary'),
 ('ORD-90001','LH-0048213','LH-0048213/2026-07-20_xray_lumbar_outside.pdf','Imaging report','2026-07-20','Riverbend Imaging Center (outside record)','Helen Marsh, MD - Radiology','Radiograph Lumbar Spine, 2 views'),
 ('ORD-90001','LH-0048213','LH-0048213/2026-09-02_medication_history.pdf','Medication history','2026-09-02','Lakeside Health Pharmacy Services','EHR medication reconciliation','Medication History - Analgesic Trials'),
 ('ORD-90001','LH-0048213','LH-0048213/2026-09-02_home_exercise_log.pdf','Patient-reported log','2026-09-02','Lakeside Health Patient Portal','Patient-entered, reviewed by P. Shah, MD','Home Exercise Program Log'),
 ('ORD-95002','LH-0048217','LH-0048217/2026-09-16_cardiology_consult_kim.pdf','Consult note','2026-09-16','Lakeside Health Cardiology','R. Kim, MD (NPI 1265019384)','Cardiology Consultation'),
 ('ORD-95002','LH-0048217','LH-0048217/2026-09-16_ecg_report.pdf','Diagnostic report','2026-09-16','Lakeside Health Cardiology','R. Kim, MD','12-lead ECG'),
 ('ORD-90003','LH-0048221','LH-0048221/2026-09-22_urgent_care_note.pdf','Urgent care note','2026-09-22','Lakeside Health Urgent Care','Priya Shah, MD','Urgent Care Visit - Acute Low Back Pain');
GRANT SELECT ON TABLE DOCUMENT_ATTACHMENT TO ROLE <% PA_APP_ROLE %>;
