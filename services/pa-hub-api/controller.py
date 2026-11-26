"""Case controller: the single orchestrator for the provider path.

submit_order -> decide (pre_route + gate; snowflake-decision only in the grey zone) -> dispatch(lane) -> release -> outbox
Escalation ladder: Automated -> Supervised -> Interactive. The CaseContext rides along on every handoff.
Lanes: auto (managed CoCo), sup (LangGraph), int (agent thread), fix (fix before submit), no_pa.
"""
import json
import threading
import time
import traceback
import uuid

import lane_auto
import lane_int
import lane_sup
import release
import steps
import triage
from contracts import case_status_changed
from db import DB, emit, jload, open_task, pg_exec, pg_one, set_case, sf_rows

LANE_OF = {"A_AUTOMATED": "auto", "B_SUPERVISED": "sup", "C_INTERACTIVE": "int", "FIX_BEFORE_SUBMIT": "fix", "NO_PA_REQUIRED": "no_pa"}
_running = {}   # case_id -> thread (one worker per case)


def _order_row(order_id):
    r = sf_rows(f"""SELECT o.ORDER_ID, o.MRN, p.FIRST_NAME||' '||p.LAST_NAME AS PATIENT, p.PAYER_MEMBER_ID AS MEMBER_ID,
                           o.CPT, s.SERVICE, o.ICD10, o.URGENT, o.CRD_RESULT:policy_id::STRING POLICY_ID, c.NAME AS CLINICIAN
                    FROM {DB}.CLINICAL.ORDER_REQUEST o JOIN {DB}.CLINICAL.PATIENT p ON p.MRN = o.MRN
                    JOIN {DB}.CLINICAL.SERVICE_CATALOG s ON s.CPT = o.CPT
                    LEFT JOIN {DB}.CLINICAL.CLINICIAN c ON c.CLINICIAN_ID = o.CLINICIAN_ID
                    WHERE o.ORDER_ID = %s""", [order_id])
    return r[0] if r else None


def decide(order_id):
    """Deterministic pre_route + gate; snowflake-decision only supplies a confirming probability. Persisted."""
    f = steps.facts(order_id, fresh=True)
    if f is None:
        raise KeyError(order_id)
    stop = triage.pre_route(f)
    raw = None
    if stop:
        lane, checks = stop
        probs, ms, path = None, 0, "pre_route"
    else:
        probs, ms, path, raw = triage.decide(f)
        lane, checks = triage.gate(f, probs)
    sf_rows(f"""INSERT INTO {DB}.WORKFLOW.TRIAGE_DECISION (ORDER_ID, PATH, PROBS, GATE_CHECKS, LANE, LATENCY_MS)
                SELECT %s, %s, PARSE_JSON(%s), PARSE_JSON(%s), %s, %s""",
            [order_id, path, json.dumps(probs), json.dumps(checks), lane, ms])
    return {"lane": LANE_OF[lane], "triage_lane": lane, "path": path, "probs": probs, "checks": checks,
            "latency_ms": ms, "facts": f,
            "model_call": None if path == "pre_route" else {"request": triage.build_request(f), "response": raw}}


def submit_order(order_id, demo_batch=None, actor="coordinator", force_lane=None, request_id=None):
    """Create the case, decide the lane, and start the lane worker in the background. Returns the case row.
    force_lane (demo only) skips triage and starts in the given lane, recorded as such in the event log.
    request_id links the case to the EHR request (pa.pa_request) that opened it; status flows back to it."""
    existing = pg_one("SELECT case_id FROM pa.pa_case WHERE order_id=%s AND status NOT IN ('CANCELLED','DENIED','ERROR') "
                      "ORDER BY created_at DESC LIMIT 1", (order_id,))
    if existing:
        if request_id:
            pg_exec("UPDATE pa.pa_case SET request_id=%s WHERE case_id=%s", (request_id, existing["case_id"]))
        return {"case_id": existing["case_id"], "existing": True}
    o = _order_row(order_id)
    if not o:
        raise KeyError(order_id)
    case_id = f"PA-{time.strftime('%Y')}-{uuid.uuid4().hex[:6].upper()}"
    pg_exec("""INSERT INTO pa.pa_case (case_id, order_id, mrn, patient_name, member_id, cpt, service, policy_id, clinician,
                                       urgent, status, orchestrator, demo_batch, metrics, request_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'DECIDING','controller',%s,%s::jsonb,%s)""",
            (case_id, order_id, o["MRN"], o["PATIENT"], o["MEMBER_ID"], o["CPT"], o["SERVICE"], o["POLICY_ID"],
             o.get("CLINICIAN"), bool(o["URGENT"]), demo_batch, json.dumps({"t_submit": time.time()}), request_id))
    ctx = steps.CaseContext(case_id=case_id, order_id=order_id, mrn=o["MRN"], patient=o["PATIENT"], cpt=o["CPT"],
                            policy_id=o["POLICY_ID"] or "", dx=jload(o["ICD10"]) or [])
    ctx.save()
    emit(case_id, "request", "order", "step", actor, summary=f"Order {order_id} submitted for prior auth ({o['CPT']})",
         names=ctx.names())
    _spawn(case_id, _run_decide, case_id, force_lane)
    return {"case_id": case_id, "existing": False}


def _spawn(case_id, fn, *a):
    def wrap():
        try:
            fn(*a)
        except Exception as e:
            traceback.print_exc()
            set_case(case_id, status="ERROR")
            emit(case_id, "route", "controller", "error", "system", summary=f"{type(e).__name__}: {str(e)[:300]}")
        finally:
            _running.pop(case_id, None)
    t = threading.Thread(target=wrap, daemon=True)
    _running[case_id] = t
    t.start()


def _run_decide(case_id, force_lane=None):
    ctx = steps.CaseContext.load(case_id)
    if force_lane:
        emit(case_id, "decide", "triage", "decision", "triage", summary=f"Lane {force_lane}",
             why="started in the Automated lane first; escalates if the packet can't be completed", names=ctx.names())
        set_case(case_id, lane=force_lane, route_reason="started in Automated; escalates if needed", escalation_path=[force_lane])
        return dispatch(case_id, force_lane, via="decide")
    t0 = time.perf_counter()
    d = decide(ctx.order_id)
    failed = [c for c in d["checks"] if not c["pass"]]
    emit(case_id, "decide", "triage", "decision", "triage", tool=d["path"], duration_ms=round((time.perf_counter() - t0) * 1000),
         summary=f"Lane {d['lane']} via {d['path']}" + (f" (p_auto {d['probs'].get('auto'):.2f})" if d["probs"] else ""),
         why="; ".join(c["detail"] for c in failed) or "all checks passed", context={"checks": d["checks"]},
         payload={"facts": d["facts"], "checks": d["checks"], "probs": d["probs"], "model_call": d["model_call"]},
         versions={"model": triage.MODEL, "auto_threshold": triage.AUTO_THRESHOLD, "policy": d["facts"].get("policy_id"),
                   "gate": "triage.gate v1 (6 checks, all must pass)"},
         names=ctx.names())
    set_case(case_id, lane=d["lane"], route_reason="; ".join(c["detail"] for c in failed) or "all checks passed",
             escalation_path=[d["lane"]])
    dispatch(case_id, d["lane"], d["facts"], via="decide",
             reason="; ".join(c["detail"] for c in failed if c["id"] == "required_docs_on_file") if d["lane"] == "int" else None)


def dispatch(case_id, lane, facts=None, via=None, reason=None):
    ctx = steps.CaseContext.load(case_id)
    facts = facts or steps.facts(ctx.order_id)
    emit(case_id, "route", lane, "handoff" if via == "escalate" else "step", "controller", via_edge=via,
         summary=f"Dispatched to {lane}" + (f": {reason}" if reason else ""), names=ctx.names())
    if lane == "no_pa":
        set_case(case_id, status="NO_PA_REQUIRED")
        return
    if lane == "fix":
        set_case(case_id, status="NEEDS_FIX")
        open_task(case_id, "fix", "coordinator", {"checks": [c for c in triage.pre_route(facts)[1]] if triage.pre_route(facts) else []})
        return
    if lane == "auto":
        set_case(case_id, status="BUILDING")
        outcome, out = lane_auto.run(ctx, facts)
        ctx.attempts.append({"lane": "auto", "outcome": outcome, "reason": out if outcome == "stalled" else None})
        ctx.save()
        if outcome == "ready":
            r = release.release(ctx, lane="auto")
            if r["released"]:
                return
            out = "release gate blocked: " + "; ".join(c["detail"] for c in r["reason"])
            ctx.attempts[-1].update(outcome="stalled", reason=out)
            ctx.save()
        return escalate(case_id, "sup", out)
    if lane == "sup":
        res = lane_sup.start(case_id)
        return _after_sup(case_id, res)
    if lane == "int":
        lane_int.start(ctx, reason or "escalated")


def escalate(case_id, to, reason):
    pg_exec("UPDATE pa.pa_case SET lane=%s, escalation_path = array_append(escalation_path, %s) WHERE case_id=%s",
            (to, to, case_id))
    dispatch(case_id, to, via="escalate", reason=reason)


def _after_sup(case_id, res):
    out = (res or {}).get("outcome")
    if out == "handoff":
        ctx = steps.CaseContext.load(case_id)
        ctx.attempts.append({"lane": "sup", "outcome": "handoff", "reason": "coordinator handed off / refine cap"})
        ctx.save()
        escalate(case_id, "int", "Supervised handed off to Interactive")
    elif out == "cancelled":
        set_case(case_id, status="CANCELLED")


# ---------------- human actions ----------------
def _await_interrupt(case_id, want, timeout=8.0):
    """The task opens one node before the graph parks at its interrupt; give a fast click time to catch up."""
    end = time.monotonic() + timeout
    while True:
        at = lane_sup.waiting_on(case_id)
        if at == want or time.monotonic() >= end:
            return at
        time.sleep(0.5)


def review(case_id, action, by, comment=None, items=None):
    """Coordinator decision on a Supervised case: approve | refine | handoff | cancel. items = item ids to re-ask."""
    at = _await_interrupt(case_id, "coordinator")
    if at != "coordinator":
        raise ValueError("case is not waiting for coordinator review" + (f" (it is waiting for {at})" if at else
                         " (the agents are still working on it; try again in a moment)" if busy(case_id) else ""))
    pg_exec("INSERT INTO pa.pa_review (case_id, reviewer, action, comment) VALUES (%s,%s,%s,%s)",
            (case_id, by, {"approve": "approved", "refine": "refine", "handoff": "handoff", "cancel": "cancelled"}[action], comment))
    ctx = steps.CaseContext.load(case_id)
    items = [i for i in (items or []) if isinstance(i, str)][:20]
    emit(case_id, "sup", "review", "review", by,
         summary=f"Coordinator: {action}" + (f" ({', '.join(items)})" if action == "refine" and items else ""),
         why=comment, names=ctx.names())
    if action == "refine":
        set_case(case_id, status="BUILDING")   # agents re-work the flagged items; review reopens at ask_review
    _spawn(case_id, lambda: _after_sup(case_id, lane_sup.resume(
        case_id, {"action": action, "comment": comment, "by": by, "items": items})))


def cosign(case_id, action, by, comment=None, items=None):
    """Clinician co-sign on a Supervised case: cosign | return. items = item ids the clinician questioned."""
    at = _await_interrupt(case_id, "clinician")
    if at != "clinician":
        raise ValueError("case is not waiting for clinician co-sign" + (f" (it is waiting for {at})" if at else
                         " (the agents are still working on it; try again in a moment)" if busy(case_id) else ""))
    pg_exec("INSERT INTO pa.pa_review (case_id, reviewer, action, comment) VALUES (%s,%s,%s,%s)",
            (case_id, by, "cosigned" if action == "cosign" else "returned", comment))
    ctx = steps.CaseContext.load(case_id)
    emit(case_id, "sup", "cosign", "review", by, summary=f"Clinician: {action}", why=comment, names=ctx.names())
    items = [i for i in (items or []) if isinstance(i, str)][:20]
    if action == "cosign":
        set_case(case_id, status="FINALIZING")   # final critic pass + release gate run next (about a minute)
    elif action == "return":
        set_case(case_id, status="BUILDING")     # back through evidence/critic, then coordinator review
    _spawn(case_id, lambda: _after_sup(case_id, lane_sup.resume(
        case_id, {"action": action, "comment": comment, "by": by, "items": items})))


def take_over(case_id, by, reason="coordinator took over"):
    ctx = steps.CaseContext.load(case_id)
    ctx.attempts.append({"lane": (pg_one("SELECT lane FROM pa.pa_case WHERE case_id=%s", (case_id,)) or {}).get("lane"),
                         "outcome": "takeover", "reason": reason})
    ctx.save()
    _spawn(case_id, escalate, case_id, "int", f"{by}: {reason}")


def busy(case_id):
    return case_id in _running


# ---------------- payer responses (PAS ClaimResponse, normalized by fhir_pas.parse_claim_response) ----------------
CASE_STATUS = {"approved": "APPROVED", "approved_modified": "APPROVED", "denied": "DENIED", "pended": "PENDED",
               "info_requested": "INFO_REQUESTED"}


def on_payer_response(case_id, r):
    """Apply a payer decision. info_requested reopens the case: a new Supervised round re-gathers exactly what the
    payer asked for, the coordinator and clinician review it, and release sends a follow-up submission."""
    status = CASE_STATUS.get(r["status"], "PENDED")
    c = pg_one("SELECT submission_seq FROM pa.pa_case WHERE case_id=%s", (case_id,)) or {}
    ctx = steps.CaseContext.load(case_id)
    seq = c.get("submission_seq") or 1
    if ctx:
        ctx.payer_rounds.append({"seq": seq, "status": r["status"], "requests": r.get("requests") or [],
                                 "disposition": r.get("disposition"), "reasons": r.get("reasons") or [],
                                 "auth_number": r.get("auth_number"), "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
        ctx.save()
    pg_exec("UPDATE pa.pa_case SET decision=%s, decision_note=%s, payer_ref=COALESCE(%s, payer_ref), payer_response=%s::jsonb "
            "WHERE case_id=%s", (r.get("auth_number") or r["status"], r.get("disposition"), r.get("claim_id"),
                                 json.dumps(r, default=str), case_id))
    asks = "; ".join(q.get("text") or q.get("linkId") or "" for q in r.get("requests") or [])
    emit(case_id, "payer", "decision", "decision", "payer",
         summary={"APPROVED": f"Payer approved (auth {r.get('auth_number')})", "DENIED": "Payer denied",
                  "INFO_REQUESTED": "Payer requested more information", "PENDED": "Payer pended the request"}[status],
         why=(asks or r.get("disposition") or "; ".join(r.get("reasons") or []))[:300],
         names=ctx.names() if ctx else ())
    pg_exec("UPDATE pa.pa_case SET status=%s WHERE case_id=%s", (status, case_id))   # one status push, with detail, below
    case_status_changed(case_id, status, {"auth_number": r.get("auth_number"), "period": r.get("period"),
                                          "units": r.get("units"), "reasons": r.get("reasons"),
                                          "payer_requests": r.get("requests"), "disposition": r.get("disposition")})
    if status == "INFO_REQUESTED" and ctx:
        targets = [q["linkId"] for q in r.get("requests") or [] if q.get("linkId")]
        note = "Payer requested: " + (asks or r.get("disposition") or "additional information")
        pg_exec("UPDATE pa.pa_case SET lane='sup', escalation_path = array_append(escalation_path, 'sup') WHERE case_id=%s",
                (case_id,))
        emit(case_id, "route", "sup", "handoff", "controller", via_edge="payer_request",
             summary="Reopened in Supervised to answer the payer's request", why=note[:300], names=ctx.names())
        # agents re-gather the requested items first; the coordinator then sees them with the payer's request on top
        _spawn(case_id, lambda: _after_sup(case_id, lane_sup.start(case_id, note=note, targets=targets, round_no=seq + 1)))
