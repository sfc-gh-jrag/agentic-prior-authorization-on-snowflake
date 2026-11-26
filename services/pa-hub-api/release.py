"""Common release gate for every lane, then the deterministic PAS bundle into pa.pa_outbox.

Gate = fresh critic run + AI.PA_GATE (deterministic readiness, structural completeness, payer hard fails)
+ the lane's human policy: Automated needs none; Supervised needs coordinator approve + clinician co-sign;
Interactive needs the clinician sign-off. The bundle is built from order data only (no LLM).
"""
import json

import ehr_mock
import fhir_pas
import steps
from db import DB, emit, env, jload, pg_exec, pg_one, set_case, sf_rows

THRESHOLD = float(env("RELEASE_THRESHOLD", "0.85"))
HUMAN_POLICY = {"auto": set(), "sup": {"approve", "cosign"}, "int": {"signoff"}}


def _order(order_id):
    r = sf_rows(f"""SELECT o.ORDER_ID, o.MRN, o.CPT, s.SERVICE, o.ICD10, o.UNITS, o.PLACE_OF_SERVICE, o.URGENT,
                           o.SERVICE_START::STRING SERVICE_START, o.SERVICE_END::STRING SERVICE_END,
                           COALESCE(o.PERFORMER_NPI, c.NPI) PERFORMER_NPI, o.FACILITY_NPI, p.PAYER_MEMBER_ID MEMBER_ID,
                           o.CRD_RESULT:policy_id::STRING POLICY_ID
                    FROM {DB}.CLINICAL.ORDER_REQUEST o JOIN {DB}.CLINICAL.PATIENT p ON p.MRN = o.MRN
                    LEFT JOIN {DB}.CLINICAL.CLINICIAN c ON c.CLINICIAN_ID = o.CLINICIAN_ID
                    JOIN {DB}.CLINICAL.SERVICE_CATALOG s ON s.CPT = o.CPT WHERE o.ORDER_ID = %s""", [order_id])
    return r[0] if r else None


def build_bundle(case_id, o, ctx, seq=1, related=None):
    """Da Vinci PAS request bundle, deterministic (no LLM): the EHR's original request resources + the hub's
    effective answers (DTR answers, plus agent/staff answers with their chart citations) + the order's documents."""
    answers = sf_rows(f"""SELECT q.ITEM_ID, q.TEXT QUESTION, r.ANSWER::STRING ANSWER, r.SOURCE_DOC, r.SOURCE_SPAN, r.ORIGIN
                           FROM {DB}.CLINICAL.QUESTIONNAIRE q JOIN {DB}.CLINICAL.V_EFFECTIVE_RESPONSE r
                             ON r.ITEM_ID = q.ITEM_ID AND r.ORDER_ID = %s
                           WHERE q.POLICY_ID = %s ORDER BY q.SEQ""", [o["ORDER_ID"], o.get("POLICY_ID")])
    docs = sf_rows(f"""SELECT RELATIVE_PATH, DOC_TYPE, DOC_DATE::STRING DOC_DATE, AUTHOR, TITLE FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT
                        WHERE ORDER_ID = %s ORDER BY DOC_DATE""", [o["ORDER_ID"]])
    req = sf_rows(f"SELECT BUNDLE FROM {DB}.CLINICAL.PA_REQUEST WHERE ORDER_ID = %s ORDER BY RECEIVED_AT DESC LIMIT 1",
                  [o["ORDER_ID"]])
    request = jload(req[0]["BUNDLE"]) if req else ehr_mock.request_bundle(o["ORDER_ID"])
    last = (ctx.payer_rounds or [{}])[-1]
    return fhir_pas.build_claim_bundle(
        case_id=case_id, request=request, member_id=o["MEMBER_ID"], policy_id=o.get("POLICY_ID"), sequence=seq,
        related_claim=related, service_display=o.get("SERVICE"),
        response_to=("; ".join(q.get("text") or q.get("linkId") or "" for q in last.get("requests") or []) or last.get("disposition"))
        if seq > 1 else None,
        answers=[{"item_id": a["ITEM_ID"], "question": a["QUESTION"], "answer": a["ANSWER"], "origin": a["ORIGIN"],
                  "source_doc": a["SOURCE_DOC"], "source_span": a["SOURCE_SPAN"]} for a in answers],
        documents=[{"path": d["RELATIVE_PATH"], "doc_type": d["DOC_TYPE"], "date": d["DOC_DATE"], "author": d["AUTHOR"],
                    "title": d["TITLE"]} for d in docs])


RELEASED = ("RELEASING", "SUBMITTED", "PENDED", "APPROVED", "DENIED")


def snapshot(bundle):
    """What was submitted, frozen: bundle hash, every answer as sent, and a fingerprint (size + md5) of each
    document on the stage at that moment, so later chart edits can't change what a reviewer sees."""
    import hashlib
    import docstore
    body = json.dumps(bundle, default=str, sort_keys=True, separators=(",", ":"))
    res = [e.get("resource") or {} for e in bundle.get("entry") or []]
    qr = next((r for r in res if r.get("resourceType") == "QuestionnaireResponse"), {})
    docs = []
    for r in res:
        if r.get("resourceType") != "DocumentReference":
            continue
        url = ((r.get("content") or [{}])[0].get("attachment") or {}).get("url") or ""
        p = docstore.stage_path(url) if not url.startswith("note:") else None
        docs.append({"id": r.get("id"), "url": url, **(docstore.stat(p) if p else {})})
    return {"bundle_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "answers": [{"linkId": i.get("linkId"), "text": i.get("text"), "answer": i.get("answer")} for i in qr.get("item") or []],
            "documents": docs}


def release(ctx, lane, approvals=None):
    """Returns {released, reason, gate}. On success the bundle is in pa.pa_outbox and the case is RELEASING.
    After a payer info request (status INFO_REQUESTED -> new Supervised round) this sends a follow-up submission
    (pas_update, sequence n+1, related to the payer's claim)."""
    cur = pg_one("SELECT status, submission_seq, payer_ref FROM pa.pa_case WHERE case_id=%s", (ctx.case_id,)) or {}
    sent = (pg_one("SELECT count(*) AS n FROM pa.pa_outbox WHERE case_id=%s AND kind IN ('pas_submit','pas_update')",
                   (ctx.case_id,)) or {}).get("n", 0)
    follow_up = bool(ctx.payer_rounds) and ctx.payer_rounds[-1].get("status") == "info_requested" and sent <= len(ctx.payer_rounds)
    if cur.get("status") in RELEASED[1:] or (sent and not follow_up):
        return {"released": False, "reason": [{"id": "already_released", "pass": False,
                                               "detail": f"case already released ({cur.get('status', '?')})"}], "gate": ctx.gate}
    if ctx.critic and ctx.draft_fp and ctx.draft_fp == steps.draft_fingerprint(ctx):
        gate = ctx.gate
        emit(ctx.case_id, "release", "gate", "step", "release-gate",
             summary=f"Critic reused (packet unchanged): readiness {gate.get('readiness', 0):.2f}, "
                     f"{gate.get('criteria_met')}/{gate.get('criteria_total')} met",
             names=ctx.names())
    else:
        gate = steps.critic(ctx, "release")
        ctx.save()
    have = {k for k, v in (approvals or {}).items() if v}
    missing = HUMAN_POLICY[lane] - have
    checks = [
        {"id": "deterministic_gate", "pass": not gate.get("blocking"), "detail": "; ".join(steps.gaps_text(gate, ctx)) or "no gaps"},
        {"id": "readiness", "pass": float(gate.get("readiness") or 0) >= THRESHOLD,
         "detail": f"{float(gate.get('readiness') or 0):.2f} vs {THRESHOLD}"},
        {"id": "human_policy", "pass": not missing, "detail": f"missing: {', '.join(sorted(missing))}" if missing else
         (", ".join(sorted(HUMAN_POLICY[lane])) or "none required (Automated)")},
    ]
    ok = all(c["pass"] for c in checks)
    unmet = [c for c in (ctx.critic or {}).get("criteria", []) if not c.get("met")]
    why = "; ".join(f"{c['id']}: {c['detail']}" for c in checks)
    if unmet:
        why += (" | not met: " + ", ".join(f"{c['id']} ({(c.get('reason') or '')[:80]})" for c in unmet)
                + (" - not blocking: no structural gap and readiness above threshold" if ok else ""))
    emit(ctx.case_id, "release", "gate", "decision", "release-gate", summary=("PASS" if ok else "BLOCKED") + " - " +
         ", ".join(f"{c['id']}={'ok' if c['pass'] else 'no'}" for c in checks), context={"checks": checks},
         why=why, payload={"checks": checks, "gate": gate, "critic": ctx.critic, "approvals": sorted(have), "lane": lane},
         versions={"rubric": gate.get("rubric_version") or (ctx.critic or {}).get("rubric_version"),
                   "readiness_threshold": THRESHOLD, "human_policy": sorted(HUMAN_POLICY[lane]), "gate": "AI.PA_GATE"},
         names=ctx.names())
    if not ok:
        set_case(ctx.case_id, status={"sup": "AWAITING_COORDINATOR", "int": "INTERACTIVE"}.get(lane, "BUILDING"))
        return {"released": False, "reason": [c for c in checks if not c["pass"]], "gate": gate}
    o = _order(ctx.order_id)
    seq = sent + 1
    bundle = build_bundle(ctx.case_id, o, ctx, seq=seq, related=cur.get("payer_ref") if seq > 1 else None)
    problems = fhir_pas.validate_claim_bundle(bundle)
    if problems:
        emit(ctx.case_id, "release", "gate", "error", "release-gate", summary="BLOCKED - PAS bundle invalid",
             why="; ".join(problems)[:300], names=ctx.names())
        set_case(ctx.case_id, status={"sup": "AWAITING_COORDINATOR", "int": "INTERACTIVE"}.get(lane, "BUILDING"))
        return {"released": False, "reason": [{"id": "pas_bundle", "pass": False, "detail": p} for p in problems], "gate": gate}
    kind = "pas_update" if seq > 1 else "pas_submit"
    snap = snapshot(bundle)
    # idempotent: one outbox row per submission sequence
    pg_exec("""INSERT INTO pa.pa_outbox (case_id, kind, payload) SELECT %s, %s, %s::jsonb
               WHERE NOT EXISTS (SELECT 1 FROM pa.pa_outbox WHERE case_id=%s AND kind IN ('pas_submit','pas_update')
                                 AND payload->>'id' = %s)""",
            (ctx.case_id, kind, json.dumps(bundle, default=str), ctx.case_id, bundle["id"]))
    pg_exec("UPDATE pa.pa_case SET submission_seq=%s WHERE case_id=%s", (seq, ctx.case_id))
    set_case(ctx.case_id, status="RELEASING")   # = released and queued to the payer; only ever set with an outbox row
    emit(ctx.case_id, "submit", "outbox", "step", "release-gate",
         summary="PAS bundle queued for payer" if seq == 1 else f"Follow-up PAS submission #{seq} queued (answers payer request)",
         why=f"submission snapshot: bundle sha256 {snap['bundle_sha256'][:12]}..., {len(snap['documents'])} documents fingerprinted",
         payload={"bundle": bundle, "snapshot": snap}, versions={"pas_profile": fhir_pas.PAS_CLAIM_PROFILE, "submission": seq},
         names=ctx.names())
    return {"released": True, "reason": None, "gate": gate}
