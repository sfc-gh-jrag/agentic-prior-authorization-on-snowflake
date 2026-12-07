"""Interactive lane: a Cortex Agents thread (SDK Conversation) on the Coordinator agent, seeded with the
CaseContext so the human picks up exactly where Automated/Supervised stopped. The human can chat, record
an answer with a chart source, and sign off, which goes to the common release gate.
"""
import json
import re
import time

import agents as A
import ai_usage
import release
import steps
from db import DB, close_task, emit, jload, open_task, pg_one, run_all, set_case, sf_rows


def start(ctx, reason):
    conv = A.new_conversation(A.COORDINATOR)
    tid = str(conv.id)
    set_case(ctx.case_id, status="INTERACTIVE", run_id=f"int:{tid}")
    seed = ("You are helping a PA coordinator finish case " + ctx.case_id + ". What has been done so far:\n"
            + json.dumps({"order_id": ctx.order_id, "mrn": ctx.mrn, "cpt": ctx.cpt, "policy_id": ctx.policy_id,
                          "criteria": ctx.criteria, "answers": ctx.answers, "gate": ctx.gate,
                          "attempts": ctx.attempts, "reviewer_notes": ctx.reviewer_notes, "escalation_reason": reason},
                         default=str)
            + "\nReply with a 3-bullet summary of what is still missing and the single best next action. Files listed in "
              "available_in_chart_folder below are real documents for this patient that are not attached yet: check them "
              "before saying a document is missing, and propose attaching the matching one.")
    seed += PROPOSE_RULES
    open_task(ctx.case_id, "takeover", "coordinator", {"reason": reason, "thread_id": tid})
    emit(ctx.case_id, "int", "takeover", "handoff", "system", summary=f"Handed to Interactive: {reason}",
         context={"thread_id": tid, "attempts": ctx.attempts}, run_ref=tid, names=ctx.names())
    return chat(ctx, seed, tid=tid, actor="system")


def _conv(ctx):
    r = pg_one("SELECT run_id FROM pa.pa_case WHERE case_id=%s", (ctx.case_id,))
    tid = (r or {}).get("run_id", "") or ""
    if not tid.startswith("int:"):
        raise ValueError("case is not in the Interactive lane")
    return A.attach_conversation(tid[4:], A.COORDINATOR), tid[4:]


# The agent has read-only tools. When the fix is a write, it proposes it; the coordinator applies it with one click
# (attributed to the person, then the same release gate). Each turn carries the live case state (state()) so the
# agent never reasons from the stale handoff snapshot, and the hub appends its own deterministic verdict.
PROPOSE_RULES = ("\n\nYou cannot write to the case yourself. Base every statement about readiness on CURRENT CASE STATE "
                 "above (it is refreshed for every message and overrides anything earlier in this thread). List EVERY "
                 "change still needed, not just one. End your reply with one line exactly like:\nPROPOSED_ACTIONS: "
                 '[{"type":"record_answer","item_id":"q2","answer":"<value>","source_doc":"<NOTE_ID or attached path>","why":"<short reason>"},'
                 ' {"type":"attach_document","item_id":"q3","source_doc":"<path from available_in_chart_folder>","why":"<short reason>"}]'
                 "\nUse attach_document for attachment items, choosing a file listed in available_in_chart_folder. For "
                 "record_answer cite a NOTE_ID for this patient or a path in attached_to_order (or one you propose to "
                 "attach in the same list). Answers must carry every fact the policy criteria need, verbatim from the "
                 "source (e.g. histology AND stage AND driver-mutation status, not just the diagnosis). If critic_unmet "
                 "is non-empty, propose record_answer changes that fix each unmet criterion (re-recording an item "
                 "replaces its answer). Omit the line only when nothing is left to change. Never say you cannot help.")
_PROP = re.compile(r"\n?\s*PROPOSED_ACTIONS:\s*(\[.*\])\s*$", re.S)
_TYPES = ("record_answer", "attach_document")


def _split(text):
    """Strip the PROPOSED_ACTIONS line from the reply; return (text, validated proposals)."""
    m = _PROP.search(text or "")
    if not m:
        return text, []
    try:
        raw = json.loads(m.group(1))
    except ValueError:
        return text[:m.start()].rstrip(), []
    out = []
    for p in raw if isinstance(raw, list) else []:
        if isinstance(p, dict) and p.get("type") in _TYPES and p.get("item_id") and p.get("source_doc"):
            out.append({k: str(p.get(k) or "")[:400] for k in ("type", "item_id", "answer", "source_doc", "why")})
    return text[:m.start()].rstrip(), out[:10]


def human_active(case_id, seconds=180):
    """A person (not the demo persona or the system) acted in Interactive recently: the persona should stand back."""
    r = pg_one("""SELECT 1 AS x FROM pa.pa_event WHERE case_id=%s AND stage='int' AND actor NOT IN ('demo-bot','system')
                  AND ts > now() - make_interval(secs => %s) LIMIT 1""", (case_id, seconds))
    return bool(r)


def _available(ctx):
    """Files in the patient's chart folder that are not attached to this order."""
    return sf_rows(f"""SELECT d.RELATIVE_PATH, d.SIZE FROM DIRECTORY(@{DB}.CLINICAL.CHART_DOCS) d
                       WHERE STARTSWITH(d.RELATIVE_PATH, %s) AND NOT EXISTS (SELECT 1 FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT a
                         WHERE a.ORDER_ID = %s AND a.RELATIVE_PATH = d.RELATIVE_PATH) ORDER BY 1""", [ctx.mrn + "/", ctx.order_id])


def _words(s):
    # "PD-L1" and "pdl1" must match: drop hyphens before splitting; ignore dates, extensions and filler
    s = re.sub(r"(?<=[a-z0-9])-(?=[a-z0-9])", "", (s or "").lower())
    return {w for w in re.findall(r"[a-z0-9]+", s)
            if len(w) > 2 and not w.isdigit() and w not in ("attach", "report", "the", "pdf", "and")}


def _title(path):
    base = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    m = re.match(r"(\d{4}-\d{2}-\d{2})_(.*)", base)
    return (m.group(2) if m else base).replace("_", " ").strip().capitalize(), (m.group(1) if m else None)


def state(ctx):
    """Live, deterministic view of the packet: the same PA_GATE the release check uses, on the data as it is now."""
    import release
    oid = ctx.order_id
    # independent reads in parallel (each was a serial round trip): gate input, questionnaire, attachments,
    # chart folder and the fingerprint inputs; then the one PA_GATE call that needs the gate input
    gi, items, attached, avail, fp_ans, fp_docs = run_all(
        lambda: steps.gate_input(oid),
        lambda: sf_rows(f"""SELECT q.ITEM_ID, q.TEXT, q.ITEM_TYPE, r.ANSWER::STRING ANSWER, r.SOURCE_DOC FROM {DB}.CLINICAL.QUESTIONNAIRE q
                        JOIN {DB}.CLINICAL.ORDER_REQUEST o ON q.POLICY_ID = o.CRD_RESULT:questionnaire::STRING AND q.REQUIRED
                        LEFT JOIN {DB}.CLINICAL.V_EFFECTIVE_RESPONSE r ON r.ORDER_ID = o.ORDER_ID AND r.ITEM_ID = q.ITEM_ID
                        WHERE o.ORDER_ID = %s ORDER BY q.SEQ""", [oid]),
        lambda: sf_rows(f"SELECT RELATIVE_PATH, TITLE, DOC_TYPE FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID=%s ORDER BY 1", [oid]),
        lambda: _available(ctx),
        lambda: sf_rows(steps._FP_ANSWERS, [oid]),
        lambda: sf_rows(steps._FP_DOCS, [oid]))
    g = sf_rows(f"SELECT {DB}.AI.PA_GATE(PARSE_JSON(%s), PARSE_JSON(%s))::STRING AS G",
                [json.dumps(ctx.critic or {}), json.dumps(gi, default=str)])
    gate = jload(g[0]["G"]) if g else {}
    gaps = {k: v for k, v in (gate.get("structural_gaps") or {}).items() if v}
    graded = bool((ctx.critic or {}).get("criteria"))
    # a grade only counts if the packet is unchanged since the critic saw it (same fingerprint release.py uses to
    # reuse a verdict). Otherwise it is stale: sign-off re-grades, so judge on the deterministic gaps meanwhile.
    stale = graded and (not ctx.draft_fp or ctx.draft_fp != steps._fingerprint(ctx, fp_ans, fp_docs))
    current = graded and not stale
    readiness = float(gate.get("readiness") or 0) if current else None
    # ungraded or stale: PA_GATE marks the old/empty critic as blocking, so judge on the deterministic gaps only
    # (unanswered, uncited, attachments, payer hard fails); the critic grades at sign-off
    ready = (not gate.get("blocking") and readiness >= release.THRESHOLD) if current else not gaps
    unmet = [{"id": c.get("id"), "reason": (c.get("reason") or "")[:300]}
             for c in (ctx.critic or {}).get("criteria", []) if not c.get("met")] if current else []
    # hub-side proposals for missing attachments: best filename match from the chart folder (deterministic, no LLM)
    texts = {i["ITEM_ID"]: i["TEXT"] for i in items}
    suggest, used = [], set()
    for item in gaps.get("attachments_missing", []):
        want = _words(texts.get(item))
        best = max(avail, key=lambda d: (len(want & _words(d["RELATIVE_PATH"])), d["RELATIVE_PATH"] not in used), default=None)
        if best and want & _words(best["RELATIVE_PATH"]):
            used.add(best["RELATIVE_PATH"])
            suggest.append({"type": "attach_document", "item_id": item, "source_doc": best["RELATIVE_PATH"], "answer": "",
                            "why": f"Closes '{texts.get(item)}': matching file in the patient's chart folder", "by": "hub"})
    return {"ready": ready, "readiness": readiness, "stale_grade": bool(stale), "graded": bool(current),
            "critic_unmet": unmet, "grading": (GRADING.get(ctx.case_id) or {}).get("error", 0) is None,
            "grade_error": (GRADING.get(ctx.case_id) or {}).get("error"), "threshold": release.THRESHOLD, "blocking": bool(gate.get("blocking")),
            "gaps": gaps, "items": [{"item_id": i["ITEM_ID"], "question": i["TEXT"], "type": i["ITEM_TYPE"],
                                      "answer": i["ANSWER"], "source_doc": i["SOURCE_DOC"]} for i in items],
            "attached_to_order": [a["RELATIVE_PATH"] for a in attached],
            "available_in_chart_folder": [d["RELATIVE_PATH"] for d in avail], "suggested": suggest,
            "note": "Sign-off re-grades the packet with the critic if it changed, then runs this same gate."}


def verdict_text(st):
    r = st["readiness"]
    if st["ready"]:
        return (f"Ready for release: no gaps, readiness {r:.2f} (threshold {st['threshold']}). Sign off to send." if r is not None
                else "No gaps, grade pending: the packet changed since its last grade. Use Grade now (or sign off) to have "
                     "the critic grade the content before release." if st.get("stale_grade")
                else "No gaps, grade pending: the critic has not graded this packet yet. Use Grade now (or sign off).")
    parts = [f"{k.replace('_', ' ')}: {', '.join(v)}" for k, v in st["gaps"].items()]
    if r is not None and r < st["threshold"]:
        parts.append(f"readiness {r:.2f} below {st['threshold']}")
    parts += [f"criterion {u['id']} not met: {u['reason'][:140]}" for u in st.get("critic_unmet") or []]
    return "Not ready: " + "; ".join(parts or ["blocked"])


def _key(p):
    return (p["type"], p["item_id"], p["source_doc"])


def _prepare(ctx, proposals, st):
    """Validate agent proposals against live state and add any hub suggestion the agent missed."""
    have = {_key(p) for p in proposals}
    proposals = proposals + [p for p in st["suggested"] if _key(p) not in have]
    pending = {p["source_doc"] for p in proposals if p["type"] == "attach_document"}
    known = {i["item_id"] for i in st["items"]}
    proposals = [p for p in proposals if p["item_id"] in known]   # drop invented item ids (e.g. "pdl1_assay")
    for p in proposals:
        if p["type"] == "attach_document":
            p["source_ok"] = p["source_doc"] in st["available_in_chart_folder"] or p["source_doc"] in st["attached_to_order"]
            p["title"] = _title(p["source_doc"])[0]
        else:
            p["source_ok"] = _source_ok(ctx, p["source_doc"]) or p["source_doc"] in pending
            if not p["answer"]:
                p["answer"] = _current_answer(ctx, p["item_id"]) or ""
        p["done"] = _satisfied(p, st)
    # attachments first so a record_answer citing a newly attached file applies cleanly
    return sorted(proposals, key=lambda p: p["type"] != "attach_document")


def _satisfied(p, st):
    it = next((i for i in st["items"] if i["item_id"] == p["item_id"]), None)
    if not it or it["source_doc"] != p["source_doc"]:
        return False
    return p["type"] == "attach_document" and p["source_doc"] in st["attached_to_order"] or \
        p["type"] == "record_answer" and (not p["answer"] or str(it["answer"]) == str(p["answer"]))


GRADING = {}   # case_id -> {"since": epoch, "error": str|None}; the grade runs server-side so leaving the page is fine


def regrade(ctx, by, stage="int"):
    """Run the packet critic on the current packet without releasing, so the coordinator sees the real grade.
    Starts a background job and returns at once; state() reports it as grading until it finishes."""
    import threading, time as _t
    cid = ctx.case_id
    if (GRADING.get(cid) or {}).get("error", 0) is None:
        return state(ctx)                                   # already grading
    GRADING[cid] = {"since": _t.time(), "error": None}
    emit(cid, stage, "answer" if stage == "int" else "critic", "step", by,
         summary="Grade requested before sign-off" if stage == "int" else "Re-grading the packet after an attachment",
         names=ctx.names())

    def run():
        try:
            c = steps.CaseContext.load(cid)
            steps.critic(c, stage)
            c.save()
            GRADING.pop(cid, None)
        except Exception as e:
            GRADING[cid] = {"since": GRADING[cid]["since"], "error": str(e)[:300]}
    threading.Thread(target=run, daemon=True).start()
    return state(ctx)


def apply_all(ctx, proposals, by):
    """Apply several proposals in one call: attachments first (answers may cite them), one readiness refresh at the end.
    Returns (state, [{"proposal", "ok", "error"}])."""
    results = []
    for p in sorted(proposals, key=lambda p: p.get("type") != "attach_document"):
        try:
            _apply_one(ctx, p, by)
            results.append({"proposal": p, "ok": True})
        except ValueError as e:
            results.append({"proposal": p, "ok": False, "error": str(e)})
    return state(ctx), results


def apply(ctx, p, by):
    _apply_one(ctx, p, by)
    return state(ctx)


def _apply_one(ctx, p, by):
    """Apply one proposal (agent's or hub's) as the person: attach the chart file and/or record the cited answer."""
    if p.get("type") == "attach_document":
        title, date = _title(p["source_doc"])
        r = sf_rows(f"CALL {DB}.WORKFLOW.ATTACH_CHART_DOCUMENT(%s, %s, %s, %s, %s, %s)",
                    [ctx.order_id, p["source_doc"], title, title, date, by])
        res = jload(list(r[0].values())[0]) if r else {}
        if not res.get("ok"):
            raise ValueError(res.get("error") or "attach failed")
        emit(ctx.case_id, "int", "answer", "step", by, summary=f"Attached {p['source_doc'].rsplit('/', 1)[-1]} to the order",
             citations=[p["source_doc"]], context={"proposed_by": p.get("by") or "coordinator agent"}, names=ctx.names())
        record_answer(ctx, p["item_id"], f"{title} attached ({p['source_doc'].rsplit('/', 1)[-1]})", p["source_doc"], by,
                      proposed_by=p.get("by") or "coordinator agent")
    else:
        record_answer(ctx, p["item_id"], p.get("answer"), p["source_doc"], by, proposed_by=p.get("by") or "coordinator agent")


def _source_ok(ctx, source_doc):
    """A citation counts only if it resolves (same rule as AI.V_PACKET_COMPLETENESS)."""
    r = sf_rows(f"""SELECT (SELECT COUNT(*) FROM {DB}.CLINICAL.CLINICAL_NOTE WHERE NOTE_ID=%s AND MRN=%s)
                         + (SELECT COUNT(*) FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT WHERE RELATIVE_PATH=%s AND ORDER_ID=%s) AS N""",
                [source_doc, ctx.mrn, source_doc, ctx.order_id])
    return bool(r and int(r[0]["N"]))


def _current_answer(ctx, item_id):
    r = sf_rows(f"SELECT ANSWER::STRING A FROM {DB}.CLINICAL.V_EFFECTIVE_RESPONSE WHERE ORDER_ID=%s AND ITEM_ID=%s",
                [ctx.order_id, item_id])
    return r[0]["A"] if r else None


def chat(ctx, message, tid=None, actor="coordinator"):
    conv, tid = (A.attach_conversation(tid, A.COORDINATOR), tid) if tid else _conv(ctx)
    t0 = time.perf_counter()
    st = state(ctx)
    live = ("CURRENT CASE STATE (refreshed now; authoritative):\n"
            + json.dumps({k: v for k, v in st.items() if k != "suggested"}, default=str) + "\n\n")
    turn = conv.send(live + message + ("" if actor == "system" else PROPOSE_RULES))
    view = turn.result()
    ms = round((time.perf_counter() - t0) * 1000)
    tok = A.usage_tokens(getattr(view, "usage", None))
    usage = ai_usage.parse(getattr(view, "usage", None), getattr(view, "request_id", None))
    tools = []
    for u in getattr(view, "tool_uses", None) or []:
        tu = u.get("tool_use", u) if isinstance(u, dict) else {}
        tools.append(tu.get("name") or tu.get("type") or "tool")
    text, proposals = _split(getattr(view, "text", "") or "")
    st = state(ctx) if actor != "system" else st
    proposals = _prepare(ctx, proposals, st)
    verdict = {"ready": st["ready"], "text": verdict_text(st), "readiness": st["readiness"]}
    emit(ctx.case_id, "int", "chat", "tool_call" if tools else "step", actor, agent_fqn=A.COORDINATOR,
         tool=",".join(sorted(set(tools))) or None, duration_ms=ms, summary=(message if actor != "system" else "context seeded")[:160],
         why=text[:8000], context={"proposals": proposals, "verdict": verdict},
         payload={"user": message, "assistant": text, "proposals": proposals, "state": st}, run_ref=tid, tokens=tok or None,
         credits_est=(usage["credits"] or A.credits(tok)) if tok else None, names=ctx.names(), usage=usage)
    return {"thread_id": tid, "reply": text, "proposals": proposals, "verdict": verdict, "tools": tools, "ms": ms}


def record_answer(ctx, item_id, answer, source_doc, by, proposed_by=None, stage="int"):
    """Clinician/coordinator-entered answer. A chart source is mandatory and must resolve so the gate counts it."""
    if not source_doc:
        raise ValueError("source_doc (chart NOTE_ID or attachment path) is required")
    if not sf_rows(f"""SELECT 1 FROM {DB}.CLINICAL.QUESTIONNAIRE q JOIN {DB}.CLINICAL.ORDER_REQUEST o
                         ON q.POLICY_ID = o.CRD_RESULT:questionnaire::STRING WHERE o.ORDER_ID = %s AND q.ITEM_ID = %s""",
                   [ctx.order_id, item_id]):
        raise ValueError(f"{item_id} is not a question on this order's questionnaire")
    if not _source_ok(ctx, source_doc):
        raise ValueError(f"{source_doc} is not a chart note for this patient or an attachment on this order")
    answer = answer if answer not in (None, "") else _current_answer(ctx, item_id)
    if answer in (None, ""):
        raise ValueError(f"{item_id} has no answer yet; enter one")
    # carry the supporting text like agent answers do, so the reviewer and the payer can read what the source says
    span = sf_rows(f"""SELECT COALESCE((SELECT LEFT(NOTE_TEXT, 400) FROM {DB}.CLINICAL.CLINICAL_NOTE WHERE NOTE_ID = %s),
                                       (SELECT TITLE FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = %s AND RELATIVE_PATH = %s)) AS S""",
                   [source_doc, ctx.order_id, source_doc])
    sf_rows(f"INSERT INTO {DB}.CLINICAL.ANSWER_OVERLAY (ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY, CASE_ID) "
            f"SELECT %s, %s, TO_VARIANT(%s), %s, %s, %s, %s",
            [ctx.order_id, item_id, str(answer), source_doc, span[0]["S"] if span else None, by, ctx.case_id])
    emit(ctx.case_id, stage, "answer", "step", by,
         summary=f"{item_id} answered with source {source_doc}" + (" (proposed by the agent)" if proposed_by else ""),
         citations=[source_doc], context={"proposed_by": proposed_by} if proposed_by else None, names=ctx.names())


def sign_off(ctx, by):
    close_task(ctx.case_id, "takeover", by)
    emit(ctx.case_id, "int", "signoff", "review", by, summary="Clinician sign-off; sending to release gate", names=ctx.names())
    r = release.release(ctx, lane="int", approvals={"signoff": True})
    if not r["released"] and not any(x["id"] == "already_released" for x in r["reason"] or []):
        set_case(ctx.case_id, status="INTERACTIVE")
        open_task(ctx.case_id, "takeover", "coordinator", {"reason": "release gate blocked", "checks": r["reason"]})
    return r
