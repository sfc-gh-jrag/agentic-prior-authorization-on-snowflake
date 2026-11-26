"""Coordinator / clinician review model: one row per policy criterion with the answers, sources and quotes behind it.

Everything here is deterministic. The LLM critic's per-criterion verdict is shown, but the attention flags are
computed from the chart, the questionnaire and the payer data, so a reviewer can see *why* to look twice.
"""
import re
from datetime import date, datetime
from urllib.parse import quote

import lane_int
import steps
from db import DB, jload, sf_rows

STALE_DAYS = 120          # a cited note older than this (vs. the service start) is flagged
LOW_CONFIDENCE = 0.85     # agent answers below this are flagged (persistence floor is steps.MIN_ANSWER_CONFIDENCE)
CONCENTRATION = 0.6       # one note backing >= 60% of cited answers is flagged
AI_ACTORS = ("PA_EVIDENCE_AGENT", "PA_COORDINATOR_AGENT", "coco")
NEGATIVE = {"false", "no", "none", "0", "n"}


def _d(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def _norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9/ ]", " ", (s or "").lower())).strip()


def quote_found(quote, text):
    """True if every fragment of the quote (split on '...') appears in the source text, ignoring case/punctuation."""
    if not quote or not text:
        return None
    t = _norm(text)
    parts = [_norm(p) for p in re.split(r"\.\.\.|…", quote) if _norm(p)]
    return all(p in t for p in parts) if parts else None


def _answer_text(v):
    v = jload(v) if isinstance(v, str) and v[:1] in "[{\"" else v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        v = v.strip().lower() == "true"
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return "" if v is None else str(v)


def _is_negative(v):
    s = _answer_text(v).strip().lower()
    return s in NEGATIVE or s.startswith("no ") or s.startswith("no,") or s.startswith("none")


def build(case_id):
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        return None
    oid = ctx.order_id
    order = sf_rows(f"""SELECT o.ORDER_ID, o.MRN, o.CPT, o.SERVICE_START, o.SERVICE_END, o.ICD10::STRING ICD10,
                               o.CRD_RESULT:policy_id::STRING POLICY_ID, s.SERVICE, cl.NAME CLINICIAN
                        FROM {DB}.CLINICAL.ORDER_REQUEST o
                        LEFT JOIN {DB}.CLINICAL.SERVICE_CATALOG s ON s.CPT = o.CPT
                        LEFT JOIN {DB}.CLINICAL.CLINICIAN cl ON cl.CLINICIAN_ID = o.CLINICIAN_ID
                        WHERE o.ORDER_ID = %s""", [oid])
    if not order:
        return None
    o = order[0]
    ref_date = _d(o["SERVICE_START"]) or date.today()
    pol = sf_rows(f"SELECT TITLE, VERSION, POLICY_TEXT, CRITERIA FROM {DB}.WORKFLOW.V_POLICY_CRITERIA WHERE POLICY_ID = %s",
                  [o["POLICY_ID"]])
    pol = pol[0] if pol else {}
    criteria = jload(pol.get("CRITERIA")) or []
    items = sf_rows(f"""SELECT q.ITEM_ID, q.SEQ, q.TEXT, q.REQUIRED, q.CRITERION_ID, COALESCE(q.ITEM_TYPE,'string') ITEM_TYPE,
                               r.ANSWER, r.SOURCE_DOC, r.SOURCE_SPAN, r.ANSWERED_BY, r.ORIGIN
                        FROM {DB}.CLINICAL.QUESTIONNAIRE q
                        LEFT JOIN {DB}.CLINICAL.V_EFFECTIVE_RESPONSE r ON r.ORDER_ID = %s AND r.ITEM_ID = q.ITEM_ID
                        WHERE q.POLICY_ID = %s ORDER BY q.SEQ""", [oid, o["POLICY_ID"]])
    notes = {n["NOTE_ID"]: n for n in sf_rows(
        f"""SELECT n.NOTE_ID, n.NOTE_DATE, n.NOTE_TYPE, n.NOTE_TEXT, cl.NAME AUTHOR
            FROM {DB}.CLINICAL.CLINICAL_NOTE n LEFT JOIN {DB}.CLINICAL.CLINICIAN cl ON cl.CLINICIAN_ID = n.CLINICIAN_ID
            WHERE n.MRN = %s ORDER BY n.NOTE_DATE""", [o["MRN"]])}
    docs = {d["RELATIVE_PATH"]: d for d in sf_rows(
        f"""SELECT RELATIVE_PATH, DOC_TYPE, DOC_DATE, SOURCE, AUTHOR, TITLE
            FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = %s ORDER BY DOC_DATE""", [oid])}
    checks = [{k: f[k] for k in ("CHECK_ID", "CHECK_NAME", "RESULT", "EVIDENCE", "SOURCE")} for f in steps.findings(oid)]

    agent = {a.get("id"): a for a in ctx.answers}
    verdict = {c.get("id"): c for c in (ctx.critic or {}).get("criteria", [])}

    def source(doc):
        if not doc:
            return None
        if doc in notes:
            n = notes[doc]
            age = (ref_date - _d(n["NOTE_DATE"])).days if _d(n["NOTE_DATE"]) else None
            return {"kind": "note", "id": doc, "title": n["NOTE_TYPE"], "date": str(n["NOTE_DATE"]),
                    "author": n["AUTHOR"], "age_days": age}
        if doc in docs:
            d = docs[doc]
            return {"kind": "attachment", "id": doc, "title": d["TITLE"], "date": str(d["DOC_DATE"]),
                    "author": d["AUTHOR"], "doc_type": d["DOC_TYPE"], "origin": d["SOURCE"]}
        return {"kind": "unresolved", "id": doc}

    last_round = (ctx.payer_rounds or [{}])[-1]
    asked = {q.get("linkId"): q.get("text") for q in last_round.get("requests") or [] if q.get("linkId")} \
        if last_round.get("status") == "info_requested" else {}
    rows = []
    for i in items:
        a = agent.get(i["ITEM_ID"]) or {}
        by = i["ANSWERED_BY"] or a.get("by")
        src = source(i["SOURCE_DOC"])
        found = None
        if src and src["kind"] == "note":
            found = quote_found(i["SOURCE_SPAN"], notes[i["SOURCE_DOC"]]["NOTE_TEXT"])
        flags = []
        answered = i["ANSWER"] is not None
        if not answered:
            flags.append(("bad" if i["REQUIRED"] else "warn", "Not answered" + (" (required)" if i["REQUIRED"] else "")))
        elif not i["SOURCE_DOC"]:
            flags.append(("bad", "Answer has no chart source"))
        elif src["kind"] == "unresolved":
            flags.append(("bad", f"Source {i['SOURCE_DOC']} is not in this patient's chart or on the order"))
        if found is False:
            flags.append(("warn", f"Quoted text not found verbatim in {i['SOURCE_DOC']}"))
        if answered and by and any(x in by for x in AI_ACTORS):
            flags.append(("info", "Drafted by the AI evidence agent, not extracted from structured data"))
        conf = a.get("confidence")
        if answered and conf is not None and float(conf) < LOW_CONFIDENCE:
            flags.append(("warn", f"Agent confidence {float(conf):.2f}"))
        if i["ITEM_ID"] in asked:
            flags.insert(0, ("warn", "Payer asked about this: " + (asked[i["ITEM_ID"]] or "clarify")))
        if src and src.get("age_days") is not None and src["age_days"] > STALE_DAYS:
            flags.append(("warn", f"Source is {src['age_days']} days older than the service date"))
        rows.append({"item_id": i["ITEM_ID"], "seq": i["SEQ"], "question": i["TEXT"], "required": bool(i["REQUIRED"]),
                     "type": i["ITEM_TYPE"], "criterion": i["CRITERION_ID"], "answered": answered,
                     "answer": _answer_text(i["ANSWER"]), "raw_answer": i["ANSWER"], "answered_by": by if answered else None,
                     "origin": i.get("ORIGIN") if answered else None,
                     "source": src, "quote": i["SOURCE_SPAN"], "quote_found": found,
                     "confidence": conf if answered else None, "flags": [{"level": l, "text": t} for l, t in flags]})

    case_flags = []
    # Contradiction: an answer says "no prior imaging" while an imaging report is on file within 12 months.
    imaging_docs = [d for d in docs.values() if "imag" in (d["DOC_TYPE"] or "").lower()
                    and _d(d["DOC_DATE"]) and (ref_date - _d(d["DOC_DATE"])).days <= 365]
    for r in rows:
        if r["answered"] and "imaging" in r["question"].lower() and r["type"] != "attachment" \
                and _is_negative(r["raw_answer"]) and imaging_docs:
            d = imaging_docs[0]
            msg = f"Answer says no prior imaging, but \"{d['TITLE']}\" dated {d['DOC_DATE']} is attached"
            r["flags"].append({"level": "bad", "text": msg, "related": d["RELATIVE_PATH"]})
            case_flags.append({"level": "bad", "text": f"{r['item_id']}: {msg}", "item_id": r["item_id"]})
    # Concentration: most answers rest on one note.
    cited = [r["source"]["id"] for r in rows if r["source"] and r["source"]["kind"] == "note"]
    if len(cited) >= 4:
        top = max(set(cited), key=cited.count)
        if cited.count(top) / len(cited) >= CONCENTRATION:
            n = notes[top]
            case_flags.append({"level": "info", "text": f"{cited.count(top)} of {len(cited)} chart-backed answers cite one note "
                               f"({top}, {n['NOTE_TYPE']} {n['NOTE_DATE']}). Confirm it is the current visit note.",
                               "source": top})
    for r in rows:
        for f in r["flags"]:
            if f["level"] != "info" and not any(c.get("item_id") == r["item_id"] and c["text"].endswith(f["text"])
                                                 for c in case_flags):
                case_flags.append({"level": f["level"], "text": f"{r['item_id']}: {f['text']}", "item_id": r["item_id"]})

    crit_out = []
    for c in criteria:
        v = verdict.get(c.get("id")) or {}
        mine = [r for r in rows if r["criterion"] == c.get("id")]
        status = "met" if v.get("met") else ("not_met" if v else "unknown")
        if any(f["level"] == "bad" for r in mine for f in r["flags"]):
            status = "attention" if status == "met" else status
        if v and not v.get("met"):
            case_flags.append({"level": "bad", "text": f"{c.get('id')} not met per critic: {(v.get('reason') or '')[:160]}"})
        crit_out.append({"id": c.get("id"), "text": c.get("text"), "status": status,
                         "critic": {"met": v.get("met"), "reason": v.get("reason"), "citation": v.get("citation")} if v else None,
                         "items": mine})
    supporting = [r for r in rows if not r["criterion"]]

    pay = []
    for k in checks:
        pay.append({"id": k["CHECK_ID"], "name": k["CHECK_NAME"], "result": k["RESULT"], "evidence": k["EVIDENCE"],
                    "source": k["SOURCE"]})
        if k["RESULT"] != "PASS":
            case_flags.append({"level": "bad" if k["RESULT"] == "FAIL" else "warn",
                               "text": f"Payer check {k['CHECK_NAME']}: {k['RESULT']} - {k['EVIDENCE']}"})

    order_lvl = {"bad": 0, "warn": 1, "info": 2}
    case_flags.sort(key=lambda f: order_lvl[f["level"]])
    gate = ctx.gate or {}
    sg = gate.get("structural_gaps") or {}
    blocking_why = [f"{k.replace('_', ' ')}: {', '.join(v)}" for k, v in sg.items() if v] + \
        [f"payer check failed: {h}" for h in (gate.get("hard_fails") or [])]
    # The same gaps, structured for the review panel: what holds release and which items to fix.
    blockers = [{"kind": k, "label": k.replace("_", " "), "items": list(v)} for k, v in sg.items() if v] + \
        [{"kind": "payer_check", "label": "payer check failed", "items": [h]} for h in (gate.get("hard_fails") or [])]
    # The release gate also holds on the critic's verdict and on readiness; list those too, so the panel (and anyone
    # approving) sees every reason release would block, not only the structural ones.
    import release
    unmet = [f"{c['id']}: {(c.get('reason') or '')[:160]}" for c in (ctx.critic or {}).get("criteria", []) if not c.get("met")]
    ready = float(gate.get("readiness") or 0)
    if gate and (gate.get("blocking") and not blockers or ready < release.THRESHOLD):
        label = f"readiness {ready:.2f} below {release.THRESHOLD}" if ready < release.THRESHOLD else "critic: criteria not met"
        blockers.append({"kind": "critic", "label": label, "items": unmet or [label]})
        blocking_why.append(f"{label}: {'; '.join(unmet)}" if unmet else label)
    return {
        "case_id": case_id, "order_id": oid, "patient": ctx.patient, "mrn": o["MRN"], "cpt": o["CPT"],
        "service": o["SERVICE"], "clinician": o["CLINICIAN"], "dx": jload(o["ICD10"]) or [],
        "service_window": [str(o["SERVICE_START"]), str(o["SERVICE_END"])],
        "policy": {"id": o["POLICY_ID"], "title": pol.get("TITLE"), "version": pol.get("VERSION"), "text": pol.get("POLICY_TEXT")},
        "gate": {"readiness": gate.get("readiness"), "blocking": gate.get("blocking"),
                 "criteria_met": gate.get("criteria_met"), "criteria_total": gate.get("criteria_total"),
                 "blocking_why": blocking_why, "blockers": blockers,
                 "grading": (lane_int.GRADING.get(case_id) or {}).get("error", 0) is None},
        "criteria": crit_out, "supporting": supporting, "payer_checks": pay, "flags": case_flags,
        "counts": {k: sum(1 for f in case_flags if f["level"] == k) for k in ("bad", "warn", "info")},
        "reviewer_notes": ctx.reviewer_notes,
        "payer_rounds": ctx.payer_rounds,
        "sources": sorted({r["source"]["id"] for r in rows if r["source"]} | set(docs)),
    }


def source_detail(case_id, doc_id):
    """Full text of a cited note (with the quotes that cite it), or attachment metadata plus a short-lived link."""
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        return None
    quotes = [r["SOURCE_SPAN"] for r in sf_rows(
        f"SELECT SOURCE_SPAN FROM {DB}.CLINICAL.V_EFFECTIVE_RESPONSE WHERE ORDER_ID = %s AND SOURCE_DOC = %s",
        [ctx.order_id, doc_id]) if r["SOURCE_SPAN"]]
    n = sf_rows(f"""SELECT n.NOTE_ID, n.NOTE_DATE, n.NOTE_TYPE, n.NOTE_TEXT, cl.NAME AUTHOR
                    FROM {DB}.CLINICAL.CLINICAL_NOTE n LEFT JOIN {DB}.CLINICAL.CLINICIAN cl ON cl.CLINICIAN_ID = n.CLINICIAN_ID
                    JOIN {DB}.CLINICAL.ORDER_REQUEST o ON o.MRN = n.MRN
                    WHERE o.ORDER_ID = %s AND n.NOTE_ID = %s""", [ctx.order_id, doc_id])
    if n:
        n = n[0]
        return {"kind": "note", "id": doc_id, "title": n["NOTE_TYPE"], "date": str(n["NOTE_DATE"]), "author": n["AUTHOR"],
                "text": n["NOTE_TEXT"], "quotes": quotes}
    d = sf_rows(f"""SELECT RELATIVE_PATH, DOC_TYPE, DOC_DATE, SOURCE, AUTHOR, TITLE FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT
                    WHERE ORDER_ID = %s AND RELATIVE_PATH = %s""", [ctx.order_id, doc_id])
    if not d:
        # not attached yet, but in this patient's chart folder: previewable before attaching (Interactive proposals)
        if ctx.mrn and doc_id.startswith(ctx.mrn + "/") and ".." not in doc_id and sf_rows(
                f"SELECT 1 FROM DIRECTORY(@{DB}.CLINICAL.CHART_DOCS) WHERE RELATIVE_PATH = %s", [doc_id]):
            url = f"/api/cases/{case_id}/files/{quote(doc_id)}"
            return {"kind": "attachment", "id": doc_id, "title": doc_id.rsplit("/", 1)[-1], "date": None, "author": None,
                    "doc_type": "In the patient's chart folder, not attached to this order yet", "origin": None, "url": url,
                    "quotes": quotes, "attached": False}
        return None
    d = d[0]
    url = f"/api/cases/{case_id}/files/{quote(doc_id)}"    # streamed by the hub, rendered in-app
    return {"kind": "attachment", "id": doc_id, "title": d["TITLE"], "date": str(d["DOC_DATE"]), "author": d["AUTHOR"],
            "doc_type": d["DOC_TYPE"], "origin": d["SOURCE"], "url": url, "quotes": quotes}
