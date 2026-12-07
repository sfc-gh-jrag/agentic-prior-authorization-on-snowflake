"""Specialist steps shared by every lane, plus the CaseContext that is carried across escalations.

Each step makes one batched call to its Cortex Agent, records a pa_event with timing/tokens/citations,
and returns plain JSON. Supervised (LangGraph) and Interactive call these directly; Automated (managed
CoCo) calls the same agents from inside its sandbox and its tool calls are mapped to the same events.
"""
import json
import threading
import time
from dataclasses import asdict, dataclass, field

import agents as A
from db import DB, emit, env, jload, pg_one, set_case, sf_many, sf_rows, sf_submit

MIN_ANSWER_CONFIDENCE = float(env("MIN_ANSWER_CONFIDENCE", "0.7"))

# Payer pre-submission checks per order. The view sits on the payer share and costs ~1.4 s (mostly compile) per
# call; its inputs (payer data + the order's dx/units/dates/NPIs) do not change during a case, so cache briefly.
FINDINGS_TTL = float(env("FINDINGS_TTL_S", "180"))
_findings, _findings_lock = {}, threading.Lock()


def findings(order_id, fresh=False):
    """All V_PRESUBMISSION_FINDINGS rows for the order (CHECK_ID, CHECK_NAME, RESULT, EVIDENCE, SOURCE, SEVERITY)."""
    now = time.time()
    with _findings_lock:
        hit = _findings.get(order_id)
    if hit and not fresh and now - hit[0] < FINDINGS_TTL:
        return hit[1]
    rows = sf_rows(f"SELECT CHECK_ID, CHECK_NAME, RESULT, EVIDENCE, SOURCE, SEVERITY FROM {DB}.WORKFLOW.V_PRESUBMISSION_FINDINGS "
                   f"WHERE ORDER_ID = %s ORDER BY CHECK_ID", [order_id])
    with _findings_lock:
        _findings[order_id] = (now, rows)
    return rows


def facts(order_id, fresh=False):
    """Triage facts with the reads run concurrently and payer checks from the cache (fresh=True at decide)."""
    from facts import load_facts
    return load_facts(sf_rows, DB, order_id, many=sf_many, findings=lambda o: findings(o, fresh=fresh))


def clear_findings(order_id=None):
    with _findings_lock:
        _findings.pop(order_id, None) if order_id else _findings.clear()


@dataclass
class CaseContext:
    case_id: str
    order_id: str
    mrn: str = ""
    patient: str = ""
    cpt: str = ""
    policy_id: str = ""
    dx: list = field(default_factory=list)
    criteria: list = field(default_factory=list)        # coverage rules
    answers: list = field(default_factory=list)         # [{id, answer, citation, quote, confidence, by}]
    draft: dict = field(default_factory=dict)           # packet draft summary
    critic: dict = field(default_factory=dict)          # raw critic verdict
    gate: dict = field(default_factory=dict)            # PA_GATE result
    findings: list = field(default_factory=list)
    reviewer_notes: list = field(default_factory=list)
    draft_fp: str = ""                                     # fingerprint of the packet the last critic verdict graded
    attempts: list = field(default_factory=list)        # [{lane, outcome, reason}]
    payer_rounds: list = field(default_factory=list)    # [{seq, status, requests, disposition, at}] from ClaimResponses

    @classmethod
    def load(cls, case_id):
        r = pg_one("SELECT context FROM pa.pa_case WHERE case_id=%s", (case_id,))
        d = jload(r["context"]) if r and r["context"] else {}
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__}) if d.get("case_id") else None

    def save(self):
        set_case(self.case_id, context=asdict(self))

    def names(self):
        return (self.patient,)

    def open_items(self, facts):
        """Questionnaire items (non-attachment) that are unanswered or uncited."""
        return [i for i in facts["items"] if i.get("type") != "attachment" and (not i["answered"] or not i["cited"])]


def _ev(ctx, stage, node, res, summary, citations=None, kind="step", via_edge=None):
    emit(ctx.case_id, stage, node, kind, res["agent"].split(".")[-1], agent_fqn=res["agent"],
         tool=",".join(sorted(set(res["tools"]))) or None, duration_ms=res["ms"], summary=summary,
         citations=citations, payload={"prompt": res.get("prompt"), "text": res["text"], "json": res.get("json"),
                                       "tool_uses": res.get("tool_uses"), "attempts": res.get("attempts")},
         tokens=res["tokens"], versions={"agent": res["agent"], **({"rubric": ctx.critic.get("rubric_version")}
                                                                     if node == "critic" and ctx.critic else {})},
         credits_est=res["credits"], via_edge=via_edge, names=ctx.names(), usage=res.get("usage"))


def coverage(ctx, stage):
    """Payer policy criteria: deterministic SQL first (master data, not a judgment call); agent fallback."""
    r = sf_rows(f"SELECT POLICY_ID, VERSION, c.value:id::string CRIT_ID, c.value:text::string CRIT_TEXT "
                f"FROM {DB}.WORKFLOW.V_POLICY_CRITERIA, LATERAL FLATTEN(input => CRITERIA) c "
                f"WHERE POLICY_ID = %s ORDER BY c.value:id::string", [ctx.policy_id])
    if r:
        ver = r[0]["VERSION"]
        ctx.criteria = [{"id": x["CRIT_ID"], "text": x["CRIT_TEXT"], "citation": f"{ctx.policy_id} v{ver}"} for x in r]
        emit(ctx.case_id, stage, "coverage", "step", "triage", duration_ms=0,
             summary=f"{len(ctx.criteria)} criteria for {ctx.policy_id} (via SQL)",
             citations=[c["citation"] for c in ctx.criteria], names=ctx.names())
        return None
    res = A.call(A.COVERAGE, f"Order {ctx.order_id}: CPT {ctx.cpt}, policy {ctx.policy_id}, dx {', '.join(ctx.dx)}. "
                             "Which payer policy criteria apply? Return your JSON.")
    ctx.criteria = res["json"].get("criteria", [])
    _ev(ctx, stage, "coverage", res, f"{len(ctx.criteria)} criteria for {ctx.policy_id}",
        [c.get("citation") for c in ctx.criteria if c.get("citation")])
    return res


def evidence(ctx, stage, items, note=None):
    """One batched request for every open questionnaire item / criterion."""
    want = [{"id": i["item_id"], "question": i["text"], "criterion": i.get("criterion")} for i in items]
    want += [{"id": c.get("id"), "question": c.get("text")} for c in ctx.criteria
             if c.get("id") and c.get("id") not in {w["id"] for w in want}]
    if not want:
        return None
    prompt = (f"Patient MRN {ctx.mrn}, order {ctx.order_id}, CPT {ctx.cpt}, policy {ctx.policy_id}. "
              f"Answer every item from the chart: {json.dumps(want)}")
    # Documents attached to the order are evidence too (e.g. an outside imaging report). The agent's search tools
    # cover clinical notes, so list them here; an attachment path is a valid citation for the gate.
    docs = sf_rows(f"SELECT RELATIVE_PATH, DOC_TYPE, DOC_DATE::STRING DOC_DATE, TITLE, SOURCE FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT "
                   f"WHERE ORDER_ID = %s ORDER BY DOC_DATE", [ctx.order_id])
    if docs:
        prompt += ("\nDocuments attached to this order (cite by path when one answers an item): "
                   + json.dumps([{"path": d["RELATIVE_PATH"], "type": d["DOC_TYPE"], "date": d["DOC_DATE"],
                                  "title": d["TITLE"], "from": d["SOURCE"]} for d in docs]))
    if note:
        prompt += f"\nCoordinator note: {note}"
    res = A.call(A.EVIDENCE, prompt)
    got = res["json"].get("items", [])
    byid = {a["id"]: a for a in ctx.answers}
    for g in got:
        byid[g.get("id")] = {**g, "by": "PA_EVIDENCE_AGENT"}
    ctx.answers = list(byid.values())
    cited = [g.get("citation") for g in got if g.get("citation")]
    _ev(ctx, stage, "evidence", res, f"{len(cited)}/{len(got)} items cited from chart", cited)
    # persist agent answers for questionnaire items (overlay; seeds untouched). Low-confidence answers stay
    # in the context for the reviewer but never reach the gate.
    qids = {i["item_id"] for i in items}
    rows = [[ctx.order_id, g["id"], str(g["answer"]), g["citation"], (g.get("quote") or "")[:400], ctx.case_id] for g in got
            if (g.get("id") in qids and g.get("answer") not in (None, "unknown") and g.get("citation")
                and float(g.get("confidence") or 0) >= MIN_ANSWER_CONFIDENCE)]
    if rows:   # one round trip for all answers
        sf_rows(f"INSERT INTO {DB}.CLINICAL.ANSWER_OVERLAY (ORDER_ID, ITEM_ID, ANSWER, SOURCE_DOC, SOURCE_SPAN, ANSWERED_BY, CASE_ID) "
                + " UNION ALL ".join(["SELECT %s, %s, TO_VARIANT(%s), %s, %s, 'PA_EVIDENCE_AGENT', %s"] * len(rows)),
                [v for r in rows for v in r])
    return res


def gate_input(order_id):
    """Same row as AI.V_GATE_INPUT (completeness + HARD payer fails), without re-running the payer-check view."""
    r = sf_rows(f"SELECT OBJECT_CONSTRUCT(*) AS G FROM {DB}.AI.V_PACKET_COMPLETENESS WHERE ORDER_ID = %s", [order_id])
    g = jload(r[0]["G"]) if r else {}
    if not g:
        return {}
    g = {k.upper(): v for k, v in g.items()}
    g["HARD_FAILS"] = [f["CHECK_ID"] for f in findings(order_id) if f.get("SEVERITY") == "HARD"]
    return g


_FP_ANSWERS = (f"SELECT ITEM_ID, ANSWER::STRING ANSWER, SOURCE_DOC, SOURCE_SPAN, ORIGIN "
               f"FROM {DB}.CLINICAL.V_EFFECTIVE_RESPONSE WHERE ORDER_ID=%s ORDER BY ITEM_ID")
_FP_DOCS = (f"SELECT RELATIVE_PATH, DOC_TYPE, DOC_DATE::STRING DOC_DATE "
            f"FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID=%s ORDER BY RELATIVE_PATH")


def _fingerprint(ctx, answers, docs):
    import hashlib
    fs = [{"CHECK_ID": f["CHECK_ID"], "RESULT": f["RESULT"]} for f in findings(ctx.order_id)]
    return hashlib.md5(json.dumps({"criteria": ctx.criteria, "answers": answers, "docs": docs,
                                   "findings": fs, "notes": ctx.reviewer_notes}, default=str, sort_keys=True).encode()).hexdigest()


def draft_fingerprint(ctx):
    """Hash of everything the critic sees. If unchanged, the critic verdict is reusable."""
    answers, docs = sf_many((_FP_ANSWERS, [ctx.order_id]), (_FP_DOCS, [ctx.order_id]))
    return _fingerprint(ctx, answers, docs)


_DOC_TEXT = {}   # chart PDFs are immutable once staged: extract each once per process


def doc_text(path, limit=6000):
    """Readable text of a chart PDF (AI_PARSE_DOCUMENT, OCR). Best effort: None if it can't be read."""
    if path not in _DOC_TEXT:
        try:
            r = sf_rows(f"SELECT AI_PARSE_DOCUMENT(TO_FILE('@{DB}.CLINICAL.CHART_DOCS', %s), {{'mode': 'OCR'}}):content::STRING AS T", [path])
            _DOC_TEXT[path] = ((r[0]["T"] if r else "") or "")[:limit] or None
        except Exception:  # noqa: BLE001 - the critic still sees the path; text is extra evidence
            return None
    return _DOC_TEXT[path]


def critic(ctx, stage, via_edge=None):
    """Independent grade, then the deterministic gate. The LLM never sets readiness or blocking.
    One snapshot of the packet feeds the critic prompt, the gate and the fingerprint; the gate input is read
    while the agent is thinking."""
    answers_full, docs = sf_many((_FP_ANSWERS, [ctx.order_id]), (_FP_DOCS, [ctx.order_id]))
    fs = findings(ctx.order_id)
    gi = sf_submit(f"SELECT OBJECT_CONSTRUCT(*) AS G FROM {DB}.AI.V_PACKET_COMPLETENESS WHERE ORDER_ID = %s", [ctx.order_id])
    answers = [{"ITEM_ID": a["ITEM_ID"], "ANSWER": a["ANSWER"], "SOURCE_DOC": a["SOURCE_DOC"]} for a in answers_full]
    # the critic grades against the chart itself: send the text of every cited note (including ones filed during review)
    note_ids = sorted({a["SOURCE_DOC"] for a in answers_full if (a["SOURCE_DOC"] or "").startswith("N-")})
    cited_notes = {n["NOTE_ID"]: n["NOTE_TEXT"] for n in sf_rows(
        f"SELECT NOTE_ID, NOTE_TYPE || ' (' || NOTE_DATE::STRING || '): ' || NOTE_TEXT AS NOTE_TEXT FROM {DB}.CLINICAL.CLINICAL_NOTE "
        f"WHERE NOTE_ID IN ({','.join(['%s'] * len(note_ids))})", note_ids)} if note_ids else {}
    # ...and of every cited document on the order (a file attached during review carries evidence too)
    on_order = {d["RELATIVE_PATH"] for d in docs}
    cited_documents = {p: t for p in sorted({a["SOURCE_DOC"] for a in answers_full if a["SOURCE_DOC"] in on_order})
                       if (t := doc_text(p))}
    found = [{"CHECK_ID": f["CHECK_ID"], "RESULT": f["RESULT"], "EVIDENCE": f["EVIDENCE"]} for f in fs]
    draft = {"order_id": ctx.order_id, "cpt": ctx.cpt, "policy_id": ctx.policy_id, "mrn": ctx.mrn,
             "criteria": ctx.criteria, "answers": answers, "agent_answers": ctx.answers, "cited_notes": cited_notes,
             "cited_documents": cited_documents,
             "attached_documents": [d["RELATIVE_PATH"] for d in docs], "findings": found,
             "reviewer_notes": ctx.reviewer_notes}
    res = A.call(A.CRITIC, "Grade this prior-auth draft. Return JSON per your instructions. Context:\n"
                 + json.dumps(draft, default=str))
    ctx.critic = res["json"]
    r = gi.result()
    g_in = {k.upper(): v for k, v in (jload(r[0]["G"]) if r else {}).items()}
    if g_in:
        g_in["HARD_FAILS"] = [f["CHECK_ID"] for f in fs if f.get("SEVERITY") == "HARD"]
    g = sf_rows(f"SELECT {DB}.AI.PA_GATE(PARSE_JSON(%s), PARSE_JSON(%s))::STRING AS G",
                [json.dumps(ctx.critic), json.dumps(g_in, default=str)])
    ctx.gate = jload(g[0]["G"]) or {}
    ctx.findings = found
    ctx.draft_fp = _fingerprint(ctx, answers_full, docs)
    set_case(ctx.case_id, readiness=round(100 * float(ctx.gate.get("readiness") or 0)))
    gaps = ctx.gate.get("structural_gaps") or {}
    n_gaps = sum(len(v or []) for v in gaps.values())
    _ev(ctx, stage, "critic", res,
        f"readiness {ctx.gate.get('readiness', 0):.2f}, {ctx.gate.get('criteria_met')}/{ctx.gate.get('criteria_total')} met, "
        f"{n_gaps} structural gap(s){' - BLOCKING' if ctx.gate.get('blocking') else ''}",
        [c.get("citation") for c in ctx.critic.get("criteria", []) if c.get("citation")], kind="review", via_edge=via_edge)
    return ctx.gate


def ready(gate, threshold=0.85):
    return bool(gate) and not gate.get("blocking") and float(gate.get("readiness") or 0) >= threshold


def gaps_text(gate, ctx):
    g = gate.get("structural_gaps") or {}
    out = [f"{k}: {', '.join(v)}" for k, v in g.items() if v]
    out += [f"{c.get('id')}: {c.get('reason', '')[:120]}" for c in ctx.critic.get("criteria", []) if not c.get("met")]
    return out
