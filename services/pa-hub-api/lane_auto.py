"""Automated lane: managed CoCo (Cortex Agent SDK coding_agent) running the staged pa-automated-packet skill.

The sandbox is read-only by skill contract; this module writes the cited answers it returns to the answer
overlay so the release gate can see them, and maps every tool_use / tool_result to a pa_event.
Returns ("ready", out) or ("stalled", reason). The controller escalates on stall.
"""
import json
import os
import time

import agents as A
import ai_usage
from db import DB, emit, env, set_case, sf_rows

SKILL_PATH = env("PA_SKILL_PATH", f"@{DB}.AI.PA_SKILLS/pa_automated_packet/{env('SKILL_VERSION', 'v3')}")
TIMEOUT_S = float(env("AUTO_TIMEOUT_S", "360"))


def _name(ev):
    return str(getattr(ev, "event", None) or (ev.get("event") if isinstance(ev, dict) else type(ev).__name__))


def _data(ev):
    d = getattr(ev, "data", ev)
    return d if isinstance(d, dict) else {}


def _tool_label(tu):
    name = tu.get("name") or tu.get("type") or "tool"
    inp = tu.get("input") or {}
    sql = inp.get("sql") or inp.get("query") or ""
    for fqn in (A.COVERAGE, A.EVIDENCE, A.CRITIC, A.COORDINATOR):
        if fqn in str(sql):
            return name, fqn
    return name, None


def run(ctx, facts):
    prompt = (f"Use the pa-automated-packet skill. ORDER_ID={ctx.order_id}. CASE_REF={ctx.case_id}. Case context: "
              + json.dumps({"order_id": ctx.order_id, "mrn": ctx.mrn, "cpt": ctx.cpt, "policy_id": ctx.policy_id,
                            "dx": ctx.dx, "dtr": [{"id": i["item_id"], "answered": i["answered"], "cited": i["cited"],
                                                   "required": i["required"], "type": i.get("type")} for i in facts["items"]],
                            "attempts": ctx.attempts}, default=str)
              + " Follow the procedure and return only the output JSON.")
    body = {"messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            "permission_policy": "always_allow", "models": {"orchestration": "auto"},
            "stage_skills": [{"name": "pa-automated-packet", "path": SKILL_PATH}]}
    emit(ctx.case_id, "auto", "coco_start", "step", "managed-coco", tool="coding_agent",
         summary=f"Managed CoCo started with skill {SKILL_PATH.rsplit('/', 2)[-2]}/{SKILL_PATH.rsplit('/', 1)[-1]}",
         payload={"request": body}, versions={"skill": SKILL_PATH, "orchestration_model": "auto"},
         names=ctx.names())
    t0, open_tools, final, run_ref, tokens = time.time(), {}, "", None, 0
    # CoCo calls the specialists itself: attribute their turns from observability traces (live, ~10 s)
    # Match on the case id (unique per run), not the order id or MRN: demo order ids repeat after every reset, so a
    # still-running earlier run would otherwise be counted against the new case.
    ai_usage.watch(ctx.case_id, ctx.case_id, "auto", [A.COVERAGE, A.EVIDENCE, A.CRITIC])
    try:
        return _run(ctx, facts, body, t0, open_tools, final, run_ref, tokens)
    finally:
        ai_usage.unwatch(ctx.case_id)


def _run(ctx, facts, body, t0, open_tools, final, run_ref, tokens):
    coco = ai_usage.parse(None)
    try:
        for ev in A.coding_agent_stream(body):
            if time.time() - t0 > TIMEOUT_S:
                return "stalled", f"Automated lane exceeded {int(TIMEOUT_S)} s budget"
            n, d = _name(ev), _data(ev)
            run_ref = run_ref or d.get("run_id") or d.get("request_id")
            if n == "response.tool_use":
                tu = d.get("tool_use", d)
                tool, fqn = _tool_label(tu)
                open_tools[tu.get("tool_use_id")] = (time.time(), tool, fqn, tu.get("input"))
            elif n == "response.tool_result":
                tr = d.get("tool_result", d)
                started, tool, fqn, tin = open_tools.pop(tr.get("tool_use_id"), (time.time(), tr.get("name", "tool"), None, None))
                txt = " ".join(c.get("text", "") for c in tr.get("content", []) if isinstance(c, dict))
                emit(ctx.case_id, "auto", (fqn or tool).split(".")[-1].lower(), "tool_call", "managed-coco",
                     agent_fqn=fqn, tool=tool, duration_ms=round((time.time() - started) * 1000),
                     summary=f"{tool}{' -> ' + fqn.split('.')[-1] if fqn else ''}: {tr.get('status', 'ok')}",
                     payload={"tool_input": tin, "tool_result": txt[:20000], "status": tr.get("status")}, run_ref=run_ref,
                     versions={"skill": SKILL_PATH, **({"agent": fqn} if fqn else {})}, names=ctx.names())
            elif n == "response.text":
                final = d.get("text", final)
            elif n == "response":
                # CoCo's own model usage (orchestration): metadata.usage on the final response event
                md = d.get("metadata") or {}
                coco = ai_usage.parse(md.get("usage") or d.get("usage"),
                                      f"coco-{ctx.case_id}-{run_ref or md.get('created_on') or int(time.time() * 1000)}")
                tokens = coco["total"] or tokens
                ai_usage.record(ctx.case_id, "auto", "MANAGED_COCO", coco, ms=round((time.time() - t0) * 1000))
            elif "error" in n:
                return "stalled", f"CoCo error: {json.dumps(d, default=str)[:200]}"
    except Exception as e:
        return "stalled", f"CoCo run failed: {e}"
    out = A.extract_json(final)
    set_case(ctx.case_id, run_id=run_ref)
    emit(ctx.case_id, "auto", "coco_result", "decision", "managed-coco", duration_ms=round((time.time() - t0) * 1000),
         summary=f"CoCo returned status={out.get('status', 'none')}, readiness {out.get('readiness')}",
         why=out.get("escalation_reason"), citations=[a.get("citation") for a in out.get("answers", []) if a.get("citation")],
         payload={"output": out, "final_text": final}, run_ref=run_ref, tokens=tokens or None,
         credits_est=ai_usage.estimate(coco["model"], coco["tin"], coco["tout"], coco["tcr"], coco["tcw"]) if tokens else None,
         versions={"skill": SKILL_PATH},
         names=ctx.names())
    if not out:
        return "stalled", "CoCo returned no parseable JSON"
    ctx.answers = [{"id": a.get("question_id"), "answer": a.get("answer"), "citation": a.get("citation"), "quote": a.get("quote"),
                    "by": a.get("agent") or "managed-coco"} for a in out.get("answers", [])]
    ctx.draft = {"coco": {k: out.get(k) for k in ("status", "readiness", "gaps", "attachments", "steps")}}
    if out.get("status") != "ready":
        # a stalled run's answers ride along as context only; they never reach the gate
        return "stalled", out.get("escalation_reason") or "; ".join(out.get("gaps") or []) or "CoCo stalled"
    # cited answers -> overlay (questionnaire ids only). An answer that only confirms the EHR's DTR answer from the
    # same source is not re-written, so the EHR's quote and information-origin survive.
    qids = {i["item_id"] for i in facts["items"]}
    ehr = {r["ITEM_ID"]: r for r in sf_rows(
        f"SELECT ITEM_ID, ANSWER::STRING ANSWER, SOURCE_DOC, SOURCE_SPAN FROM {DB}.CLINICAL.V_EFFECTIVE_RESPONSE "
        f"WHERE ORDER_ID = %s", [ctx.order_id])}
    rows = []
    for a in out.get("answers", []):
        qid, ans, cite = a.get("question_id"), str(a.get("answer", "")), a.get("citation")
        if qid not in qids or not cite or ans.lower() == "unknown":
            continue
        cur = ehr.get(qid)
        if cur and cur["SOURCE_DOC"] == cite and str(cur["ANSWER"]).strip('"').lower() == ans.strip('"').lower():
            continue
        quote = (a.get("quote") or (cur["SOURCE_SPAN"] if cur and cur["SOURCE_DOC"] == cite else "") or "")[:400] or None
        rows.append([ctx.order_id, qid, ans, cite, quote, ctx.case_id])
    if rows:   # one round trip for all answers
        sf_rows(f"INSERT INTO {DB}.CLINICAL.ANSWER_OVERLAY (ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY, CASE_ID) "
                + " UNION ALL ".join(["SELECT %s, %s, TO_VARIANT(%s), %s, %s, 'managed-coco', %s"] * len(rows)),
                [v for r in rows for v in r])
    return "ready", out
