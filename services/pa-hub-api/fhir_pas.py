"""FHIR R4 / Da Vinci PAS shapes at the hub's two boundaries. Pure functions, no I/O (unit-tested).

EHR -> hub  : a PA-ready request (CRD + DTR already done in the EHR)
              Bundle{ ServiceRequest|MedicationRequest|DeviceRequest (+ CRD coverage-information extension),
                      Patient, Coverage, Practitioner/PractitionerRole, Organization, Location?,
                      QuestionnaireResponse (DTR, information-origin per answer), DocumentReference* }
              parse_request() -> normalized dict the intake procedure writes to CLINICAL.*
hub -> payer: build_claim_bundle() -> PAS request Bundle (Claim use=preauthorization referencing every resource)
payer -> hub: parse_claim_response() -> normalized outcome (approved | denied | pended | info_requested)
"""
import copy
import re
import uuid

CPT = "http://www.ama-assn.org/go/cpt"
HCPCS = "https://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"
ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
NPI = "http://hl7.org/fhir/sid/us-npi"
EXT_COVERAGE_INFO = "http://hl7.org/fhir/us/davinci-crd/StructureDefinition/ext-coverage-information"
EXT_INFO_ORIGIN = "http://hl7.org/fhir/us/davinci-dtr/StructureDefinition/information-origin"
EXT_REVIEW_ACTION = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/extension-reviewAction"
EXT_REVIEW_ACTION_CODE = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/extension-reviewActionCode"
EXT_HUB_SOURCE = "urn:pa-hub:answer-source"           # our extension: chart citation behind an answer
PAS_CLAIM_PROFILE = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/profile-claim"
REQUEST_TYPES = ("ServiceRequest", "MedicationRequest", "DeviceRequest")
# X12 306 review action codes used by PAS ClaimResponse
REVIEW_ACTION = {"A1": "approved", "A2": "approved_modified", "A3": "denied", "A4": "pended", "A6": "approved_modified"}


class RequestError(ValueError):
    """The bundle cannot be accepted. .problems lists every issue (OperationOutcome-style)."""

    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


# ---------------------------------------------------------------- helpers
def _entries(bundle):
    return [e.get("resource") or {} for e in (bundle or {}).get("entry") or []]


def _by_type(bundle):
    out = {}
    for r in _entries(bundle):
        out.setdefault(r.get("resourceType"), []).append(r)
    return out


def _ref_id(ref):
    """'Patient/123' -> '123' (also tolerates urn:uuid:...)."""
    s = (ref or {}).get("reference") if isinstance(ref, dict) else ref
    return (s or "").split("/")[-1].replace("urn:uuid:", "") or None


def _ident(resource, system=None):
    for i in resource.get("identifier") or []:
        if not system or i.get("system") == system:
            return i.get("value")
    return None


def _code(cc, systems=None):
    for c in (cc or {}).get("coding") or []:
        if not systems or c.get("system") in systems:
            return c.get("code")
    return None


def _ext(resource, url):
    for e in resource.get("extension") or []:
        if e.get("url") == url:
            return e
    return None


def _sub(ext, url):
    for e in (ext or {}).get("extension") or []:
        if e.get("url") == url:
            return e
    return None


def _value(o):
    for k in ("valueBoolean", "valueInteger", "valueDecimal", "valueString", "valueDate", "valueDateTime"):
        if k in o:
            return o[k]
    if "valueCoding" in o:
        return o["valueCoding"].get("display") or o["valueCoding"].get("code")
    if "valueAttachment" in o:
        return o["valueAttachment"].get("title") or o["valueAttachment"].get("url")
    if "valueQuantity" in o:
        return o["valueQuantity"].get("value")
    if "valueReference" in o:
        return o["valueReference"].get("reference")
    return None


def _walk_items(items):
    for it in items or []:
        yield it
        yield from _walk_items(it.get("item"))
        for a in it.get("answer") or []:
            yield from _walk_items(a.get("item"))


# ---------------------------------------------------------------- EHR -> hub
def parse_request(bundle):
    """Validate and normalize a PA-ready request bundle. Raises RequestError with every problem found."""
    p = []
    if (bundle or {}).get("resourceType") != "Bundle":
        raise RequestError(["resourceType must be Bundle"])
    t = _by_type(bundle)
    reqs = [r for k in REQUEST_TYPES for r in t.get(k, [])]
    if len(reqs) != 1:
        p.append(f"exactly one of {', '.join(REQUEST_TYPES)} is required (found {len(reqs)})")
    pats, covs = t.get("Patient", []), t.get("Coverage", [])
    if len(pats) != 1:
        p.append("exactly one Patient is required")
    if not covs:
        p.append("a Coverage is required")
    if p:
        raise RequestError(p)
    req, pat = reqs[0], pats[0]
    cov = sorted(covs, key=lambda c: c.get("order") or 1)[0]

    # order
    code_cc = req.get("code") or req.get("medicationCodeableConcept") or req.get("codeCodeableConcept") or {}
    cpt = _code(code_cc, (CPT, HCPCS)) or _code(code_cc)
    if not cpt:
        p.append(f"{req['resourceType']}.code must carry a CPT/HCPCS code")
    order_id = _ident(req) or req.get("id")
    if not order_id:
        p.append(f"{req['resourceType']} needs an identifier (the EHR order id)")
    dx = [_code(r.get("concept") or r, (ICD10,)) for r in (req.get("reasonCode") or [])]
    dx = [d for d in dx if d]
    if not dx:
        p.append("reasonCode must carry at least one ICD-10-CM diagnosis")
    occ = req.get("occurrencePeriod") or {}
    start = occ.get("start") or req.get("occurrenceDateTime") or (req.get("dispenseRequest") or {}).get("validityPeriod", {}).get("start")
    end = occ.get("end") or start
    units = (req.get("quantityQuantity") or {}).get("value") or (req.get("dispenseRequest") or {}).get("quantity", {}).get("value") or 1

    # CRD result carried on the order
    ci = _ext(req, EXT_COVERAGE_INFO)
    crd = None
    if ci:
        crd = {"pa_needed": (_sub(ci, "pa-needed") or {}).get("valueCode"),
               "doc_needed": (_sub(ci, "doc-needed") or {}).get("valueCode"),
               "coverage": (_sub(ci, "covered") or {}).get("valueCode"),
               "questionnaire": (_sub(ci, "questionnaire") or {}).get("valueCanonical"),
               "coverage_assertion_id": (_sub(ci, "coverage-assertion-id") or {}).get("valueString"),
               "policy_id": None}
        q = (crd["questionnaire"] or "").split("|")[0].rstrip("/")
        crd["policy_id"] = re.split(r"[/:]", q)[-1] or None
    else:
        p.append("order is missing the CRD coverage-information extension (was CRD run?)")

    # people and places
    pract = {r.get("id"): r for r in t.get("Practitioner", [])}
    roles = t.get("PractitionerRole", [])
    orgs = {r.get("id"): r for r in t.get("Organization", [])}
    requester = pract.get(_ref_id(req.get("requester"))) or next(iter(pract.values()), None)
    performer_ref = (req.get("performer") or [None])[0]
    performer = pract.get(_ref_id(performer_ref)) or orgs.get(_ref_id(performer_ref)) or requester
    facility = next((o for o in orgs.values() if any(_code(tc) in ("prov", "fac") for tc in o.get("type") or [])), None) \
        or next(iter(orgs.values()), None)
    payer = orgs.get(_ref_id((cov.get("payor") or [None])[0]))

    # DTR questionnaire response
    qrs = t.get("QuestionnaireResponse", [])
    answers = []
    if not qrs:
        p.append("QuestionnaireResponse (DTR output) is required")
    for qr in qrs[:1]:
        for it in _walk_items(qr.get("item")):
            ans = it.get("answer") or []
            if not ans:
                continue
            a = ans[0]
            origin = _ext(a, EXT_INFO_ORIGIN) or _ext(it, EXT_INFO_ORIGIN)
            src = _ext(a, EXT_HUB_SOURCE) or {}
            answers.append({"item_id": it.get("linkId"), "answer": _value(a),
                            "origin": ((_sub(origin, "source") or {}).get("valueCode") if origin else None) or "manual",
                            "source_doc": (src.get("valueReference") or {}).get("reference", "").split("/")[-1] or src.get("valueString"),
                            "source_span": (_sub(src, "quote") or {}).get("valueString")})
    qr_status = qrs[0].get("status") if qrs else None

    docs = []
    for d in t.get("DocumentReference", []):
        att = ((d.get("content") or [{}])[0].get("attachment") or {})
        docs.append({"id": d.get("id"), "path": att.get("url") or d.get("id"), "title": att.get("title") or d.get("description"),
                     "doc_type": (d.get("type") or {}).get("text") or _code(d.get("type")),
                     "date": (d.get("date") or att.get("creation") or "")[:10] or None,
                     "author": ((d.get("author") or [{}])[0].get("display")), "source": (d.get("custodian") or {}).get("display"),
                     "content_type": att.get("contentType"), "data": att.get("data"), "hash": att.get("hash"),
                     "size": att.get("size")})
        if not att.get("url") and not att.get("data"):
            p.append(f"DocumentReference/{d.get('id')}: attachment needs url (stage reference) or data (base64)")
    if p:
        raise RequestError(p)

    name = (pat.get("name") or [{}])[0]
    return {
        "order": {"order_id": order_id, "kind": req["resourceType"], "status": req.get("status"), "intent": req.get("intent"),
                  "cpt": cpt, "icd10": dx, "units": units, "service_start": start, "service_end": end,
                  "urgent": req.get("priority") in ("urgent", "asap", "stat"), "priority": req.get("priority") or "routine",
                  "place_of_service": _code((req.get("locationCode") or [{}])[0]) if req.get("locationCode") else None,
                  "requester_npi": _ident(requester or {}, NPI), "requester_name": _name(requester),
                  "performer_npi": _ident(performer or {}, NPI), "facility_npi": _ident(facility or {}, NPI),
                  "authored_on": req.get("authoredOn"), "crd": crd},
        "patient": {"mrn": _ident(pat) or pat.get("id"), "first_name": " ".join(name.get("given") or []),
                    "last_name": name.get("family"), "birth_date": pat.get("birthDate")},
        "coverage": {"member_id": cov.get("subscriberId") or _ident(cov), "payer": (payer or {}).get("name"),
                     "plan": next((c.get("name") for c in cov.get("class") or [] if _code(c.get("type")) == "plan"), None),
                     "group": next((c.get("value") for c in cov.get("class") or [] if _code(c.get("type")) == "group"), None),
                     "order": cov.get("order") or 1, "secondary": len(covs) > 1},
        "questionnaire": {"status": qr_status, "questionnaire": qrs[0].get("questionnaire") if qrs else None},
        "answers": answers,
        "documents": docs,
        "warnings": [] if qr_status == "completed" else [f"QuestionnaireResponse status is {qr_status}; the hub will fill gaps"],
    }


def _name(r):
    if not r:
        return None
    n = (r.get("name") or [{}])[0]
    return n.get("text") or " ".join((n.get("prefix") or []) + (n.get("given") or []) + [n.get("family") or ""]).strip() or None


# ---------------------------------------------------------------- hub -> payer
def build_claim_bundle(*, case_id, request, answers, documents, member_id, policy_id, sequence=1, related_claim=None,
                       response_to=None, questionnaire_url=None, service_display=None):
    """PAS request Bundle. `request` is the original EHR bundle (resources are reused as-is so identifiers survive);
    `answers` are the hub's effective answers [{item_id, question, answer, origin, source_doc, source_span}];
    `documents` the attachments [{path, title, doc_type, date, author}]. Deterministic: no LLM involved."""
    src = _by_type(request or {})
    pat = copy.deepcopy((src.get("Patient") or [{"resourceType": "Patient", "id": "patient"}])[0])
    cov = copy.deepcopy((src.get("Coverage") or [{"resourceType": "Coverage", "id": "coverage"}])[0])
    order = copy.deepcopy(next((r for k in REQUEST_TYPES for r in src.get(k, [])), {"resourceType": "ServiceRequest", "id": "order"}))
    pract = [copy.deepcopy(r) for r in src.get("Practitioner", [])]
    orgs = [copy.deepcopy(r) for r in src.get("Organization", [])]
    for r in [pat, cov, order] + pract + orgs:
        r.setdefault("id", r["resourceType"].lower() + "-" + uuid.uuid4().hex[:8])
    cov["subscriberId"] = cov.get("subscriberId") or member_id
    insurer = next((o for o in orgs if o["id"] == _ref_id((cov.get("payor") or [None])[0])), None)
    provider = next((o for o in orgs if o is not insurer), None) or (pract[0] if pract else None)
    performer = next((p for p in pract if _ident(p, NPI)), None)

    qr = {"resourceType": "QuestionnaireResponse", "id": f"qr-{case_id}-{sequence}", "status": "completed",
          "questionnaire": questionnaire_url or f"urn:pa:questionnaire:{policy_id}",
          "subject": {"reference": f"Patient/{pat['id']}"}, "item": []}
    for a in answers:
        ans = _answer_value(a.get("answer"))
        ans["extension"] = [{"url": EXT_INFO_ORIGIN, "extension": [{"url": "source", "valueCode": a.get("origin") or "manual"}]}]
        if a.get("source_doc"):
            ans["extension"].append({"url": EXT_HUB_SOURCE, "valueString": a["source_doc"],
                                     "extension": [{"url": "quote", "valueString": (a.get("source_span") or "")[:400]}]})
        qr["item"].append({"linkId": a["item_id"], "text": a.get("question"), "answer": [ans]})

    # chart notes cited by answers travel as text documents (embedded at send time by docstore.hydrate)
    seen = {d.get("path") for d in documents}
    notes = sorted({a["source_doc"] for a in answers if (a.get("source_doc") or "").startswith("N-")})
    documents = list(documents) + [{"path": f"note:{n}", "doc_type": "Clinical note", "title": f"Clinical note {n}",
                                    "content_type": "text/plain"} for n in notes if f"note:{n}" not in seen]
    docrefs = []
    for i, d in enumerate(documents):
        docrefs.append({"resourceType": "DocumentReference", "id": f"doc-{i + 1}", "status": "current",
                        "type": {"text": d.get("doc_type") or "Clinical document"},
                        "subject": {"reference": f"Patient/{pat['id']}"}, "date": d.get("date"),
                        "author": [{"display": d.get("author")}] if d.get("author") else [],
                        "content": [{"attachment": {"contentType": d.get("content_type") or "application/pdf", "title": d.get("title"),
                                                    "url": d.get("path")}}]})

    item_code = _code(order.get("code") or {}) or ""
    occ = order.get("occurrencePeriod") or {}
    claim = {
        "resourceType": "Claim", "id": f"claim-{case_id}-{sequence}", "meta": {"profile": [PAS_CLAIM_PROFILE]},
        "identifier": [{"system": "urn:pa-hub:case", "value": case_id}, {"system": "urn:pa-hub:submission", "value": str(sequence)}],
        "status": "active", "use": "preauthorization",
        "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/claim-type", "code": "professional"}]},
        "patient": {"reference": f"Patient/{pat['id']}", "identifier": {"value": member_id}},
        "created": None,
        "insurer": {"reference": f"Organization/{insurer['id']}"} if insurer else {"display": "payer"},
        "provider": {"reference": f"{provider['resourceType']}/{provider['id']}" if provider else None,
                     "identifier": {"system": NPI, "value": _ident(performer or {}, NPI) or _ident(provider or {}, NPI)}},
        "priority": {"coding": [{"code": "stat" if order.get("priority") in ("urgent", "asap", "stat") else "normal"}]},
        "insurance": [{"sequence": 1, "focal": True, "coverage": {"reference": f"Coverage/{cov['id']}"}}],
        "careTeam": [{"sequence": 1, "role": {"text": "performing"},
                      "provider": {"reference": f"Practitioner/{performer['id']}" if performer else None,
                                   "identifier": {"value": _ident(performer or {}, NPI)}}}],
        "facility": {"identifier": {"system": NPI, "value": next((_ident(o, NPI) for o in orgs if o is not insurer and _ident(o, NPI)), None)}},
        "diagnosis": [{"sequence": i + 1, "diagnosisCodeableConcept": {"coding": [{"system": ICD10, "code": d}]}}
                      for i, d in enumerate(_codes_all(order.get("reasonCode"), ICD10))],
        "supportingInfo": ([{"sequence": 1, "category": {"coding": [{"code": "questionnaire"}], "text": "DTR questionnaire response"},
                             "valueReference": {"reference": f"QuestionnaireResponse/{qr['id']}"}}]
                           + [{"sequence": i + 2, "category": {"coding": [{"code": "attachment"}], "text": d["type"]["text"]},
                               "valueReference": {"reference": f"DocumentReference/{d['id']}"}} for i, d in enumerate(docrefs)]),
        "item": [{"sequence": 1, "productOrService": {"coding": [{"system": CPT, "code": item_code, "display": service_display}]},
                  "quantity": {"value": (order.get("quantityQuantity") or {}).get("value") or 1},
                  "servicedPeriod": {"start": occ.get("start"), "end": occ.get("end") or occ.get("start")},
                  "locationCodeableConcept": (order.get("locationCode") or [{"coding": [{"code": "22"}]}])[0],
                  "extension": [{"url": "urn:pa-hub:order", "valueReference": {"reference": f"{order['resourceType']}/{order['id']}"}}]}],
    }
    if related_claim:
        claim["related"] = [{"claim": {"identifier": {"value": related_claim}},
                             "relationship": {"coding": [{"code": "prior"}]}}]
    if response_to:
        claim["extension"] = [{"url": "urn:pa-hub:response-to", "valueString": str(response_to)[:1000]}]
    resources = [claim, pat, cov, order, qr] + pract + orgs + docrefs
    return {"resourceType": "Bundle", "type": "collection", "id": f"pas-{case_id}-{sequence}",
            "identifier": {"system": "urn:pa-hub:case", "value": case_id},
            "meta": {"tag": [{"system": "urn:pa:policy", "code": policy_id or ""},
                             {"system": "urn:pa-hub:submission", "code": str(sequence)}]},
            "entry": [{"fullUrl": f"urn:uuid:{r['resourceType']}-{r['id']}", "resource": r} for r in resources]}


def _codes_all(ccs, system):
    out = []
    for cc in ccs or []:
        for c in (cc.get("concept") or cc).get("coding") or []:
            if c.get("system") == system and c.get("code"):
                out.append(c["code"])
    return out


def _answer_value(v):
    if isinstance(v, bool) or (isinstance(v, str) and v.lower() in ("true", "false")):
        return {"valueBoolean": v if isinstance(v, bool) else v.lower() == "true"}
    try:
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.strip().lstrip("-").isdigit()):
            return {"valueInteger": int(v)}
    except ValueError:
        pass
    return {"valueString": "" if v is None else str(v)}


def validate_claim_bundle(b):
    """Structural checks the payer would reject on. Returns a list of problems (empty = ok)."""
    p = []
    if b.get("resourceType") != "Bundle":
        return ["not a Bundle"]
    t = _by_type(b)
    claims = t.get("Claim", [])
    if len(claims) != 1:
        return [f"expected 1 Claim, found {len(claims)}"]
    c = claims[0]
    if c.get("use") != "preauthorization":
        p.append("Claim.use must be preauthorization")
    ids = {f"{r.get('resourceType')}/{r.get('id')}" for r in _entries(b)}
    for path, ref in [("patient", c.get("patient")), ("insurance[0].coverage", (c.get("insurance") or [{}])[0].get("coverage"))]:
        if not ref or (ref.get("reference") not in ids):
            p.append(f"Claim.{path} must reference a resource in the bundle")
    if not (c.get("provider") or {}).get("identifier", {}).get("value"):
        p.append("Claim.provider needs an NPI")
    if not c.get("diagnosis"):
        p.append("Claim.diagnosis is empty")
    it = (c.get("item") or [{}])[0]
    if not _code(it.get("productOrService")):
        p.append("Claim.item[0].productOrService has no code")
    if not (it.get("servicedPeriod") or {}).get("start"):
        p.append("Claim.item[0].servicedPeriod.start is missing")
    for s in c.get("supportingInfo") or []:
        ref = (s.get("valueReference") or {}).get("reference")
        if ref and ref not in ids:
            p.append(f"supportingInfo {s.get('sequence')} references {ref}, which is not in the bundle")
    if not t.get("QuestionnaireResponse"):
        p.append("no QuestionnaireResponse in the bundle")
    return p


# ---------------------------------------------------------------- payer -> hub
def parse_claim_response(body):
    """Normalize a PAS ClaimResponse (or the legacy {outcome, auth_number, rationale} callback).
    Returns {case_id, claim_id, status, auth_number, period, units, reasons, requests, disposition}."""
    if (body or {}).get("resourceType") != "ClaimResponse":     # legacy callback shape
        o = (body.get("outcome") or "").upper()
        return {"case_id": body.get("provider_case"), "claim_id": body.get("claim_id"),
                "status": {"APPROVED": "approved", "DENIED": "denied"}.get(o, "info_requested" if body.get("requested") else "pended"),
                "auth_number": body.get("auth_number"), "period": None, "units": None,
                "reasons": [body["rationale"]] if body.get("rationale") and o == "DENIED" else [],
                "requests": body.get("requested") or [], "disposition": body.get("rationale"), "decided_by": body.get("decided_by")}
    case_id = next((i.get("value") for i in body.get("identifier") or [] if i.get("system") == "urn:pa-hub:case"), None) \
        or _ref_id((body.get("request") or {}).get("identifier", {}).get("value"))
    claim_id = next((i.get("value") for i in body.get("identifier") or [] if i.get("system") != "urn:pa-hub:case"), None)
    item = (body.get("item") or [{}])[0]
    ra = None
    for a in item.get("adjudication") or []:
        e = _ext(a, EXT_REVIEW_ACTION)
        if e:
            ra = _code((_sub(e, "number") or {}).get("valueCodeableConcept") or (_sub(e, EXT_REVIEW_ACTION_CODE) or {}).get("valueCodeableConcept")) \
                or _code(e.get("valueCodeableConcept"))
    status = REVIEW_ACTION.get(ra) or {"complete": "approved", "error": "denied", "queued": "pended", "partial": "pended"}.get(body.get("outcome"), "pended")
    reqs = []
    for cr in body.get("communicationRequest") or []:
        for pl in cr.get("payload") or []:
            reqs.append({"text": pl.get("contentString"), "linkId": pl.get("linkId"), "doc_type": pl.get("docType")})
    if reqs and status == "pended":
        status = "info_requested"
    period = body.get("preAuthPeriod")
    units = None
    for a in item.get("adjudication") or []:
        if _code(a.get("category")) == "approved" and a.get("value") is not None:
            units = a["value"]
    return {"case_id": case_id, "claim_id": claim_id, "status": status, "auth_number": body.get("preAuthRef"),
            "period": period, "units": units, "disposition": body.get("disposition"),
            "reasons": [r.get("text") or _code(r) for r in (item.get("reasonCode") or body.get("reason") or []) if r],
            "requests": reqs, "decided_by": body.get("decidedBy")}
