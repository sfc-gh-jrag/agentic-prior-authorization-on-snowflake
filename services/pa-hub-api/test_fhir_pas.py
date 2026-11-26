"""fhir_pas: EHR request parsing, PAS Claim bundle build/validate, ClaimResponse parsing. Pure; no I/O."""
import copy

import pytest

import fhir_pas as F


def request(**over):
    order = {"resourceType": "ServiceRequest", "id": "o1", "status": "active", "intent": "order", "priority": "routine",
             "identifier": [{"system": "urn:ehr:order", "value": "ORD-1"}],
             "code": {"coding": [{"system": F.CPT, "code": "72148"}]},
             "reasonCode": [{"coding": [{"system": F.ICD10, "code": "M54.16"}]}],
             "occurrencePeriod": {"start": "2026-12-01", "end": "2026-12-31"}, "quantityQuantity": {"value": 1},
             "requester": {"reference": "Practitioner/p1"}, "performer": [{"reference": "Practitioner/p1"}],
             "extension": [{"url": F.EXT_COVERAGE_INFO, "extension": [
                 {"url": "pa-needed", "valueCode": "auth-needed"}, {"url": "doc-needed", "valueCode": "clinical"},
                 {"url": "questionnaire", "valueCanonical": "urn:pa:questionnaire:LBP-04"}]}]}
    qr = {"resourceType": "QuestionnaireResponse", "id": "qr", "status": "completed", "item": [
        {"linkId": "q1", "text": "Duration", "answer": [{"valueInteger": 11, "extension": [
            {"url": F.EXT_INFO_ORIGIN, "extension": [{"url": "source", "valueCode": "auto"}]},
            {"url": F.EXT_HUB_SOURCE, "valueString": "N-0003", "extension": [{"url": "quote", "valueString": "11 weeks"}]}]}]},
        {"linkId": "q2", "text": "Radicular?", "answer": [{"valueBoolean": True}]},
        {"linkId": "q9", "text": "Candidate?"}]}
    res = [order, qr,
           {"resourceType": "Patient", "id": "pt", "identifier": [{"value": "MRN-1"}], "name": [{"family": "Doe", "given": ["Jo"]}]},
           {"resourceType": "Coverage", "id": "cov", "subscriberId": "M-1", "payor": [{"reference": "Organization/pay"}]},
           {"resourceType": "Practitioner", "id": "p1", "identifier": [{"system": F.NPI, "value": "1467583921"}]},
           {"resourceType": "Organization", "id": "pay", "name": "Plan", "type": [{"coding": [{"code": "pay"}]}]},
           {"resourceType": "Organization", "id": "fac", "identifier": [{"system": F.NPI, "value": "1902837465"}],
            "type": [{"coding": [{"code": "prov"}]}]},
           {"resourceType": "DocumentReference", "id": "d1", "type": {"text": "Imaging report"}, "date": "2026-07-20",
            "content": [{"attachment": {"title": "Lumbar X-ray", "url": "MRN-1/xray.pdf"}}]}]
    b = {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": r} for r in res]}
    for k, v in over.items():
        k(b) if callable(k) else None
    return b


def test_parse_request_normalizes_order_coverage_answers():
    n = F.parse_request(request())
    assert n["order"]["order_id"] == "ORD-1" and n["order"]["cpt"] == "72148" and n["order"]["icd10"] == ["M54.16"]
    assert n["order"]["crd"]["policy_id"] == "LBP-04" and n["order"]["crd"]["pa_needed"] == "auth-needed"
    assert n["order"]["performer_npi"] == "1467583921" and n["order"]["facility_npi"] == "1902837465"
    assert n["coverage"]["member_id"] == "M-1" and n["patient"]["mrn"] == "MRN-1"
    a = {x["item_id"]: x for x in n["answers"]}
    assert a["q1"]["answer"] == 11 and a["q1"]["origin"] == "auto" and a["q1"]["source_doc"] == "N-0003"
    assert a["q2"]["origin"] == "manual" and "q9" not in a          # unanswered items are not invented
    assert n["documents"][0]["path"] == "MRN-1/xray.pdf"


def test_parse_request_rejects_with_every_problem():
    b = request()
    b["entry"] = [e for e in b["entry"] if e["resource"]["resourceType"] not in ("Coverage",)]
    with pytest.raises(F.RequestError) as e:
        F.parse_request(b)
    assert any("Coverage" in p for p in e.value.problems)
    b = request()
    o = b["entry"][0]["resource"]
    o.pop("extension"); o["reasonCode"] = []
    with pytest.raises(F.RequestError) as e:
        F.parse_request(b)
    assert len(e.value.problems) == 2   # missing CRD extension + missing dx, reported together


def test_claim_bundle_is_valid_and_round_trips_answers():
    req = request()
    b = F.build_claim_bundle(case_id="PA-1", request=req, member_id="M-1", policy_id="LBP-04",
                             answers=[{"item_id": "q1", "question": "Duration", "answer": "11", "origin": "auto",
                                       "source_doc": "N-0003", "source_span": "11 weeks"},
                                      {"item_id": "q9", "question": "Candidate?", "answer": "Yes", "origin": "agent",
                                       "source_doc": "N-0003", "source_span": "EHL weakness"}],
                             documents=[{"path": "MRN-1/xray.pdf", "title": "Lumbar X-ray", "doc_type": "Imaging report"}])
    assert F.validate_claim_bundle(b) == []
    claim = [e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "Claim"][0]
    assert claim["use"] == "preauthorization" and claim["patient"]["identifier"]["value"] == "M-1"
    assert claim["item"][0]["productOrService"]["coding"][0]["code"] == "72148"
    qr = [e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "QuestionnaireResponse"][0]
    q1 = qr["item"][0]["answer"][0]
    assert q1["valueInteger"] == 11 and q1["extension"][0]["extension"][0]["valueCode"] == "auto"
    assert qr["item"][1]["answer"][0]["extension"][0]["extension"][0]["valueCode"] == "agent"
    # the original EHR resources are carried, not rebuilt
    assert any(e["resource"]["resourceType"] == "ServiceRequest" for e in b["entry"])
    assert req == request()     # input not mutated


def test_follow_up_submission_links_prior_claim():
    b = F.build_claim_bundle(case_id="PA-1", request=request(), member_id="M-1", policy_id="LBP-04", sequence=2,
                             related_claim="MHP-1", response_to="send imaging report", answers=[], documents=[])
    claim = [e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "Claim"][0]
    assert claim["related"][0]["claim"]["identifier"]["value"] == "MHP-1" and b["id"] == "pas-PA-1-2"


def test_validator_catches_broken_bundles():
    b = F.build_claim_bundle(case_id="PA-1", request=request(), member_id="M-1", policy_id="P", answers=[], documents=[])
    bad = copy.deepcopy(b)
    claim = [e["resource"] for e in bad["entry"] if e["resource"]["resourceType"] == "Claim"][0]
    claim["diagnosis"] = []
    claim["supportingInfo"].append({"sequence": 9, "valueReference": {"reference": "DocumentReference/missing"}})
    p = F.validate_claim_bundle(bad)
    assert any("diagnosis" in x for x in p) and any("missing" in x for x in p)


def claim_response(code, requests=None, auth=None):
    cr = {"resourceType": "ClaimResponse", "status": "active", "use": "preauthorization", "outcome": "complete",
          "identifier": [{"system": "urn:pa-hub:case", "value": "PA-1"}, {"system": "urn:payer:claim", "value": "MHP-1"}],
          "preAuthRef": auth, "disposition": "note",
          "item": [{"itemSequence": 1, "adjudication": [{"category": {"coding": [{"code": "submitted"}]}, "extension": [
              {"url": F.EXT_REVIEW_ACTION, "extension": [{"url": "number", "valueCodeableConcept": {"coding": [{"code": code}]}}]}]}]}]}
    if requests:
        cr["communicationRequest"] = [{"payload": requests}]
    return cr


def test_parse_claim_response_outcomes():
    a = F.parse_claim_response(claim_response("A1", auth="AUTH-9"))
    assert a["status"] == "approved" and a["auth_number"] == "AUTH-9" and a["case_id"] == "PA-1" and a["claim_id"] == "MHP-1"
    assert F.parse_claim_response(claim_response("A3"))["status"] == "denied"
    i = F.parse_claim_response(claim_response("A4", [{"contentString": "Send the imaging report", "linkId": "q8"}]))
    assert i["status"] == "info_requested" and i["requests"][0]["linkId"] == "q8"
    assert F.parse_claim_response(claim_response("A4"))["status"] == "pended"


def test_parse_legacy_callback():
    r = F.parse_claim_response({"provider_case": "PA-1", "claim_id": "MHP-1", "outcome": "APPROVED", "auth_number": "A"})
    assert r["status"] == "approved" and r["case_id"] == "PA-1"
