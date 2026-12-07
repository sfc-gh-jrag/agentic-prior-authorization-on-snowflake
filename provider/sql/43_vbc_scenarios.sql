-- Demo routing patterns beyond the 42_order_model.sql orders. Runs after 42_order_model.sql. Idempotent.
--
-- Route                       Order       Patient          Why
-- CRD: no prior auth          ORD-95106   Sofia Marchetti  Lumbar X-ray. CRD returns 'no-auth' at order-sign; DTR never
--                                                          launches, so pre-submission validation and triage never run.
-- Fix before submit           ORD-90003   Omar Larsen      (42) Another organisation already holds an approved MRI auth for
--                                                          the same window. Visible only in the payer share (AUTH_ON_FILE).
--                             ORD-95103   Kwame Asante     Echo already paid at an outside cardiology practice on
--                                                          2026-06-10; CARD-05 allows 1 per 12 months (CLAIM_HISTORY).
-- Automated Agentic Flow      ORD-95002   Elena Petrov     (42) Echo, CARD-05 form has no attachment items, 3/3 cited.
--                             ORD-95102   Olga Varga       PT x12 after knee replacement. REH-03 form has no attachment
--                                                          items, 3/3 cited; 4 pre-op prehab visits (separate episode), 16 of 20 remain.
-- Supervised Agentic Flow     ORD-90001   Maria Lopez      (42) Lumbar MRI. LBP-04 form requires a PT-documentation
--                                                          attachment; 2 required questions unanswered.
--                             ORD-90002   (42)             Urgent pembrolizumab. ONC-19 requires pathology + PD-L1 report
--                                                          attachments, not yet in the chart.
--                             ORD-95105   Aisha Rahman     Echo. Questionnaire-only and every answer cites N-0105, so triage
--                                                          routes Automated. CARD-05 C1 needs a NEW murmur OR symptoms; N-0105
--                                                          has a murmur unchanged since 2019 and the patient denies symptoms,
--                                                          contradicting the EHR's auto-filled q2 -> C1 not met -> Supervised,
--                                                          where the coordinator attaches the pre-op nursing intake from the
--                                                          chart (generate_chart_docs.py HELD) against C1.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.CLINICAL;

-- Retired scenario orders from earlier drafts (no-op on a fresh deploy).
DELETE FROM QUESTIONNAIRE_RESPONSE WHERE ORDER_ID IN ('ORD-95101','ORD-95104');
DELETE FROM ORDER_REQUEST WHERE ORDER_ID IN ('ORD-95101','ORD-95104');
DELETE FROM CLINICAL_NOTE WHERE NOTE_ID IN ('N-0101','N-0104');
DROP TABLE IF EXISTS FACILITY;

-- The base generator (10_data) cycles 20 names; give the scenario patients unique names.
UPDATE PATIENT p SET FIRST_NAME = v.F, LAST_NAME = v.L
FROM (SELECT * FROM VALUES ('LH-0048225','Olga','Varga'), ('LH-0048234','Kwame','Asante'),
      ('LH-0048243','Sofia','Marchetti'), ('LH-0048239','Aisha','Rahman')
      AS t(MRN, F, L)) v
WHERE p.MRN = v.MRN;

ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS UNITS NUMBER;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS PLACE_OF_SERVICE STRING;   -- CMS POS code

-- Lumbar X-ray: a service the payer does not require prior auth for.
MERGE INTO SERVICE_CATALOG t USING (SELECT '72100' CPT, 'X-ray lumbar spine, 2-3 views' SERVICE, NULL POLICY_ID, 'Imaging' CATEGORY) s
ON t.CPT = s.CPT
WHEN NOT MATCHED THEN INSERT VALUES (s.CPT, s.SERVICE, s.POLICY_ID, s.CATEGORY);

-- Supporting chart notes (cited by the questionnaire answers below).
MERGE INTO CLINICAL_NOTE t USING (
  SELECT * FROM VALUES
   ('N-0102','LH-0048225','C04','2026-10-06'::DATE,'Ortho clinic','97110','Six weeks after right total knee arthroplasty. Baseline: knee flexion 85 degrees, extension lag 10 degrees, quadriceps strength 3+/5, LEFS 31/80, TUG 14 s. Measurable goals by 2026-11-17 (6 weeks): flexion 115 degrees, quadriceps 4+/5, LEFS 55/80, independent reciprocal stairs. Plan of care for 12 PT visits reviewed and signed today by the treating surgeon, Dr. A. Mensah (NPI 1730284956). Pre-operative prehab (4 visits at Riverside Rehab, 2026-07-20 to 08-10) was a separate episode; this post-operative episode starts today.'),
   ('N-0103','LH-0048234','C05','2026-10-07'::DATE,'Cardiology','93306','Known moderate aortic stenosis followed elsewhere. Worsening exertional dyspnea. Prior imaging not available in our system. Order complete TTE.'),
   ('N-0105','LH-0048239','C05','2026-10-09'::DATE,'Pre-operative','93306','Pre-operative cardiovascular evaluation before elective hernia repair. Grade 2/6 soft systolic murmur at the left sternal border, documented since 2019 and unchanged. Cardiopulmonary symptom review deferred to the pre-operative nursing intake. No prior echocardiogram referenced.'),
   ('N-0106','LH-0048243','C01','2026-10-08'::DATE,'Office visit','72100','Low back pain 3 weeks after lifting injury. No radicular symptoms. Red flags negative. Lumbar radiographs to exclude fracture given point tenderness.')
  AS v(NOTE_ID, MRN, CLINICIAN_ID, NOTE_DATE, NOTE_TYPE, CPT_CONTEXT, NOTE_TEXT)
) s ON t.NOTE_ID = s.NOTE_ID
WHEN MATCHED THEN UPDATE SET MRN = s.MRN, NOTE_TEXT = s.NOTE_TEXT
WHEN NOT MATCHED THEN INSERT VALUES (s.NOTE_ID, s.MRN, s.CLINICIAN_ID, s.NOTE_DATE, s.NOTE_TYPE, s.CPT_CONTEXT, s.NOTE_TEXT);

-- CRD card per order. ORD-95106 is 'no-auth': no questionnaire, no policy, released straight to scheduling ('active').
MERGE INTO ORDER_REQUEST t USING (
  SELECT ORDER_ID, MRN, CLINICIAN_ID, CPT, PARSE_JSON(ICD) ICD10, ORDERED_AT::TIMESTAMP_NTZ ORDERED_AT, URGENT,
         IFF(PA = 'no-auth', 'active', 'on-hold') STATUS, SIGNED_AT::TIMESTAMP_NTZ SIGNED_AT, PERFORMER_NPI, FACILITY_NPI,
         SERVICE_START::DATE SERVICE_START, SERVICE_END::DATE SERVICE_END, UNITS, POS,
         OBJECT_CONSTRUCT_KEEP_NULL('hook','order-sign','coverage','covered','pa_needed',PA,
                          'doc_needed',IFF(PA = 'no-auth', NULL, 'clinical'),
                          'policy_id',POLICY,'questionnaire',POLICY) CRD_RESULT
  FROM VALUES
   ('ORD-95102','LH-0048225','C04','97110','["Z96.651","M25.661"]','2026-10-06 09:30:00',FALSE,'2026-10-06 09:31:00','1730284956','1902837465','2026-10-13','2026-12-31',12,'22','REH-03','auth-needed'),
   ('ORD-95103','LH-0048234','C05','93306','["I35.0","R06.09"]','2026-10-07 14:10:00',FALSE,'2026-10-07 14:11:00','1265019384','1902837465','2026-10-21','2027-01-19',1,'22','CARD-05','auth-needed'),
   ('ORD-95105','LH-0048239','C05','93306','["R01.1","Z01.810"]','2026-10-09 08:45:00',FALSE,'2026-10-09 08:46:00','1265019384','1902837465','2026-10-23','2027-01-21',1,'22','CARD-05','auth-needed'),
   ('ORD-95106','LH-0048243','C01','72100','["M54.50"]','2026-10-08 10:20:00',FALSE,'2026-10-08 10:21:00','1467583921','1902837465','2026-10-09','2026-11-07',1,'22',NULL,'no-auth')
  AS v(ORDER_ID, MRN, CLINICIAN_ID, CPT, ICD, ORDERED_AT, URGENT, SIGNED_AT, PERFORMER_NPI, FACILITY_NPI,
       SERVICE_START, SERVICE_END, UNITS, POS, POLICY, PA)
) s ON t.ORDER_ID = s.ORDER_ID
WHEN MATCHED THEN UPDATE SET MRN = s.MRN, CPT = s.CPT, ICD10 = s.ICD10, STATUS = s.STATUS, SIGNED_AT = s.SIGNED_AT,
  PERFORMER_NPI = s.PERFORMER_NPI, FACILITY_NPI = s.FACILITY_NPI, SERVICE_START = s.SERVICE_START,
  SERVICE_END = s.SERVICE_END, UNITS = s.UNITS, PLACE_OF_SERVICE = s.POS, CRD_RESULT = s.CRD_RESULT
WHEN NOT MATCHED THEN INSERT (ORDER_ID, MRN, CLINICIAN_ID, CPT, ICD10, ORDERED_AT, URGENT, STATUS, SIGNED_AT, PERFORMER_NPI,
  FACILITY_NPI, SERVICE_START, SERVICE_END, UNITS, PLACE_OF_SERVICE, CRD_RESULT)
  VALUES (s.ORDER_ID, s.MRN, s.CLINICIAN_ID, s.CPT, s.ICD10, s.ORDERED_AT, s.URGENT, s.STATUS, s.SIGNED_AT, s.PERFORMER_NPI,
  s.FACILITY_NPI, s.SERVICE_START, s.SERVICE_END, s.UNITS, s.POS, s.CRD_RESULT);

-- Units / POS for the 42_order_model.sql orders (so every demo order is checkable).
UPDATE ORDER_REQUEST SET UNITS = 1, PLACE_OF_SERVICE = IFF(CPT = 'J9271', '19', '22')
 WHERE ORDER_ID IN ('ORD-90001','ORD-90002','ORD-90003','ORD-95002') AND UNITS IS NULL;
UPDATE ORDER_REQUEST SET UNITS = 200 WHERE ORDER_ID = 'ORD-90002';   -- pembrolizumab 200 mg

-- REH-03 questionnaire (outpatient PT): questions only, no attachment items.
MERGE INTO QUESTIONNAIRE t USING (
  SELECT * FROM VALUES
   ('REH-03','q1',1,'Functional deficit with measurable goals documented',TRUE,'C1','Exists([Goal] G where G.measurable)',NULL,'boolean'),
   ('REH-03','q2',2,'Plan of care signed by treating provider',TRUE,'C2','Exists([CarePlan: "PT plan of care"] P where P.signed)',NULL,'boolean'),
   ('REH-03','q3',3,'Visits requested this episode',TRUE,NULL,'[ServiceRequest].quantity',NULL,'integer')
  AS v(POLICY_ID, ITEM_ID, SEQ, TEXT, REQUIRED, CRITERION_ID, CQL_EXPR, LCD_REF, ITEM_TYPE)
) s ON t.POLICY_ID = s.POLICY_ID AND t.ITEM_ID = s.ITEM_ID
WHEN MATCHED THEN UPDATE SET TEXT = s.TEXT, REQUIRED = s.REQUIRED, ITEM_TYPE = s.ITEM_TYPE
WHEN NOT MATCHED THEN INSERT (POLICY_ID, ITEM_ID, SEQ, TEXT, REQUIRED, CRITERION_ID, CQL_EXPR, LCD_REF, ITEM_TYPE)
  VALUES (s.POLICY_ID, s.ITEM_ID, s.SEQ, s.TEXT, s.REQUIRED, s.CRITERION_ID, s.CQL_EXPR, s.LCD_REF, s.ITEM_TYPE);

-- Answers. CQL rows cite a chart note; ORD-95105 q2 was auto-filled by EHR form logic from the pre-op note.
DELETE FROM QUESTIONNAIRE_RESPONSE WHERE ORDER_ID IN ('ORD-95102','ORD-95103','ORD-95105');
INSERT INTO QUESTIONNAIRE_RESPONSE
SELECT ORDER_ID, ITEM_ID, PARSE_JSON(ANSWER), SOURCE_DOC, SOURCE_SPAN, BY_ FROM VALUES
 ('ORD-95102','q1','true','N-0102','Baseline: knee flexion 85 degrees, extension lag 10 degrees, quadriceps strength 3+/5, LEFS 31/80, TUG 14 s. Measurable goals by 2026-11-17 (6 weeks): flexion 115 degrees, quadriceps 4+/5, LEFS 55/80, independent reciprocal stairs','CQL'),
 ('ORD-95102','q2','true','N-0102','Plan of care for 12 PT visits reviewed and signed today by the treating surgeon, Dr. A. Mensah','CQL'),
 ('ORD-95102','q3','12','N-0102','12 PT visits','CQL'),
 ('ORD-95103','q1','true','N-0103','Known moderate aortic stenosis','CQL'),
 ('ORD-95103','q2','true','N-0103','Worsening exertional dyspnea','CQL'),
 ('ORD-95103','q3','false','N-0103','Prior imaging not available in our system','CQL'),
 ('ORD-95105','q1','false','N-0105','Grade 2/6 soft systolic murmur at the left sternal border, documented since 2019 and unchanged','CQL'),
 ('ORD-95105','q2','true','N-0105','Pre-operative cardiovascular evaluation before elective hernia repair','CQL'),
 ('ORD-95105','q3','false','N-0105','No prior echocardiogram referenced','CQL')
AS v(ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, BY_);
