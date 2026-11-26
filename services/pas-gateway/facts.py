"""Claim facts: what the provider sent (parsed from the PAS bundle) + what the plan knows (deterministic SQL).

parse_bundle() turns the bundle into evidence with stable refs (qr:<linkId>, doc:<id>) the criteria agent must cite.
load() runs eligibility, the administrative edits, the medical policy and the provider context concurrently
(ported from the retired workflow nodes; same tables the provider sees through the VBC share).
"""
import json

from db import DB, jload, sf_many

DAVINCI_ORIGIN = "http://hl7.org/fhir/us/davinci-dtr/StructureDefinition/information-origin"
HUB_SOURCE = "urn:pa-hub:answer-source"


def _res(bundle, kind):
    return [e.get("resource") or {} for e in (bundle or {}).get("entry") or [] if (e.get("resource") or {}).get("resourceType") == kind]


def _ident(r, system=None):
    ids = r.get("identifier")
    if isinstance(ids, dict):
        ids = [ids]
    for i in ids or []:
        if not system or i.get("system") == system:
            return i.get("value")
    return None


def parse_bundle(bundle):
    """Normalized request: member, provider, service, dates, units, dx, priority, evidence[] and documents[]."""
    claim = (_res(bundle, "Claim") or [{}])[0]
    item = (claim.get("item") or [{}])[0]
    pat = (_res(bundle, "Patient") or [{}])[0]
    nm = (pat.get("name") or [{}])[0]
    pract = {p.get("id"): p for p in _res(bundle, "Practitioner")}
    perf_ref = (((claim.get("careTeam") or [{}])[0].get("provider") or {}).get("reference") or "").split("/")[-1]
    perf = pract.get(perf_ref) or next(iter(pract.values()), {})
    code = ((item.get("productOrService") or {}).get("coding") or [{}])[0]
    period = item.get("servicedPeriod") or {}
    evidence, docs = [], []
    for qr in _res(bundle, "QuestionnaireResponse"):
        for it in qr.get("item") or []:
            a = (it.get("answer") or [{}])[0]
            val = next((a[k] for k in a if k.startswith("value")), None)
            ext = {e.get("url"): e for e in a.get("extension") or []}
            origin = ((ext.get(DAVINCI_ORIGIN) or {}).get("extension") or [{}])[0].get("valueCode")
            src = ext.get(HUB_SOURCE) or {}
            evidence.append({"ref": f"qr:{it.get('linkId')}", "kind": "answer", "question": it.get("text"), "answer": val,
                             "origin": origin, "source": src.get("valueString"),
                             "quote": ((src.get("extension") or [{}])[0]).get("valueString")})
    for d in _res(bundle, "DocumentReference"):
        att = ((d.get("content") or [{}])[0].get("attachment") or {})
        doc = {"ref": f"doc:{d.get('id')}", "kind": "document", "title": att.get("title"), "doc_type": (d.get("type") or {}).get("text"),
               "date": d.get("date"), "url": att.get("url"), "content_type": att.get("contentType"), "size": att.get("size"),
               "store_error": att.get("store_error"), "text": att.get("text")}
        docs.append(doc)
        evidence.append({k: doc[k] for k in ("ref", "kind", "title", "doc_type", "date", "text")})
    resp_to = next((e.get("valueString") for e in claim.get("extension") or [] if e.get("url") == "urn:pa-hub:response-to"), None)
    return {
        "provider_case": _ident(claim, "urn:pa-hub:case") or (bundle.get("identifier") or {}).get("value"),
        "submission_seq": int(_ident(claim, "urn:pa-hub:submission") or 1),
        "member_id": (claim.get("patient") or {}).get("identifier", {}).get("value"),
        "member_name": " ".join((nm.get("given") or []) + [nm.get("family") or ""]).strip() or nm.get("text"),
        "provider_npi": ((claim.get("provider") or {}).get("identifier") or {}).get("value") or _ident(perf),
        "provider_name": ((perf.get("name") or [{}])[0]).get("text"),
        "facility_npi": ((claim.get("facility") or {}).get("identifier") or {}).get("value"),
        "cpt": code.get("code"), "service": code.get("display"),
        "policy_id": next((t.get("code") for t in (bundle.get("meta") or {}).get("tag") or [] if t.get("system") == "urn:pa:policy"), None),
        "urgent": (((claim.get("priority") or {}).get("coding") or [{}])[0].get("code")) == "stat",
        "start": period.get("start"), "end": period.get("end") or period.get("start"),
        "units": (item.get("quantity") or {}).get("value") or 1,
        "dx": [((d.get("diagnosisCodeableConcept") or {}).get("coding") or [{}])[0].get("code") for d in claim.get("diagnosis") or []],
        "related_claim": (((claim.get("related") or [{}])[0].get("claim") or {}).get("identifier") or {}).get("value"),
        "response_to": resp_to,
        "evidence": evidence, "documents": docs,
    }


def completeness(req):
    """Fields a PA request cannot be reviewed without (administrative RFI if missing)."""
    missing = [label for key, label in [("member_id", "member id"), ("cpt", "service code"), ("start", "service dates"),
                                        ("provider_npi", "requesting provider NPI")] if not req.get(key)]
    if not req.get("dx"):
        missing.append("diagnosis code")
    if not req.get("evidence"):
        missing.append("clinical information (questionnaire or documents)")
    return missing


def load(auth_id, req):
    """All deterministic facts for one claim, read concurrently (one round of parallel queries)."""
    mid, cpt, start, end = req["member_id"], req["cpt"], req.get("start"), req.get("end")
    npis = [n for n in [req.get("provider_npi"), req.get("facility_npi")] if n]
    q = [
        (f"SELECT STATUS, LOB, PLAN_NAME, COVERAGE_START::STRING S, COVERAGE_END::STRING E FROM {DB}.UM.MEMBER WHERE MEMBER_ID = %s", [mid]),
        (f"SELECT PA_REQUIRED, GOLD_CARD_ELIGIBLE, IN_NETWORK_ONLY FROM {DB}.UM.BENEFIT WHERE CPT = %s", [cpt]),
        (f"SELECT POLICY_ID, TITLE, VERSION, CRITERIA FROM {DB}.UM.MEDICAL_POLICY WHERE CPT = %s", [cpt]),
        (f"SELECT NPI, PROVIDER_NAME, CONTRACT, GOLD_CARD, APPROVAL_RATE_12M, VBC_TIER FROM {DB}.UM.PROVIDER_CONTRACT WHERE NPI = %s",
         [req.get("provider_npi")]),
        (f"""SELECT NPI, PROVIDER_NAME FROM {DB}.UM.PROVIDER_NETWORK WHERE NPI IN ({','.join(['%s'] * max(1, len(npis)))})
             AND NETWORK_STATUS = 'IN_NETWORK' AND %s::DATE BETWEEN EFFECTIVE_FROM AND EFFECTIVE_TO""", (npis or [None]) + [start]),
        (f"""SELECT AUTH_ID FROM {DB}.UM.AUTH_ON_FILE WHERE MEMBER_ID = %s AND CPT = %s AND STATUS = 'APPROVED'
             AND VALID_FROM <= %s::DATE AND VALID_TO >= %s::DATE""", [mid, cpt, end, start]),
        (f"SELECT VALID_DX_PREFIXES, MAX_UNITS, UNIT_PERIOD FROM {DB}.UM.POLICY_EDITS WHERE CPT = %s", [cpt]),
        (f"""SELECT COUNT(*) N FROM {DB}.UM.CLAIM_HISTORY WHERE MEMBER_ID = %s AND CODE = %s AND STATUS = 'PAID'
             AND SERVICE_DATE >= DATEADD(month, -12, CURRENT_DATE())""", [mid, cpt]),
        (f"SELECT BENEFIT, LIMIT_ - USED REM FROM {DB}.UM.BENEFIT_ACCUMULATOR WHERE MEMBER_ID = %s AND CPT = %s", [mid, cpt]),
        (f"""SELECT ROUND(AVG(IFF(DETERMINATION IN ('AUTO_APPROVED','NURSE_APPROVED'),1,0)),3) RATE, COUNT(*) N
             FROM {DB}.UM.UM_HISTORY WHERE CPT = %s""", [cpt]),
    ]
    mem, ben, pol, con, net, auth, pe, hist, acc, umh = sf_many(*q)
    m = mem[0] if mem else None
    in_force = bool(m) and m["STATUS"] == "ACTIVE" and bool(start) and m["S"] <= start <= m["E"]
    edits = []

    def add(eid, ok, why, hard=True):
        edits.append({"id": eid, "pass": bool(ok), "detail": why, "hard": hard})

    if not start:
        add("service_dates", False, "Service period missing from the PAS request")
    else:
        add("coverage_on_service_date", in_force, f"Coverage in force on {start}" if in_force else
            f"No active coverage on service date {start}" + (f" (status {m['STATUS']}, ends {m['E']})" if m else " (member not found)"))
        in_net = {r["NPI"]: r["PROVIDER_NAME"] for r in net}
        for n in npis:
            add(f"network_{n}", n in in_net, f"{in_net[n]} in network" if n in in_net else f"NPI {n} not in network on {start}")
        add("duplicate_auth", not auth, f"Overlaps authorization {auth[0]['AUTH_ID']} already on file" if auth else "No overlapping authorization")
    if pe:
        prefixes = jload(pe[0]["VALID_DX_PREFIXES"]) or []
        dx = req.get("dx") or []
        add("dx_supports_service", any(d.startswith(p) for d in dx for p in prefixes),
            f"Dx {', '.join(dx) or 'none'}; policy accepts {', '.join(prefixes)}")
        if str(pe[0]["UNIT_PERIOD"]).startswith("12 months"):
            n = hist[0]["N"] if hist else 0
            add("frequency_limit", n < pe[0]["MAX_UNITS"], f"{n} paid in last 12 months; limit {pe[0]['MAX_UNITS']}")
        elif pe[0]["MAX_UNITS"] and str(pe[0]["UNIT_PERIOD"]).startswith("episode"):
            mx = float(pe[0]["MAX_UNITS"])
            # over the per-episode limit is a partial approval (modify), not an administrative failure
            add("units_within_policy", float(req.get("units") or 1) <= mx,
                f"{req.get('units')} requested; policy allows {int(mx)} per episode", hard=False)
    if acc:
        rem = acc[0]["REM"]
        add("benefit_remaining", rem >= float(req.get("units") or 1), f"{acc[0]['BENEFIT']}: {rem} left, requested {req.get('units')}")
    p = pol[0] if pol else None
    contract = con[0] if con else None
    return {
        "auth_id": auth_id, "member_id": mid, "cpt": cpt, "service": req.get("service"),
        "urgent": bool(req.get("urgent")), "units": req.get("units"), "start": start, "end": end, "dx": req.get("dx"),
        "eligible": in_force, "member": m,
        "benefit": ben[0] if ben else None, "pa_required": bool(ben[0]["PA_REQUIRED"]) if ben else True,
        "policy": {"policy_id": p["POLICY_ID"], "title": p["TITLE"], "version": p["VERSION"],
                   "criteria": jload(p["CRITERIA"]) or []} if p else None,
        "max_units": float(pe[0]["MAX_UNITS"]) if pe and pe[0]["MAX_UNITS"] and str(pe[0]["UNIT_PERIOD"]).startswith("episode") else None,
        "provider": {"npi": req.get("provider_npi"), "name": (contract or {}).get("PROVIDER_NAME") or req.get("provider_name"),
                     "gold_card": bool((contract or {}).get("GOLD_CARD")) and bool((ben[0] if ben else {}).get("GOLD_CARD_ELIGIBLE")),
                     "contract": (contract or {}).get("CONTRACT"), "vbc_tier": (contract or {}).get("VBC_TIER"),
                     "approval_rate_12m": float(contract["APPROVAL_RATE_12M"]) if contract and contract["APPROVAL_RATE_12M"] is not None else None},
        "cpt_history": {"approval_rate": float(umh[0]["RATE"]) if umh and umh[0]["RATE"] is not None else None,
                        "n": umh[0]["N"] if umh else 0},
        "edits": edits, "hard_fails": [e for e in edits if not e["pass"] and e["hard"]],
        "completeness_missing": completeness(req),
        "evidence": req["evidence"], "documents": req["documents"],
        "submission_seq": req["submission_seq"], "response_to": req.get("response_to"),
    }


def evidence_text(facts, limit=12000):
    """Evidence block for agent prompts: every item with the ref the agent must cite."""
    lines = []
    for e in facts["evidence"]:
        if e["kind"] == "answer":
            src = f" [chart source {e['source']}]" if e.get("source") else ""
            q = f" quote: \"{(e.get('quote') or '')[:300]}\"" if e.get("quote") else ""
            lines.append(f"{e['ref']} | {e.get('question')}: {json.dumps(e.get('answer'))} (origin {e.get('origin') or 'n/a'}){src}{q}")
        else:
            body = " ".join((e.get("text") or "").split())[:1500]
            lines.append(f"{e['ref']} | attached document: {e.get('title')} ({e.get('doc_type') or 'document'}, "
                         f"{e.get('date') or 'undated'})" + (f" text: \"{body}\"" if body else ""))
    return "\n".join(lines)[:limit]
