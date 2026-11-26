"""Reference EHR adapter (mock): turns a seeded order in CLINICAL.* into the PA-ready FHIR request bundle a real EHR
would POST to /pas/requests after CRD + DTR. Used by the "EHR orders" screen and Demo mode, so seeded orders take
the same intake path as real traffic. Replace with your EHR integration (interface engine, SMART app, Subscription).
"""
from db import DB, jload, sf_rows
from fhir_pas import CPT, EXT_COVERAGE_INFO, EXT_HUB_SOURCE, EXT_INFO_ORIGIN, ICD10, NPI, _answer_value

ORIGIN_OF = {"CQL": "auto", "EHR": "auto", "CLINICIAN": "override"}


def request_bundle(order_id):
    o = sf_rows(f"""SELECT o.*, p.FIRST_NAME, p.LAST_NAME, p.BIRTH_DATE::STRING BIRTH_DATE, p.PAYER_MEMBER_ID, p.PLAN_NAME,
                           p.GROUP_NUMBER, c.NAME CLIN_NAME, c.NPI CLIN_NPI, s.SERVICE, s.POLICY_ID CAT_POLICY
                    FROM {DB}.CLINICAL.ORDER_REQUEST o JOIN {DB}.CLINICAL.PATIENT p ON p.MRN = o.MRN
                    LEFT JOIN {DB}.CLINICAL.CLINICIAN c ON c.CLINICIAN_ID = o.CLINICIAN_ID
                    LEFT JOIN {DB}.CLINICAL.SERVICE_CATALOG s ON s.CPT = o.CPT
                    WHERE o.ORDER_ID = %s""", [order_id])
    if not o:
        raise KeyError(order_id)
    o = o[0]
    crd = jload(o["CRD_RESULT"]) or {}
    policy = crd.get("policy_id") or o["CAT_POLICY"]
    qs = sf_rows(f"SELECT ITEM_ID, TEXT, ITEM_TYPE FROM {DB}.CLINICAL.QUESTIONNAIRE WHERE POLICY_ID = %s ORDER BY SEQ", [policy]) \
        if policy else []
    # DTR output only: seeded responses (what the EHR's DTR app produced), never the hub's overlay
    ans = {r["ITEM_ID"]: r for r in sf_rows(
        f"SELECT ITEM_ID, ANSWER::STRING ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY, ORIGIN "
        f"FROM {DB}.CLINICAL.QUESTIONNAIRE_RESPONSE WHERE ORDER_ID = %s", [order_id])}
    docs = sf_rows(f"SELECT RELATIVE_PATH, DOC_TYPE, DOC_DATE::STRING DOC_DATE, SOURCE, AUTHOR, TITLE "
                   f"FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = %s ORDER BY DOC_DATE", [order_id])

    pid, cid, rid, pay, fac = f"pat-{o['MRN']}", "cov-1", "prac-1", "org-payer", "org-facility"
    items = []
    for q in qs:
        a = ans.get(q["ITEM_ID"])
        it = {"linkId": q["ITEM_ID"], "text": q["TEXT"]}
        if a and a["ANSWER"] is not None:
            v = _answer_value(jload(a["ANSWER"]) if a["ANSWER"][:1] in "[{\"" else a["ANSWER"])
            origin = a.get("ORIGIN") or ORIGIN_OF.get((a["ANSWERED_BY"] or "").upper(), "manual")
            v["extension"] = [{"url": EXT_INFO_ORIGIN, "extension": [{"url": "source", "valueCode": origin}]}]
            if a["SOURCE_DOC"]:
                v["extension"].append({"url": EXT_HUB_SOURCE, "valueString": a["SOURCE_DOC"],
                                       "extension": [{"url": "quote", "valueString": a["SOURCE_SPAN"] or ""}]})
            it["answer"] = [v]
        items.append(it)
    answered = sum(1 for i in items if i.get("answer"))
    order = {"resourceType": "ServiceRequest", "id": "order-1", "status": o["STATUS"] or "active", "intent": "order",
             "identifier": [{"system": "urn:ehr:order", "value": order_id}],
             "priority": "urgent" if o["URGENT"] else "routine",
             "code": {"coding": [{"system": CPT, "code": o["CPT"], "display": o["SERVICE"]}]},
             "subject": {"reference": f"Patient/{pid}"}, "requester": {"reference": f"Practitioner/{rid}"},
             "performer": [{"reference": f"Practitioner/{rid}"}],
             "reasonCode": [{"coding": [{"system": ICD10, "code": d}]} for d in jload(o["ICD10"]) or []],
             "occurrencePeriod": {"start": str(o["SERVICE_START"]) if o["SERVICE_START"] else None,
                                  "end": str(o["SERVICE_END"]) if o["SERVICE_END"] else None},
             "quantityQuantity": {"value": o["UNITS"] or 1},
             "locationCode": [{"coding": [{"system": "https://www.cms.gov/pos", "code": o["PLACE_OF_SERVICE"] or "22"}]}],
             "authoredOn": str(o["SIGNED_AT"] or o["ORDERED_AT"]),
             "insurance": [{"reference": f"Coverage/{cid}"}],
             "extension": [{"url": EXT_COVERAGE_INFO, "extension": [
                 {"url": "coverage", "valueReference": {"reference": f"Coverage/{cid}"}},
                 {"url": "covered", "valueCode": crd.get("coverage") or "covered"},
                 {"url": "pa-needed", "valueCode": crd.get("pa_needed") or "auth-needed"},
                 {"url": "doc-needed", "valueCode": crd.get("doc_needed") or "clinical"},
                 {"url": "questionnaire", "valueCanonical": f"urn:pa:questionnaire:{policy}"},
                 {"url": "coverage-assertion-id", "valueString": f"crd-{order_id}"}]}]}
    resources = [
        order,
        {"resourceType": "Patient", "id": pid, "identifier": [{"system": "urn:ehr:mrn", "value": o["MRN"]}],
         "name": [{"family": o["LAST_NAME"], "given": [o["FIRST_NAME"]]}], "birthDate": o["BIRTH_DATE"]},
        {"resourceType": "Coverage", "id": cid, "status": "active", "subscriberId": o["PAYER_MEMBER_ID"],
         "beneficiary": {"reference": f"Patient/{pid}"}, "payor": [{"reference": f"Organization/{pay}"}], "order": 1,
         "class": [{"type": {"coding": [{"code": "plan"}]}, "value": o["PLAN_NAME"] or "plan", "name": o["PLAN_NAME"]},
                   {"type": {"coding": [{"code": "group"}]}, "value": o["GROUP_NUMBER"] or ""}]},
        {"resourceType": "Practitioner", "id": rid, "identifier": [{"system": NPI, "value": o["PERFORMER_NPI"] or o["CLIN_NPI"]}],
         "name": [{"text": o["CLIN_NAME"]}]},
        {"resourceType": "Organization", "id": pay, "name": o["PLAN_NAME"] or "Health plan",
         "type": [{"coding": [{"code": "pay"}]}]},
        {"resourceType": "Organization", "id": fac, "identifier": [{"system": NPI, "value": o["FACILITY_NPI"]}],
         "name": "Rendering facility", "type": [{"coding": [{"code": "prov"}]}]},
        {"resourceType": "QuestionnaireResponse", "id": "dtr-1", "questionnaire": f"urn:pa:questionnaire:{policy}",
         "status": "completed" if qs and answered == len(qs) else "in-progress",
         "subject": {"reference": f"Patient/{pid}"}, "item": items},
    ] + [{"resourceType": "DocumentReference", "id": f"doc-{i + 1}", "status": "current", "type": {"text": d["DOC_TYPE"]},
          "date": d["DOC_DATE"], "author": [{"display": d["AUTHOR"]}], "custodian": {"display": d["SOURCE"]},
          "subject": {"reference": f"Patient/{pid}"},
          "content": [{"attachment": {"contentType": "application/pdf", "title": d["TITLE"], "url": f"snowflake://{DB}.CLINICAL.CHART_DOCS/{d['RELATIVE_PATH']}"}}]}
         for i, d in enumerate(docs)]
    return {"resourceType": "Bundle", "type": "collection", "meta": {"source": "urn:ehr:mock"},
            "entry": [{"fullUrl": f"urn:uuid:{r['resourceType']}-{r['id']}", "resource": r} for r in resources]}
