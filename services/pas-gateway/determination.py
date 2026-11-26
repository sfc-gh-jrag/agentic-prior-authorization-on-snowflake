"""Determination gate: common to every review level, then the notice into um.outbox.

Checks (all blocking except sla): authority (the level may issue this outcome), human_policy (proven from um.review
rows for this submission, not from caller flags), basis (approvals stand on clean edits and met/exempt criteria;
denials cite a policy criterion), within_request (approved units/period never exceed the request; a modification
must actually reduce it), request_info (pends name what is needed, within the RFI cap), notice_complete, and the
CMS-0057-F clock (informational: a late decision is still sent). The status moves to NOTIFYING only together with an
outbox row, so an auth request never looks decided without a notice queued.
"""
import hashlib
import json
from datetime import datetime, timezone

import notice
import steps
from db import (DB, IllegalTransition, bg, auth_row, close_all_tasks, dumps, emit, jload, pg_exec, pg_one, sf_rows,
                transition)

AUTHORITY = {"auto": {"approved", "pended"}, "nurse": {"approved", "pended"}, "md": {"approved", "modified", "denied", "pended"}}
REVIEW_STATUS = {"auto": "AUTO_REVIEW", "nurse": "NURSE_REVIEW", "md": "MD_REVIEW"}
ROLE = {"auto": None, "nurse": "nurse", "md": "physician"}
REASON_CODES = {"medical_necessity": "Does not meet medical-necessity criteria", "not_covered": "Not a covered benefit",
                "not_eligible": "Member not eligible on the service date", "insufficient_info": "Insufficient information",
                "quantity_limit": "Exceeds policy quantity limit", "duplicate": "Duplicate of an existing authorization"}


def _human_proof(c, lane, outcome):
    """The review row that authorizes this determination (None for auto)."""
    if lane == "auto":
        return {"ok": True, "detail": "none required (L0 auto)"}
    want = {"nurse": ("nurse", "approve" if outcome == "approved" else "request_info"),
            "md": ("physician", "sign")}[lane]
    r = pg_one("""SELECT review_id, reviewer, action, outcome, created_at FROM um.review WHERE auth_id=%s AND submission_seq=%s
                  AND role=%s AND action=%s ORDER BY created_at DESC LIMIT 1""", (c["auth_id"], c["submission_seq"], *want))
    if not r or (lane == "md" and r["outcome"] != outcome):
        return {"ok": False, "detail": f"no {want[0]} '{want[1]}' review recorded for submission {c['submission_seq']}"
                                       + (f" with outcome {outcome}" if lane == "md" else "")}
    return {"ok": True, "detail": f"{want[0]} {r['reviewer']} {want[1]} (review #{r['review_id']})", "review_id": r["review_id"]}


def _period_ok(req_start, req_end, p):
    if not p:
        return True
    return (not req_start or (p.get("start") or req_start) >= req_start) and (not req_end or (p.get("end") or req_end) <= req_end)


def check(ctx, lane, d):
    """Run the gate without side effects. d = {outcome, units?, period?, reason_code?, criteria?, rationale?, requested?}."""
    c = auth_row(ctx.auth_id)
    f = ctx.facts
    o = d.get("outcome")
    s = ctx.score or {}
    exempt = bool(steps.cfg("gold_card_exempt", True)) and (f.get("provider") or {}).get("gold_card")
    req_units = float(f.get("units") or 1)
    checks = [{"id": "authority", "pass": o in AUTHORITY[lane],
               "detail": f"{lane} may issue {', '.join(sorted(AUTHORITY[lane]))}" + ("" if o in AUTHORITY[lane] else f"; not {o}")}]
    hp = _human_proof(c, lane, o)
    checks.append({"id": "human_policy", "pass": hp["ok"], "detail": hp["detail"]})
    if o == "approved":
        basis = not f["hard_fails"] and not s.get("not_met") and (lane != "auto" or s.get("all_met") or exempt)
        why = ("; ".join(e["detail"] for e in f["hard_fails"]) if f["hard_fails"] else
               f"{s.get('not_met')} criterion(s) contradicted - refer to a physician" if s.get("not_met") else
               "criteria not all met (auto approves only on met or gold-card-exempt criteria)" if lane == "auto" and not (s.get("all_met") or exempt)
               else f"edits clean; criteria {s.get('met')}/{s.get('total')} met" + (" (gold-card exemption)" if exempt and not s.get("all_met") else ""))
        checks.append({"id": "basis", "pass": bool(basis), "detail": why})
    if o == "denied":
        ids = {x["id"] for x in (f.get("policy") or {}).get("criteria") or []}
        cited = [x for x in d.get("criteria") or [] if x in ids] or ([] if d.get("reason_code") != "not_eligible" else ["eligibility"])
        ok = bool(cited) and d.get("reason_code") in REASON_CODES and len(d.get("rationale") or "") >= 20
        checks.append({"id": "deny_cited", "pass": ok, "detail": (f"cites {', '.join(cited)}; reason {d.get('reason_code')}" if ok
                       else "a denial needs a reason code, the policy criterion it rests on, and a rationale (20+ chars)")})
    if o in ("approved", "modified"):
        units = float(d.get("units") if d.get("units") is not None else req_units)
        period = d.get("period")
        within = units <= req_units and _period_ok(f.get("start"), f.get("end"), period)
        reduced = units < req_units or (period and (period.get("end") or f.get("end")) < (f.get("end") or ""))
        ok = within and (o == "approved" and units == req_units and not period or o == "modified" and bool(reduced))
        checks.append({"id": "within_request", "pass": bool(ok),
                       "detail": f"{int(units) if units == int(units) else units} of {int(req_units)} unit(s)"
                                 + (f", {period.get('start')}..{period.get('end')}" if period else "")
                                 + ("" if ok else " - approved must equal the request; modified must reduce it and stay inside it")})
        if o == "modified":
            checks.append({"id": "modify_reason", "pass": bool(d.get("rationale")) and d.get("reason_code") in REASON_CODES,
                           "detail": "reason code and rationale for the change" if d.get("rationale") else "a modification needs a rationale"})
    if o == "pended":
        req = [q for q in d.get("requested") or [] if (q.get("text") or "").strip()]
        cap = int(steps.cfg("max_rfi_rounds", 2))
        rounds = len(ctx.rfi)
        ok = bool(req) and (rounds < cap or lane == "md")
        checks.append({"id": "request_info", "pass": ok,
                       "detail": (f"{len(req)} item(s) requested; round {rounds + 1} of {cap}" if ok else
                                  "name at least one item the plan needs" if not req else
                                  f"RFI cap reached ({cap}); refer to a physician")})
    due = c["due_at"]
    now = datetime.now(timezone.utc)
    checks.append({"id": "sla", "pass": now <= due, "blocking": False,
                   "detail": f"{'within' if now <= due else 'PAST'} {c['review_type']} clock (due {due:%Y-%m-%d %H:%M} UTC)"})
    return checks, c


def determine(ctx, lane, d, by):
    """Gate + notice. Returns {sent, checks}. Moves REVIEW -> DETERMINING -> NOTIFYING (or back to REVIEW if blocked)."""
    try:
        transition(ctx.auth_id, "DETERMINING")
    except IllegalTransition as e:
        return {"sent": False, "checks": [{"id": "state", "pass": False, "detail": str(e)}]}
    checks, c = check(ctx, lane, d)
    blocking = [x for x in checks if not x["pass"] and x.get("blocking", True)]
    ok = not blocking
    o = d["outcome"]
    emit(ctx.auth_id, "determine", "gate", "decision", "determination-gate",
         summary=("PASS" if ok else "BLOCKED") + f" - {o} by {lane}: "
                 + ", ".join(f"{x['id']}={'ok' if x['pass'] else 'no'}" for x in checks),
         why="; ".join(f"{x['id']}: {x['detail']}" for x in checks), context={"checks": checks},
         payload={"checks": checks, "determination": d, "score": ctx.score, "criteria": ctx.criteria, "lane": lane, "by": by},
         versions={"gate": "determination v1", "authority": sorted(AUTHORITY[lane]), "config": steps.cfg("version", "default"),
                   "policy": f"{(ctx.facts.get('policy') or {}).get('policy_id')} v{(ctx.facts.get('policy') or {}).get('version')}"},
         names=ctx.names())
    if not ok:
        transition(ctx.auth_id, REVIEW_STATUS[lane])
        return {"sent": False, "checks": checks}
    seq = c["submission_seq"]
    f = ctx.facts
    req_units = float(f.get("units") or 1)
    det = {"outcome": o, "lane": lane, "decided_by": by, "reviewer_role": ROLE[lane], "submission_seq": seq,
           "decided_at": datetime.now(timezone.utc).isoformat(), "rationale": (d.get("rationale") or _default_rationale(ctx, o))[:2000],
           "reason_code": d.get("reason_code"), "requested": d.get("requested") if o == "pended" else None,
           "citations": [f"{(f.get('policy') or {}).get('policy_id')} {x}" for x in (d.get("criteria") or [])] or None,
           "p2p_available": o in ("denied", "modified")}
    if o in ("approved", "modified"):
        det["auth_number"] = "AUTH-" + ctx.auth_id[-6:] + (f"-{seq}" if seq > 1 else "")
        det["approved_units"] = float(d["units"]) if d.get("units") is not None else req_units
        det["approved_period"] = d.get("period") or {"start": f.get("start"), "end": f.get("end")}
    body = notice.claim_response(c, det)
    det["notice_sha256"] = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    pg_exec("""INSERT INTO um.outbox (auth_id, submission_seq, kind, payload) VALUES (%s,%s,'notice',%s::jsonb)
               ON CONFLICT (auth_id, submission_seq, kind) DO NOTHING""", (ctx.auth_id, seq, dumps(body)))
    if o == "pended":
        ctx.rfi.append({"seq": seq, "items": det["requested"], "at": det["decided_at"], "by": by})
        ctx.save()
    transition(ctx.auth_id, "NOTIFYING", determination=det, auth_number=det.get("auth_number"))
    close_all_tasks(ctx.auth_id, by)
    emit(ctx.auth_id, "notice", "outbox", "step", "determination-gate",
         summary=f"{notice.ACTION[o][0]} {notice.ACTION[o][1]} queued to provider" + (f" (auth {det['auth_number']})" if det.get("auth_number") else ""),
         why=det["rationale"][:300], payload={"notice": body, "determination": det},
         versions={"pas_profile": "ClaimResponse (PAS)", "submission": seq}, names=ctx.names())
    rec = {**det, "auth_id": ctx.auth_id, "provider_case": c["provider_case"], "review_action": notice.ACTION[o][0],
           "gate_checks": checks, "notice": body, "sla_due_at": c["due_at"].isoformat()}
    bg(lambda: sf_rows(f"CALL {DB}.WORKFLOW.RECORD_DETERMINATION(PARSE_JSON(%s))", [dumps(rec)]))
    return {"sent": True, "checks": checks, "determination": det}


def _default_rationale(ctx, o):
    pol = (ctx.facts.get("policy") or {}).get("policy_id")
    s = ctx.score or {}
    if o == "approved":
        return (f"Approved: {s.get('met')}/{s.get('total')} {pol} criteria met by the submitted documentation."
                if s.get("all_met") else f"Approved per {pol}.")
    if o == "pended":
        return "Additional information is needed to complete the review."
    return f"Determination per {pol}."


def preview(ctx, lane, d):
    """Dry run for the UI / agent verdict. The reviewer's own sign-off is what satisfies human_policy, so a preview
    reports it as pending rather than failed."""
    checks, _ = check(ctx, lane, d)
    for x in checks:
        if x["id"] == "human_policy" and not x["pass"]:
            x.update({"pass": True, "pending": True, "detail": f"recorded when the {ROLE[lane]} signs"})
    return {"ok": all(x["pass"] for x in checks if x.get("blocking", True)), "checks": checks}
