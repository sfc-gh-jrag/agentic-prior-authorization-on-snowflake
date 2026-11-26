"""Per-auth request and overview metrics, derived only from um.event / um.auth_request / um.review (no extra bookkeeping).

Business: turnaround (receipt to determination, excluding time pended for information), CMS-0057-F clock status,
reviewer touches, reviewer minutes (estimate: actions x configurable minutes), first-pass determination (no RFI).
Technical: per-step latency, agent calls, tokens, est. credits, gate blocks.
"""
import ai_usage
from db import env, pg_exec, pg_one

MIN_PER = {"nurse": float(env("MIN_PER_NURSE_REVIEW", "12")), "physician": float(env("MIN_PER_MD_REVIEW", "20")),
           "chat": float(env("MIN_PER_MD_CHAT", "2"))}
MANUAL_BASELINE_MIN = float(env("UM_MANUAL_BASELINE_MIN", "35"))   # typical fully-manual UM review


def auth_request(auth_id):
    c = pg_one("SELECT auth_id, status, lane, escalation_path, created_at, decided_at, due_at, clock_paused_s, submission_seq "
               "FROM um.auth_request WHERE auth_id=%s", (auth_id,))
    if not c:
        return {}
    ev = pg_exec("SELECT ts, stage, node, kind, actor, agent_fqn, summary, duration_ms, tokens, credits_est FROM um.event "
                 "WHERE auth_id=%s ORDER BY seq", (auth_id,), fetch=True)
    rv = pg_exec("SELECT role, action FROM um.review WHERE auth_id=%s", (auth_id,), fetch=True)
    chats = sum(1 for e in ev if e["stage"] == "md" and e["node"] == "chat" and e["actor"] not in ("system",))
    touches = sum(1 for r in rv if r["action"] != "p2p_offered")
    staff = sum(MIN_PER["nurse"] if r["role"] == "nurse" else MIN_PER["physician"] for r in rv if r["action"] in ("approve", "request_info", "refer", "sign")) \
        + chats * MIN_PER["chat"]
    tat = (c["decided_at"] - c["created_at"]).total_seconds() - (c["clock_paused_s"] or 0) if c["decided_at"] else None
    steps = {}
    for e in ev:
        if e["duration_ms"]:
            k = f"{e['stage']}.{e['node']}"
            s = steps.setdefault(k, {"step": k, "calls": 0, "ms": 0})
            s["calls"] += 1
            s["ms"] += e["duration_ms"]
    hist = pg_one("""SELECT count(*) AS n, count(*) FILTER (WHERE status IN ('APPROVED','MODIFIED')) AS approved
                     FROM um.auth_request WHERE lane=%s AND auth_id<>%s AND status IN ('APPROVED','MODIFIED','DENIED','PENDED_INFO')""",
                  (c["lane"], auth_id)) or {}
    return {
        "business": {
            "turnaround_s": round(tat) if tat is not None else None,
            "within_sla": (c["decided_at"] <= c["due_at"]) if c["decided_at"] else None,
            "due_at": c["due_at"], "reviewer_touches": touches, "reviewer_minutes": round(staff, 1),
            "reviewer_minutes_saved": round(max(0, MANUAL_BASELINE_MIN - staff), 1) if c["decided_at"] else None,
            "first_pass": c["submission_seq"] == 1 and c["status"] in ("APPROVED", "MODIFIED", "DENIED"),
            "rfi_rounds": sum(1 for e in ev if e["stage"] == "notice" and e["node"] == "outbox" and "A4" in (e["summary"] or "")),
            "lane_history": {"n": hist.get("n") or 0, "approved": hist.get("approved") or 0},
            "assumptions": {"min_per": MIN_PER, "manual_baseline_min": MANUAL_BASELINE_MIN,
                            "credits_per_mtok": float(env("CREDITS_PER_MTOK", "2.2"))},
        },
        "ai": ai_usage.for_key(auth_id),
        "technical": {
            "steps": sorted(steps.values(), key=lambda s: -s["ms"]),
            "agent_calls": sum(1 for e in ev if e["agent_fqn"]),
            "tokens": sum(e["tokens"] or 0 for e in ev),
            "credits_est": round(sum(float(e["credits_est"] or 0) for e in ev), 4),
            "gate_blocks": sum(1 for e in ev if e["stage"] == "determine" and (e["summary"] or "").startswith("BLOCKED")),
            "errors": sum(1 for e in ev if e["kind"] == "error"), "events": len(ev),
        },
    }


def overview():
    k = pg_one("""SELECT count(*) AS auth_requests,
                         count(*) FILTER (WHERE status IN ('APPROVED','MODIFIED','DENIED')) AS decided,
                         count(*) FILTER (WHERE status IN ('APPROVED','MODIFIED','DENIED') AND escalation_path = ARRAY['auto']) AS auto_decided,
                         count(*) FILTER (WHERE status = 'PENDED_INFO') AS pended,
                         count(*) FILTER (WHERE status NOT IN ('APPROVED','MODIFIED','DENIED','WITHDRAWN','PENDED_INFO')) AS open,
                         count(*) FILTER (WHERE status NOT IN ('APPROVED','MODIFIED','DENIED','WITHDRAWN','PENDED_INFO')
                                          AND due_at < now() + interval '24 hours') AS due_24h,
                         count(*) FILTER (WHERE decided_at IS NOT NULL AND decided_at <= due_at) AS within_sla,
                         count(*) FILTER (WHERE decided_at IS NOT NULL) AS with_decision,
                         round(avg(EXTRACT(EPOCH FROM (decided_at - created_at)) - clock_paused_s) FILTER (WHERE decided_at IS NOT NULL)) AS avg_tat_s,
                         (SELECT count(*) FROM um.task WHERE state='open') AS open_tasks
                  FROM um.auth_request""")
    lanes = pg_exec("""SELECT escalation_path[1] AS first_lane, lane AS final_lane, count(*) AS n,
                              count(*) FILTER (WHERE status IN ('APPROVED','MODIFIED')) AS approved,
                              count(*) FILTER (WHERE status = 'DENIED') AS denied,
                              count(*) FILTER (WHERE status = 'PENDED_INFO') AS pended
                       FROM um.auth_request WHERE lane IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2""", fetch=True)
    return {"kpis": k, "lanes": lanes, "ai": ai_usage.overview()}
