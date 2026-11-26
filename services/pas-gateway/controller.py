"""UM controller: the single orchestrator for the payer (replaces PA_UM_ORCHESTRATOR / Cortex Workflow).

receive ($submit) -> job:triage [facts -> pre_route | criteria -> snowflake-decision -> gate] -> dispatch(level)
  auto  (L0) -> determination gate -> notice        stalls -> nurse
  nurse (L1) -> LangGraph, nurse approve / request info / refer -> determination gate     refer -> md
  md    (L2) -> physician agent thread, draft + sign -> determination gate
Work runs as durable um.job rows (survive restarts); the AuthContext rides along on every hand-off.
"""
import base64
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone

import facts as F
import lane_auto
import lane_md
import lane_nurse
import notice
import steps
import triage
from db import (DB, IllegalTransition, busy, auth_row, close_all_tasks, dumps, emit, enqueue, job, jload, pg_exec, pg_one,
                run_all, set_auth, sf_rows, transition)

AUTH_DOCS = f"{DB}.WORKFLOW.AUTH_DOCS"
DOC_TEXT_MAX = 6000    # characters of extracted text kept per attachment
LANE_NAME = {"auto": "Auto (L0)", "nurse": "UM nurse (L1)", "md": "Physician (L2)"}


# ---------------- intake ----------------
def auth_id_for(case):
    return "MHP-" + str(int(hashlib.sha256(case.encode()).hexdigest(), 16) % 10_000_000).zfill(7)


def _store_one(auth_id, seq, att, rid):
    raw = base64.b64decode(att.pop("data"))
    ext = {"text/plain": ".txt", "application/pdf": ".pdf"}.get(att.get("contentType"), "")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", att.get("title") or rid or "doc")[:80]
    name += "" if name.lower().endswith(ext) else ext
    folder = f"{auth_id}/s{seq}"
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, name)
        open(p, "wb").write(raw)
        sf_rows(f"PUT 'file://{p}' '@{AUTH_DOCS}/{folder}/' AUTO_COMPRESS=FALSE OVERWRITE=TRUE")
    att["provider_url"] = att.get("url")
    att.update({"url": f"snowflake://{AUTH_DOCS}/{folder}/{name}", "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
    text = _doc_text(raw, att.get("contentType"), f"{folder}/{name}")
    if text:
        att["text"] = text


def _doc_text(raw, content_type, rel):
    """Readable text of an attachment so reviewers and agents see what it says, not just its title.
    Plain text is decoded; PDFs go through AI_PARSE_DOCUMENT on the stored copy. Best effort: None on failure."""
    try:
        if content_type == "text/plain":
            return raw.decode("utf-8", "replace")[:DOC_TEXT_MAX]
        if content_type == "application/pdf":
            r = sf_rows(f"SELECT AI_PARSE_DOCUMENT(TO_FILE('@{AUTH_DOCS}', %s), {{'mode': 'OCR'}}):content::STRING AS T", [rel])
            return ((r[0]["T"] if r else "") or "")[:DOC_TEXT_MAX] or None
    except Exception:  # noqa: BLE001 - the document is stored either way; text is a convenience
        return None
    return None


def store_documents(auth_id, seq, bundle):
    """Embedded attachments go to @AUTH_DOCS (in parallel); the stored bundle keeps a reference + size + hash."""
    b = json.loads(json.dumps(bundle))
    jobs = []
    for e in b.get("entry") or []:
        r = e.get("resource") or {}
        if r.get("resourceType") != "DocumentReference":
            continue
        for c in r.get("content") or []:
            att = c.get("attachment") or {}
            if att.get("data"):
                def go(att=att, rid=r.get("id")):
                    try:
                        _store_one(auth_id, seq, att, rid)
                    except Exception as x:  # noqa: BLE001 - keep the reference, note why
                        att.pop("data", None)
                        att["store_error"] = str(x)[:200]
                jobs.append(go)
    run_all(*jobs)
    return b


def _due(urgent, start=None):
    h = float(steps.cfg("sla_hours_expedited" if urgent else "sla_hours_standard", 72 if urgent else 168))
    return (start or datetime.now(timezone.utc)) + timedelta(hours=h)


def receive(bundle, case=None, demo_batch=None):
    """PAS $submit. Idempotent per (provider case, submission sequence). Returns the queued ClaimResponse."""
    req = F.parse_bundle(bundle)
    case = case or req["provider_case"]
    if not case or bundle.get("resourceType") != "Bundle":
        raise ValueError("expected a FHIR Bundle whose identifier.value is the provider case id")
    seq = req["submission_seq"]
    cur = pg_one("SELECT auth_id, status, submission_seq FROM um.auth_request WHERE provider_case=%s", (case,))
    auth_id = cur["auth_id"] if cur else auth_id_for(case)
    if cur and seq <= cur["submission_seq"]:
        pg_exec("INSERT INTO um.inbox (auth_id, provider_case, kind, submission_seq, outcome) VALUES (%s,%s,'pas_submit',%s,'duplicate')",
                (auth_id, case, seq))
        return {**notice.queued_response({"auth_id": auth_id, "provider_case": case, "submission_seq": cur["submission_seq"]}),
                "outcome": "duplicate", "auth_id": auth_id}
    if cur and cur["status"] != "PENDED_INFO":
        raise PermissionError(f"auth request {auth_id} is {cur['status']}; a follow-up submission is only accepted while it is "
                              "pended for information")
    stored = store_documents(auth_id, seq, bundle)
    sha = hashlib.sha256(json.dumps(stored, sort_keys=True).encode()).hexdigest()
    now = datetime.now(timezone.utc)
    if cur:
        pg_exec("""UPDATE um.auth_request SET bundle=%s::jsonb, submission_seq=%s, due_at=%s, run_id=NULL,
                     clock_paused_s = clock_paused_s + EXTRACT(EPOCH FROM (now() - COALESCE(decided_at, updated_at)))::int
                   WHERE auth_id=%s""", (json.dumps(stored), seq, _due(req["urgent"], now), auth_id))
        transition(auth_id, "TRIAGE")
        kind = "pas_update"
    else:
        pg_exec("""INSERT INTO um.auth_request (auth_id, provider_case, member_id, member_name, provider_npi, provider_name, cpt, service,
                     policy_id, urgent, review_type, units, bundle, submission_seq, due_at, demo_batch)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)""",
                (auth_id, case, req["member_id"] or "?", req["member_name"], req["provider_npi"], req["provider_name"], req["cpt"] or "?",
                 req["service"], req["policy_id"], bool(req["urgent"]), "expedited" if req["urgent"] else "standard", req["units"],
                 json.dumps(stored), seq, _due(req["urgent"], now), demo_batch))
        kind = "pas_submit"
    pg_exec("INSERT INTO um.inbox (auth_id, provider_case, kind, submission_seq, bundle_sha256, outcome) VALUES (%s,%s,%s,%s,%s,'queued')",
            (auth_id, case, kind, seq, sha))
    sf_rows(f"CALL {DB}.WORKFLOW.RECORD_INBOUND(%s, %s, %s, PARSE_JSON(%s), %s)", [auth_id, case, seq, json.dumps(stored), sha])
    names = tuple(n for n in [req["member_name"]] if n)
    docs = [d for d in req["documents"]]
    emit(auth_id, "intake", "pas", "step", "pas-gateway",
         summary=(f"PAS request received: {req['service'] or req['cpt']} ({'expedited' if req['urgent'] else 'standard'})" if kind == "pas_submit"
                  else f"Follow-up submission #{seq} received" + (f" answering: {req['response_to'][:120]}" if req.get("response_to") else "")),
         why=f"{len(req['evidence']) - len(docs)} questionnaire answers, {len(docs)} documents stored; decision due "
             f"{_due(req['urgent'], now):%Y-%m-%d %H:%M} UTC (CMS-0057-F {'72h' if req['urgent'] else '7 days'})",
         payload={"bundle_sha256": sha, "submission": seq, "documents": [{k: d.get(k) for k in ("ref", "title", "url", "size")} for d in docs]},
         versions={"submission": seq}, names=names)
    enqueue(auth_id, "triage")
    return {**notice.queued_response({"auth_id": auth_id, "provider_case": case, "submission_seq": seq}),
            "outcome": "queued", "auth_id": auth_id, "provider_case": case, "submission": seq}


# ---------------- triage + routing ----------------
@job("triage")
def run_triage(auth_id):
    c = auth_row(auth_id)
    if c["status"] == "RECEIVED":
        transition(auth_id, "TRIAGE")
    ctx = steps.AuthContext.load(auth_id)
    t0 = time.perf_counter()
    f = steps.refresh_facts(ctx)
    ctx.save()
    names = ctx.names()
    fails = f["hard_fails"]
    emit(auth_id, "triage", "facts", "step", "system",
         summary=f"Eligibility {'active' if f['eligible'] else 'NOT active'}; {len(f['edits']) - len(fails)}/{len(f['edits'])} administrative edits pass",
         why="; ".join(e["detail"] for e in f["edits"]), context={"checks": [{k: e[k] for k in ("id", "pass", "detail")} for e in f["edits"]]},
         duration_ms=round((time.perf_counter() - t0) * 1000), payload={"facts": f},
         versions={"policy": f"{(f.get('policy') or {}).get('policy_id')} v{(f.get('policy') or {}).get('version')}"}, names=names)
    stop = triage.pre_route(f)
    probs, raw, ms, path = None, None, 0, "pre_route"
    if stop:
        lane, kind, checks = stop
    else:
        steps.criteria(ctx, "triage")
        ctx.save()
        t1 = time.perf_counter()
        probs, ms, path, raw = triage.decide(f, ctx)
        lane, checks = triage.gate(f, ctx, probs)
        kind = "approve"
    failed = [x for x in checks if not x["pass"]]
    reason = "; ".join(x["detail"] for x in failed) or "all checks passed"
    sf_rows(f"CALL {DB}.WORKFLOW.RECORD_TRIAGE(%s, %s, %s, PARSE_JSON(%s), PARSE_JSON(%s), %s, %s, %s)",
            [auth_id, c["submission_seq"], path, dumps(probs), dumps(checks), lane, ms, steps.cfg("version", "default")])
    emit(auth_id, "triage", "gate", "decision", "triage", tool=path, duration_ms=ms or None,
         summary=f"Review level {LANE_NAME[lane]} via {path}" + (f" (p_auto {probs['auto']:.2f})" if probs and "auto" in probs else ""),
         why=reason, context={"checks": checks},
         payload={"facts": f, "checks": checks, "probs": probs,
                  "model_call": None if path == "pre_route" else {"request": triage.build_request(f, ctx), "response": raw}},
         versions={"model": triage.MODEL, "auto_threshold": steps.cfg("auto_threshold", 0.5), "config": steps.cfg("version", "default"),
                   "gate": "um triage v1 (7 checks)"}, names=names)
    set_auth(auth_id, lane=lane, route_reason=reason[:500],
              escalation_path=(c.get("escalation_path") or []) + [lane] if c["submission_seq"] > 1 else [lane])
    dispatch(auth_id, lane, kind=kind, reason=reason)


def dispatch(auth_id, lane, kind="approve", reason=None, via="triage"):
    ctx = steps.AuthContext.load(auth_id)
    emit(auth_id, "route", lane, "handoff" if via == "escalate" else "step", "controller", via_edge=via,
         summary=f"Dispatched to {LANE_NAME[lane]}" + (f": {reason[:160]}" if reason and via == "escalate" else ""),
         context=ctx.handoff() if via == "escalate" else None, names=ctx.names())
    if lane == "auto":
        outcome, out = lane_auto.run(ctx, kind)
        ctx = steps.AuthContext.load(auth_id)
        ctx.attempts.append({"lane": "auto", "outcome": outcome, "reason": out if outcome == "stalled" else None})
        ctx.save()
        if outcome == "stalled":
            escalate(auth_id, "md" if kind == "ineligible" else "nurse", out)
        return
    if lane == "nurse":
        return _after_nurse(auth_id, lane_nurse.start(auth_id))
    if lane == "md":
        lane_md.start(ctx, reason or "physician review required")


def escalate(auth_id, to, reason):
    pg_exec("UPDATE um.auth_request SET lane=%s, escalation_path = array_append(escalation_path, %s) WHERE auth_id=%s",
            (to, to, auth_id))
    dispatch(auth_id, to, reason=reason, via="escalate")


def _after_nurse(auth_id, res):
    out = (res or {}).get("outcome")
    if out == "refer":
        ctx = steps.AuthContext.load(auth_id)
        note = ((res or {}).get("decision") or {}).get("comment") or "nurse referred for physician review"
        ctx.attempts.append({"lane": "nurse", "outcome": "refer", "reason": note})
        ctx.notes.append(f"Nurse referral: {note}")
        ctx.save()
        escalate(auth_id, "md", f"Nurse referred: {note}")


@job("resume_nurse")
def run_resume_nurse(auth_id, decision):
    _after_nurse(auth_id, lane_nurse.resume(auth_id, decision))


@job("escalate")
def run_escalate(auth_id, to, reason):
    escalate(auth_id, to, reason)


def on_job_error(auth_id, e):
    try:
        transition(auth_id, "ERROR")
    except IllegalTransition:
        pass
    emit(auth_id, "route", "controller", "error", "system", summary=f"{type(e).__name__}: {str(e)[:300]}")


# ---------------- human actions ----------------
def _await_interrupt(auth_id, want, timeout=8.0):
    """The task opens one node before the graph parks at its interrupt; give a fast click time to catch up."""
    end = time.monotonic() + timeout
    while True:
        at = lane_nurse.waiting_on(auth_id)
        if at == want or time.monotonic() >= end:
            return at
        time.sleep(0.5)


def nurse_action(auth_id, action, by, comment=None, requested=None):
    """UM nurse: approve | request_info | refer | regrade. A nurse cannot deny."""
    if action not in ("approve", "request_info", "refer", "regrade"):
        raise ValueError("action must be approve | request_info | refer | regrade (only a physician can deny or modify)")
    requested = [{"text": str(q.get("text"))[:400], **({"linkId": q["linkId"]} if q.get("linkId") else {})}
                 for q in requested or [] if isinstance(q, dict) and (q.get("text") or "").strip()]
    if action == "request_info" and not requested:
        if not (comment or "").strip():
            raise ValueError("say what information is needed")
        requested = [{"text": comment.strip()[:400]}]
    if action == "refer" and not (comment or "").strip():
        raise ValueError("a referral needs a reason for the physician")
    at = _await_interrupt(auth_id, "nurse")
    if at != "nurse":
        raise ValueError("auth request is not waiting for nurse review" + (" (the agents are still working on it)" if busy(auth_id) else ""))
    c = auth_row(auth_id)
    if action != "regrade":
        pg_exec("""INSERT INTO um.review (auth_id, submission_seq, reviewer, role, action, outcome, comment, detail)
                   VALUES (%s,%s,%s,'nurse',%s,%s,%s,%s::jsonb)""",
                (auth_id, c["submission_seq"], by, action, {"approve": "approved", "request_info": "pended"}.get(action),
                 comment, json.dumps({"requested": requested})))
    ctx = steps.AuthContext.load(auth_id)
    emit(auth_id, "nurse", "review", "review", by,
         summary={"approve": "Nurse approved", "request_info": f"Nurse requested information ({len(requested)} item(s))",
                  "refer": "Nurse referred to physician", "regrade": "Nurse asked to re-run the criteria review"}[action],
         why=comment or "; ".join(q["text"] for q in requested), names=ctx.names())
    enqueue(auth_id, "resume_nurse", decision={"action": action, "comment": comment, "requested": requested, "by": by})


def take_over(auth_id, by, reason="physician took over"):
    c = auth_row(auth_id)
    if c["status"] not in ("NURSE_REVIEW", "AUTO_REVIEW", "ERROR"):
        raise ValueError(f"auth request is {c['status']}; take over is for auth requests in auto or nurse review")
    ctx = steps.AuthContext.load(auth_id)
    ctx.attempts.append({"lane": c["lane"], "outcome": "takeover", "reason": f"{by}: {reason}"})
    ctx.save()
    pg_exec("INSERT INTO um.review (auth_id, submission_seq, reviewer, role, action, comment) VALUES (%s,%s,%s,'physician','takeover',%s)",
            (auth_id, c["submission_seq"], by, reason))
    close_all_tasks(auth_id, by, "cancelled")
    enqueue(auth_id, "escalate", to="md", reason=f"{by}: {reason}")


def retry(auth_id, by):
    c = auth_row(auth_id)
    if c["status"] != "ERROR":
        raise ValueError("only an auth request in ERROR can be retried")
    emit(auth_id, "route", "controller", "step", by, summary="Retry requested")
    transition(auth_id, "TRIAGE")
    enqueue(auth_id, "triage")
