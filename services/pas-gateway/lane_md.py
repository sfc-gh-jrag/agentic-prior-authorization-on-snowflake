"""Physician lane (L2, human-led): a Cortex Agents thread on PA_UM_REVIEWER_AGENT, seeded with the AuthContext so
the physician picks up exactly where auto / nurse stopped.

Mirrors the provider's Interactive lane: every turn carries the live auth request state (authoritative, refreshed now); the
agent cannot write - it ends replies with PROPOSED_DETERMINATION, which the hub validates (allowed outcome, real
criterion ids, units/period inside the request) and dry-runs through the determination gate. The physician applies a
proposal to the draft (or edits it), then signs: that writes the um.review row the gate requires and runs the gate.
Only this lane may deny or approve with changes. Peer-to-peer can be offered on any adverse draft.
"""
import json
import re
import time

import agents as A
import ai_usage
import determination
import steps
from db import auth_row, emit, open_task, pg_exec, pg_one, set_auth, transition

OUTCOMES = ("approved", "modified", "denied", "pended")
PROPOSE_RULES = (
    "\n\nYou cannot decide or write to the auth request. Base every statement on CURRENT AUTH REQUEST STATE above (refreshed for every "
    "message; it overrides anything earlier in this thread). Cite policy criteria by id and the submission evidence by ref. "
    "A denial must rest on a specific criterion contradicted or unsupported by the submitted evidence; prefer requesting "
    "information when evidence is merely missing. End your reply with one line exactly like:\nPROPOSED_DETERMINATION: "
    '[{"outcome":"approved|modified|denied|pended","units":<number or null>,"period_end":"YYYY-MM-DD or null",'
    '"reason_code":"medical_necessity|insufficient_info|quantity_limit|not_eligible|null","criteria":["C1"],'
    '"rationale":"<2-3 sentences the provider will read>","requested":[{"text":"<what is needed>"}]}]'
    "\nGive one to three options, best first. Omit the line only if you need the physician to answer a question first.")
_PROP = re.compile(r"\n?\s*PROPOSED_DETERMINATION:\s*(\[.*\])\s*$", re.S)


def start(ctx, reason):
    conv = A.new_conversation(A.REVIEWER)
    tid = str(conv.id)
    if auth_row(ctx.auth_id)["status"] != "MD_REVIEW":
        transition(ctx.auth_id, "MD_REVIEW")
    set_auth(ctx.auth_id, thread_id=tid)
    open_task(ctx.auth_id, "md_review", "physician", {"reason": reason, "thread_id": tid, "brief": steps.brief(ctx)})
    emit(ctx.auth_id, "md", "takeover", "handoff", "system", summary=f"Referred to physician review: {reason}",
         context={"thread_id": tid, **ctx.handoff()}, run_ref=tid, names=ctx.names())
    seed = ("You are assisting a health-plan physician reviewer on prior-authorization request " + ctx.auth_id
            + ". Everything done so far (earlier review levels):\n" + json.dumps(
                {"brief": steps.brief(ctx), "criteria": ctx.criteria, "score": ctx.score, "attempts": ctx.attempts,
                 "nurse_notes": ctx.notes, "requests_for_information": ctx.rfi, "referral_reason": reason}, default=str)
            + "\nReply with a 3-bullet summary (what is supported, what is not, what is missing) and your recommended determination.")
    return chat(ctx, seed, actor="system")


def _conv(ctx):
    tid = (auth_row(ctx.auth_id) or {}).get("thread_id")
    if not tid:
        raise ValueError("auth request is not in physician review")
    return A.attach_conversation(tid, A.REVIEWER), tid


def human_active(auth_id, seconds=180):
    return bool(pg_one("""SELECT 1 AS x FROM um.event WHERE auth_id=%s AND stage='md' AND actor NOT IN ('demo-bot','system')
                          AND ts > now() - make_interval(secs => %s) LIMIT 1""", (auth_id, seconds)))


def state(ctx):
    """Live auth request state injected into every turn (and shown in the UI)."""
    f = ctx.facts
    c = auth_row(ctx.auth_id)
    draft = ctx.draft or {}
    pv = determination.preview(ctx, "md", draft) if draft.get("outcome") else None
    return {
        "auth_id": ctx.auth_id, "status": c["status"], "review_type": c["review_type"], "due_at": c["due_at"],
        "submission": c["submission_seq"], "service": f.get("service") or f.get("cpt"), "cpt": f.get("cpt"),
        "requested_units": f.get("units"), "requested_period": {"start": f.get("start"), "end": f.get("end")},
        "policy_unit_limit": f.get("max_units"), "dx": f.get("dx"),
        "policy": {k: (f.get("policy") or {}).get(k) for k in ("policy_id", "version", "title")},
        "policy_criteria": [{"id": x["id"], "text": x["text"]} for x in (f.get("policy") or {}).get("criteria") or []],
        "criteria_verdicts": [{k: v.get(k) for k in ("id", "status", "citation", "confidence", "why")} for v in ctx.criteria],
        "score": ctx.score, "administrative_edits": [{k: e[k] for k in ("id", "pass", "detail")} for e in f.get("edits") or []],
        "eligible": f.get("eligible"),
        "provider": f.get("provider"), "evidence": [{k: e.get(k) for k in ("ref", "question", "answer", "title", "source")} for e in f.get("evidence") or []],
        "response_to": f.get("response_to"), "rfi_rounds": len(ctx.rfi), "rfi_cap": int(steps.cfg("max_rfi_rounds", 2)),
        "draft": draft, "draft_gate": pv,
    }


def _proposals(text, ctx):
    m = _PROP.search(text or "")
    if not m:
        return text, []
    try:
        raw = json.loads(m.group(1))
    except ValueError:
        return text[:m.start()].rstrip(), []
    out = []
    for p in raw if isinstance(raw, list) else []:
        d = normalize(ctx, p)
        if d:
            d["gate"] = determination.preview(ctx, "md", d)
            out.append(d)
    return text[:m.start()].rstrip(), out[:3]


def normalize(ctx, p):
    """Validated draft from an agent proposal or the physician's form. None if the outcome isn't allowed."""
    if not isinstance(p, dict) or p.get("outcome") not in OUTCOMES:
        return None
    f = ctx.facts
    ids = {x["id"] for x in (f.get("policy") or {}).get("criteria") or []}
    d = {"outcome": p["outcome"], "rationale": str(p.get("rationale") or "")[:2000],
         "reason_code": p.get("reason_code") if p.get("reason_code") in determination.REASON_CODES else None,
         "criteria": [x for x in (p.get("criteria") or []) if x in ids]}
    if p["outcome"] in ("approved", "modified"):
        try:
            d["units"] = float(p["units"]) if p.get("units") not in (None, "", "null") else None
        except (TypeError, ValueError):
            d["units"] = None
        end = p.get("period_end") or (p.get("period") or {}).get("end")
        if end and str(end) not in ("null", "") and str(end) != f.get("end"):
            d["period"] = {"start": f.get("start"), "end": str(end)[:10]}
        if p["outcome"] == "modified" and not d.get("reason_code"):
            d["reason_code"] = "quantity_limit" if d.get("units") is not None else "medical_necessity"
    if p["outcome"] == "pended":
        d["requested"] = [{"text": str(q.get("text"))[:400]} for q in p.get("requested") or [] if isinstance(q, dict) and q.get("text")]
    return d


def chat(ctx, message, actor="physician"):
    conv, tid = _conv(ctx)
    t0 = time.perf_counter()
    live = "CURRENT AUTH REQUEST STATE (refreshed now; authoritative):\n" + json.dumps(state(ctx), default=str) + "\n\n"
    view = conv.send(live + message + PROPOSE_RULES).result()
    ms = round((time.perf_counter() - t0) * 1000)
    tok = A.usage_tokens(getattr(view, "usage", None))
    usage = ai_usage.parse(getattr(view, "usage", None), getattr(view, "request_id", None))
    tools = []
    for u in getattr(view, "tool_uses", None) or []:
        tu = u.get("tool_use", u) if isinstance(u, dict) else {}
        tools.append(tu.get("name") or tu.get("type") or "tool")
    text, props = _proposals(getattr(view, "text", "") or "", ctx)
    emit(ctx.auth_id, "md", "chat", "tool_call" if tools else "step", actor, agent_fqn=A.REVIEWER,
         tool=",".join(sorted(set(tools))) or None, duration_ms=ms,
         summary=(message if actor != "system" else "context seeded")[:160], why=text[:8000],
         context={"proposals": props}, payload={"user": message, "assistant": text, "proposals": props},
         run_ref=tid, tokens=tok or None, credits_est=(usage["credits"] or A.credits(tok)) if tok else None, names=ctx.names(), usage=usage)
    return {"thread_id": tid, "reply": text, "proposals": props, "ms": ms}


def set_draft(ctx, p, by):
    d = normalize(ctx, p)
    if not d:
        raise ValueError("outcome must be one of " + ", ".join(OUTCOMES))
    ctx.draft = d
    ctx.save()
    pv = determination.preview(ctx, "md", d)
    emit(ctx.auth_id, "md", "draft", "step", by, summary=f"Draft determination: {d['outcome']}"
         + (f", {d['units']:g} unit(s)" if d.get("units") is not None else "") + (f" through {d['period']['end']}" if d.get("period") else ""),
         why=d.get("rationale"), context={"draft": d, "gate": pv}, names=ctx.names())
    return {"draft": d, "gate": pv}


def offer_p2p(ctx, by, note=None):
    c = auth_row(ctx.auth_id)
    pg_exec("INSERT INTO um.review (auth_id, submission_seq, reviewer, role, action, comment) VALUES (%s,%s,%s,'physician','p2p_offered',%s)",
            (ctx.auth_id, c["submission_seq"], by, note))
    open_task(ctx.auth_id, "p2p", "physician", {"note": note, "offered_by": by})
    emit(ctx.auth_id, "md", "p2p", "review", by, summary="Peer-to-peer offered to the ordering provider", why=note, names=ctx.names())


def sign(ctx, by, comment=None):
    """Physician signs the current draft: the review row is the proof the gate checks; then the common gate."""
    d = ctx.draft or {}
    if not d.get("outcome"):
        raise ValueError("no draft determination to sign")
    c = auth_row(ctx.auth_id)
    pg_exec("""INSERT INTO um.review (auth_id, submission_seq, reviewer, role, action, outcome, comment, detail)
               VALUES (%s,%s,%s,'physician','sign',%s,%s,%s::jsonb)""",
            (ctx.auth_id, c["submission_seq"], by, d["outcome"], comment, json.dumps(d, default=str)))
    emit(ctx.auth_id, "md", "sign", "review", by, summary=f"Physician signed: {d['outcome']}", why=comment or d.get("rationale"),
         names=ctx.names())
    return determination.determine(ctx, "md", d, by)
