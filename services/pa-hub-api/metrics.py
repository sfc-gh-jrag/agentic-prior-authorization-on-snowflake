"""Per-case and overview metrics, derived only from pa_event / pa_case (no extra bookkeeping).

Business: time to submit, staff minutes (estimate: human actions x a configurable minutes-per-action), human
touches (interventions), pend avoided (payer decided on its first response), lane history (other cases with a payer
decision in the same lane). Technical: per-step latency, agent calls, tokens, est. credits, retries.
"""
import ai_usage
from db import env, pg_exec, pg_one

MIN_PER_TOUCH = {"review": float(env("MIN_PER_REVIEW", "6")), "answer": float(env("MIN_PER_ANSWER", "3")),
                 "chat": float(env("MIN_PER_CHAT", "2")), "fix": float(env("MIN_PER_FIX", "10"))}
MANUAL_BASELINE_MIN = float(env("MANUAL_BASELINE_MIN", "45"))   # typical fully-manual PA packet


def case(case_id):
    c = pg_one("SELECT case_id, status, lane, escalation_path, sendback_count, readiness, created_at, updated_at "
               "FROM pa.pa_case WHERE case_id=%s", (case_id,))
    if not c:
        return {}
    ev = pg_exec("SELECT ts, stage, node, kind, actor, agent_fqn, summary, duration_ms, tokens, credits_est FROM pa.pa_event "
                 "WHERE case_id=%s ORDER BY seq", (case_id,), fetch=True)
    t0 = ev[0]["ts"] if ev else c["created_at"]
    sub = next((e["ts"] for e in ev if e["stage"] == "submit"), None)
    humans = [e for e in ev if not e["agent_fqn"] and e["actor"] not in ("system", "release-gate", "controller", "triage", "managed-coco", "outbox-relay", "payer")
              and (e["kind"] == "review" or (e["stage"] == "int" and e["node"] in ("answer", "chat")))]
    # touches = interventions: each review/co-sign/fix decision is one; a whole Interactive session (from the
    # hand-off to sign-off, however many answers or retries) is one.
    sessions, in_session = 0, False
    for e in ev:
        if e["stage"] == "int" and e["node"] == "takeover":
            in_session = False
        elif e in humans and e["stage"] == "int" and not in_session:
            sessions, in_session = sessions + 1, True
    touches = sum(1 for e in humans if e["stage"] != "int") + sessions
    if c["lane"] == "fix":   # the fix itself is the work; its acknowledgement isn't a second review
        staff = MIN_PER_TOUCH["fix"] + sum(MIN_PER_TOUCH["review"] for e in humans if e["kind"] == "review" and e["node"] != "fix")
    else:
        staff = sum(MIN_PER_TOUCH["review"] if e["kind"] == "review" else MIN_PER_TOUCH.get(e["node"], 2) for e in humans)
    # pend avoided only once the payer has answered: decided on the first response with no pend / info request
    pay = [e["summary"] or "" for e in ev if e["stage"] == "payer" and e["node"] == "decision"]
    pend_avoided = None if not pay else pay[0].startswith(("Payer approved", "Payer denied"))
    hist = pg_one("""SELECT count(*) AS n, count(*) FILTER (WHERE status = 'APPROVED') AS approved
                      FROM pa.pa_case WHERE lane = %s AND case_id <> %s
                        AND status IN ('APPROVED','DENIED','PENDED','INFO_REQUESTED')""", (c["lane"], case_id)) or {}
    agent_ev = [e for e in ev if e["agent_fqn"]]
    steps = {}
    for e in ev:
        if e["duration_ms"]:
            k = f"{e['stage']}.{e['node']}"
            s = steps.setdefault(k, {"step": k, "calls": 0, "ms": 0})
            s["calls"] += 1
            s["ms"] += e["duration_ms"]
    retries = sum(1 for e in ev if e["kind"] == "error") + (c["sendback_count"] or 0)
    return {
        "business": {
            "time_to_submit_s": round((sub - t0).total_seconds()) if sub else None,
            "staff_minutes": round(staff, 1),
            "staff_minutes_saved": round(max(0, MANUAL_BASELINE_MIN - staff), 1) if sub else None,
            "pend_avoided": pend_avoided, "payer_answered": bool(pay),
            "lane_history": {"n": hist.get("n") or 0, "approved": hist.get("approved") or 0},
            "lane": c["lane"], "escalation_path": c["escalation_path"], "human_touches": touches,
            "assumptions": {"min_per_touch": MIN_PER_TOUCH, "fix_lane_min": MIN_PER_TOUCH["fix"],
                            "manual_baseline_min": MANUAL_BASELINE_MIN, "credits_per_mtok": float(env("CREDITS_PER_MTOK", "2.2"))},
        },
        "ai": ai_usage.for_key(case_id),
        "technical": {
            "steps": sorted(steps.values(), key=lambda s: -s["ms"]),
            "agent_calls": len(agent_ev),
            "tokens": sum(e["tokens"] or 0 for e in ev),
            "credits_est": round(sum(float(e["credits_est"] or 0) for e in ev), 4),
            "retries": retries, "events": len(ev),
        },
    }


def overview():
    """Worklist KPIs + per-lane outcome history (trust signal)."""
    k = pg_one("""SELECT count(*) AS cases,
                         count(*) FILTER (WHERE status IN ('SUBMITTED','PENDED','APPROVED','DENIED')) AS submitted,
                         count(*) FILTER (WHERE status = 'APPROVED') AS approved,
                         count(*) FILTER (WHERE status = 'PENDED') AS pended,
                         count(*) FILTER (WHERE status IN ('BUILDING','DECIDING','RELEASING')) AS in_flight,
                         (SELECT count(*) FROM pa.pa_task WHERE state='open') AS open_tasks
                  FROM pa.pa_case""")
    lanes = pg_exec("""SELECT escalation_path[1] AS first_lane, lane AS final_lane, count(*) AS n,
                              count(*) FILTER (WHERE status IN ('RELEASING','SUBMITTED','APPROVED')) AS clean,
                              count(*) FILTER (WHERE status = 'PENDED') AS pended,
                              count(*) FILTER (WHERE status = 'DENIED') AS denied
                       FROM pa.pa_case WHERE lane IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2""", fetch=True)
    return {"kpis": k, "lanes": lanes, "ai": ai_usage.overview()}
