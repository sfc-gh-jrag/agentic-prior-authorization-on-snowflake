-- PAS intake: the EHR hands the hub a PA-ready request (CRD + DTR already done in the EHR) as a FHIR bundle.
-- pa-hub-api parses it (fhir_pas.parse_request) and calls INGEST_PA_REQUEST with the normalized JSON.
-- The raw bundle is kept as the request of record; the clinical tables are what the agents and the gate read.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.CLINICAL;

CREATE TABLE IF NOT EXISTS PA_REQUEST (
  REQUEST_ID STRING, ORDER_ID STRING, SOURCE_SYSTEM STRING, BUNDLE VARIANT, NORMALIZED VARIANT,
  RECEIVED_AT TIMESTAMP_TZ DEFAULT CURRENT_TIMESTAMP());

-- DTR information-origin per answer: auto (CQL pre-populated) | override (pre-populated, edited) | manual.
ALTER TABLE QUESTIONNAIRE_RESPONSE ADD COLUMN IF NOT EXISTS ORIGIN STRING;
UPDATE QUESTIONNAIRE_RESPONSE SET ORIGIN = IFF(ANSWERED_BY = 'CQL', 'auto', 'manual') WHERE ORIGIN IS NULL;
ALTER TABLE PATIENT ADD COLUMN IF NOT EXISTS PAYER_NAME STRING;
ALTER TABLE ORDER_REQUEST ADD COLUMN IF NOT EXISTS REQUEST_ID STRING;

CREATE OR REPLACE PROCEDURE INGEST_PA_REQUEST(P_REQUEST_ID STRING, P_SOURCE STRING, P_BUNDLE VARIANT, P_N VARIANT)
RETURNS VARIANT LANGUAGE SQL EXECUTE AS OWNER AS
$$
DECLARE
  v_order STRING DEFAULT :P_N:order:order_id::STRING;
  v_mrn STRING DEFAULT :P_N:patient:mrn::STRING;
  v_npi STRING DEFAULT COALESCE(:P_N:order:requester_npi::STRING, :P_N:order:performer_npi::STRING);
  v_clin STRING;
  v_answers INTEGER DEFAULT 0;
BEGIN
  INSERT INTO <% PA_DB %>.CLINICAL.PA_REQUEST (REQUEST_ID, ORDER_ID, SOURCE_SYSTEM, BUNDLE, NORMALIZED)
    SELECT :P_REQUEST_ID, :v_order, :P_SOURCE, :P_BUNDLE, :P_N;

  MERGE INTO <% PA_DB %>.CLINICAL.PATIENT t USING (SELECT :v_mrn MRN, :P_N:patient:first_name::STRING FN,
      :P_N:patient:last_name::STRING LN, TRY_TO_DATE(:P_N:patient:birth_date::STRING) BD,
      :P_N:coverage:member_id::STRING MID, :P_N:coverage:plan::STRING PL, :P_N:coverage:group::STRING GR,
      :P_N:coverage:payer::STRING PY) s ON t.MRN = s.MRN
    WHEN MATCHED THEN UPDATE SET PAYER_MEMBER_ID = COALESCE(s.MID, t.PAYER_MEMBER_ID), PLAN_NAME = COALESCE(s.PL, t.PLAN_NAME),
      GROUP_NUMBER = COALESCE(s.GR, t.GROUP_NUMBER), PAYER_NAME = COALESCE(s.PY, t.PAYER_NAME)
    WHEN NOT MATCHED THEN INSERT (MRN, FIRST_NAME, LAST_NAME, BIRTH_DATE, PAYER_MEMBER_ID, PLAN_NAME, GROUP_NUMBER, PAYER_NAME)
      VALUES (s.MRN, s.FN, s.LN, s.BD, s.MID, s.PL, s.GR, s.PY);

  SELECT MAX(CLINICIAN_ID) INTO :v_clin FROM <% PA_DB %>.CLINICAL.CLINICIAN WHERE NPI = :v_npi;
  IF (v_clin IS NULL AND v_npi IS NOT NULL) THEN
    v_clin := 'NPI-' || v_npi;
    INSERT INTO <% PA_DB %>.CLINICAL.CLINICIAN (CLINICIAN_ID, NAME, NPI, SPECIALTY)
      SELECT :v_clin, COALESCE(:P_N:order:requester_name::STRING, 'NPI ' || :v_npi), :v_npi, NULL;
  END IF;

  MERGE INTO <% PA_DB %>.CLINICAL.SERVICE_CATALOG t USING (SELECT :P_N:order:cpt::STRING CPT,
      :P_N:order:crd:policy_id::STRING POL) s ON t.CPT = s.CPT
    WHEN NOT MATCHED THEN INSERT (CPT, SERVICE, POLICY_ID, CATEGORY) VALUES (s.CPT, 'CPT ' || s.CPT, s.POL, 'intake');

  MERGE INTO <% PA_DB %>.CLINICAL.ORDER_REQUEST t USING (SELECT :v_order ORDER_ID) s ON t.ORDER_ID = s.ORDER_ID
    WHEN MATCHED THEN UPDATE SET
      CPT = :P_N:order:cpt::STRING, ICD10 = :P_N:order:icd10::ARRAY, URGENT = :P_N:order:urgent::BOOLEAN,
      STATUS = COALESCE(:P_N:order:status::STRING, t.STATUS), UNITS = :P_N:order:units::NUMBER,
      SERVICE_START = TRY_TO_DATE(:P_N:order:service_start::STRING), SERVICE_END = TRY_TO_DATE(:P_N:order:service_end::STRING),
      PERFORMER_NPI = :P_N:order:performer_npi::STRING, FACILITY_NPI = COALESCE(:P_N:order:facility_npi::STRING, t.FACILITY_NPI),
      PLACE_OF_SERVICE = COALESCE(:P_N:order:place_of_service::STRING, t.PLACE_OF_SERVICE),
      CLINICIAN_ID = COALESCE(:v_clin, t.CLINICIAN_ID), REQUEST_ID = :P_REQUEST_ID
    WHEN NOT MATCHED THEN INSERT (ORDER_ID, MRN, CLINICIAN_ID, CPT, ICD10, ORDERED_AT, URGENT, STATUS, SIGNED_AT, PERFORMER_NPI,
                                  FACILITY_NPI, SERVICE_START, SERVICE_END, CRD_RESULT, UNITS, PLACE_OF_SERVICE, REQUEST_ID)
      VALUES (:v_order, :v_mrn, :v_clin, :P_N:order:cpt::STRING, :P_N:order:icd10::ARRAY, CURRENT_TIMESTAMP(),
              :P_N:order:urgent::BOOLEAN, COALESCE(:P_N:order:status::STRING, 'active'),
              TRY_TO_TIMESTAMP_NTZ(:P_N:order:authored_on::STRING), :P_N:order:performer_npi::STRING,
              :P_N:order:facility_npi::STRING, TRY_TO_DATE(:P_N:order:service_start::STRING),
              TRY_TO_DATE(:P_N:order:service_end::STRING), NULL, :P_N:order:units::NUMBER,
              COALESCE(:P_N:order:place_of_service::STRING, '22'), :P_REQUEST_ID);
  -- CRD result as the hub stores it (policy = questionnaire id from the coverage-information extension)
  UPDATE <% PA_DB %>.CLINICAL.ORDER_REQUEST SET CRD_RESULT = OBJECT_CONSTRUCT(
      'pa_needed', :P_N:order:crd:pa_needed, 'doc_needed', :P_N:order:crd:doc_needed, 'coverage', :P_N:order:crd:coverage,
      'policy_id', :P_N:order:crd:policy_id, 'questionnaire', :P_N:order:crd:policy_id,
      'coverage_assertion_id', :P_N:order:crd:coverage_assertion_id, 'hook', 'order-sign')
    WHERE ORDER_ID = :v_order;

  -- DTR answers are the EHR's: replace them wholesale for this order (the hub's own answers live in ANSWER_OVERLAY)
  DELETE FROM <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE WHERE ORDER_ID = :v_order;
  INSERT INTO <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE (ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY, ORIGIN)
    SELECT :v_order, a.value:item_id::STRING, a.value:answer, NULLIF(a.value:source_doc::STRING, ''),
           a.value:source_span::STRING, 'EHR_DTR', COALESCE(a.value:origin::STRING, 'manual')
    FROM TABLE(FLATTEN(INPUT => :P_N:answers)) a WHERE a.value:item_id IS NOT NULL;
  SELECT COUNT(*) INTO :v_answers FROM <% PA_DB %>.CLINICAL.QUESTIONNAIRE_RESPONSE WHERE ORDER_ID = :v_order;

  MERGE INTO <% PA_DB %>.CLINICAL.DOCUMENT_ATTACHMENT t USING (
      SELECT :v_order ORDER_ID, :v_mrn MRN, d.value:path::STRING P, d.value:doc_type::STRING DT,
             TRY_TO_DATE(d.value:date::STRING) DD, d.value:source::STRING SRC, d.value:author::STRING AU, d.value:title::STRING TI
      FROM TABLE(FLATTEN(INPUT => :P_N:documents)) d WHERE d.value:path IS NOT NULL) s
    ON t.ORDER_ID = s.ORDER_ID AND t.RELATIVE_PATH = s.P
    WHEN MATCHED THEN UPDATE SET DOC_TYPE = s.DT, DOC_DATE = s.DD, SOURCE = s.SRC, AUTHOR = s.AU, TITLE = s.TI
    WHEN NOT MATCHED THEN INSERT (ORDER_ID, MRN, RELATIVE_PATH, DOC_TYPE, DOC_DATE, SOURCE, AUTHOR, TITLE)
      VALUES (s.ORDER_ID, s.MRN, s.P, s.DT, s.DD, s.SRC, s.AU, s.TI);

  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'request_id', :P_REQUEST_ID, 'order_id', :v_order, 'answers', :v_answers);
END;
$$;
GRANT USAGE ON PROCEDURE INGEST_PA_REQUEST(STRING, STRING, VARIANT, VARIANT) TO ROLE <% PA_APP_ROLE %>;

-- Demo burst: the orders were already cloned (WORKFLOW.CLONE_DEMO_ORDERS), so only the request record is new.
-- One set-based call for the whole burst. P_ROWS = [[request_id, order_id, source, bundle, normalized], ...].
CREATE OR REPLACE PROCEDURE RECORD_PA_REQUESTS(P_ROWS ARRAY)
RETURNS VARIANT LANGUAGE SQL EXECUTE AS OWNER AS
$$
BEGIN
  CREATE OR REPLACE TEMPORARY TABLE T_REQ AS
    SELECT VALUE[0]::STRING REQUEST_ID, VALUE[1]::STRING ORDER_ID, VALUE[2]::STRING SRC, VALUE[3] BUNDLE, VALUE[4] N
    FROM TABLE(FLATTEN(INPUT => :P_ROWS)) WHERE STARTSWITH(VALUE[1]::STRING, 'DEMO-');
  INSERT INTO <% PA_DB %>.CLINICAL.PA_REQUEST (REQUEST_ID, ORDER_ID, SOURCE_SYSTEM, BUNDLE, NORMALIZED)
    SELECT REQUEST_ID, ORDER_ID, SRC, BUNDLE, N FROM T_REQ;
  UPDATE <% PA_DB %>.CLINICAL.ORDER_REQUEST o SET REQUEST_ID = t.REQUEST_ID FROM T_REQ t WHERE o.ORDER_ID = t.ORDER_ID;
  RETURN OBJECT_CONSTRUCT('ok', TRUE, 'recorded', (SELECT COUNT(*) FROM T_REQ));
END;
$$;
GRANT USAGE ON PROCEDURE RECORD_PA_REQUESTS(ARRAY) TO ROLE <% PA_APP_ROLE %>;
GRANT SELECT ON TABLE PA_REQUEST TO ROLE <% PA_APP_ROLE %>;

-- inline (base64) attachments from the EHR are written to the chart stage by the hub
GRANT WRITE ON STAGE <% PA_DB %>.CLINICAL.CHART_DOCS TO ROLE <% PA_APP_ROLE %>;
