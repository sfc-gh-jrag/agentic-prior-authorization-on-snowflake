"""Attach documents from the patient's chart during Supervised review (and Interactive).

The coordinator answers what is still open - the payer's latest request for information and any attachment the
gate says is missing - by picking a file that is already in the patient's chart folder (@CLINICAL.CHART_DOCS/<MRN>/)
but not yet attached to the order. Ranking is deterministic (keyword overlap, the same matcher the Interactive lane
uses for its proposals); the person decides. Attaching changes the packet, so the critic re-grades in the
background and the review shows the fresh gate when it lands.
"""
import lane_int
import steps
from db import DB, emit, jload, pg_one, sf_rows

ATTACH_STATUSES = ("AWAITING_COORDINATOR", "INTERACTIVE")


def open_asks(ctx):
    """What still needs evidence: the payer's latest info request (if that is where the case is) + missing attachments."""
    asks = []
    last = (ctx.payer_rounds or [{}])[-1]
    if last.get("status") == "info_requested":
        answered = {r.get("ask") for r in last.get("responses") or []}
        for i, q in enumerate(last.get("requests") or []):
            text = q.get("text") or q.get("doc_type") or q.get("linkId") or ""
            key = f"payer:{last.get('seq')}:{i}"
            asks.append({"key": key, "source": "payer", "item_id": q.get("linkId"), "text": text,
                         "answered": key in answered})
    gaps = (ctx.gate or {}).get("structural_gaps") or {}
    missing = gaps.get("attachments_missing") or []
    # policy criteria the critic found unsupported: a chart file can supply the missing evidence (e.g. a nursing
    # intake for "symptoms of heart failure"). Attaching it against the criterion re-cites that criterion's answers.
    text = {c.get("id"): c.get("text") for c in ctx.criteria or []}
    for c in (ctx.critic or {}).get("criteria") or []:
        if not c.get("met") and c.get("id") in text:
            asks.append({"key": f"critic:{c['id']}", "source": "critic", "criterion": c["id"],
                         "text": f"{c['id']} {text[c['id']]}", "answered": False})
    if missing:
        texts = {r["ITEM_ID"]: r["TEXT"] for r in sf_rows(
            f"SELECT ITEM_ID, TEXT FROM {DB}.CLINICAL.QUESTIONNAIRE WHERE ITEM_ID IN ({','.join(['%s'] * len(missing))})",
            list(missing))}
        asks += [{"key": f"item:{i}", "source": "gate", "item_id": i, "text": texts.get(i) or i, "answered": False}
                 for i in missing]
    return asks


def chart_docs(ctx):
    """Unattached files in the patient's chart, each with the open ask it best matches (best matches first)."""
    asks = [a for a in open_asks(ctx) if not a["answered"]]
    out = []
    for d in lane_int._available(ctx):
        path = d["RELATIVE_PATH"]
        title, date = lane_int._title(path)
        have = lane_int._words(path)
        best, score = None, 0
        for a in asks:
            n = len(have & lane_int._words(a["text"]))
            if n > score:
                best, score = a, n
        out.append({"path": path, "title": title, "date": date, "size": d.get("SIZE"), "score": score,
                    "suggested_for": best["key"] if best else None,
                    "why": f"matches '{best['text'][:80]}'" if best else None})
    out.sort(key=lambda x: (-x["score"], x["path"]))
    return {"asks": open_asks(ctx), "documents": out}


def attach(ctx, path, by, ask=None, regrade=True):
    """Attach one chart file as the signed-in person. `ask` is the key of the open ask it answers (optional).
    regrade=False when the caller grades next anyway (a refine re-runs the lane and its critic)."""
    status = (pg_one("SELECT status FROM pa.pa_case WHERE case_id=%s", (ctx.case_id,)) or {}).get("status")
    if status not in ATTACH_STATUSES:
        raise ValueError(f"documents can be attached during coordinator review or Interactive work (case is {status})")
    if path not in {d["RELATIVE_PATH"] for d in lane_int._available(ctx)}:
        raise ValueError("not an unattached file in this patient's chart")
    title, date = lane_int._title(path)
    r = sf_rows(f"CALL {DB}.WORKFLOW.ATTACH_CHART_DOCUMENT(%s, %s, %s, %s, %s, %s)",
                [ctx.order_id, path, title, title, date, by])
    res = jload(list(r[0].values())[0]) if r else {}
    if not res.get("ok"):
        raise ValueError(res.get("error") or "attach failed")
    target = next((a for a in open_asks(ctx) if a["key"] == ask), None) if ask else None
    if target and target["source"] == "payer":
        last = ctx.payer_rounds[-1]
        last.setdefault("responses", []).append({"ask": ask, "doc": path, "by": by})
    stage = "int" if status == "INTERACTIVE" else "sup"
    emit(ctx.case_id, stage, "attach", "review", by, summary=f"Attached {path.rsplit('/', 1)[-1]} from the chart",
         why=f"Answers: {target['text'][:200]}" if target else "Added as supporting evidence",
         citations=[path], context={"answers": target}, names=ctx.names())
    if target and target.get("item_id") and target["source"] == "gate":
        lane_int.record_answer(ctx, target["item_id"], f"{title} attached ({path.rsplit('/', 1)[-1]})", path, by,
                               proposed_by="coordinator")
    if target and target["source"] == "critic":
        _recite(ctx, target["criterion"], path, by, stage)
    ctx.save()
    if regrade:
        lane_int.regrade(steps.CaseContext.load(ctx.case_id), by, stage=stage)
    return chart_docs(steps.CaseContext.load(ctx.case_id))


def _recite(ctx, criterion, path, by, stage):
    """Point the criterion's answers at the attached file (same answers, new source) so the critic reads it.
    The positive answers carry the claim ("symptoms present"); if there are none, every answered item moves."""
    rows = sf_rows(f"""SELECT q.ITEM_ID, r.ANSWER::STRING ANSWER FROM {DB}.CLINICAL.QUESTIONNAIRE q
                       JOIN {DB}.CLINICAL.ORDER_REQUEST o ON q.POLICY_ID = o.CRD_RESULT:questionnaire::STRING
                       JOIN {DB}.CLINICAL.V_EFFECTIVE_RESPONSE r ON r.ORDER_ID = o.ORDER_ID AND r.ITEM_ID = q.ITEM_ID
                       WHERE o.ORDER_ID = %s AND q.CRITERION_ID = %s ORDER BY q.SEQ""", [ctx.order_id, criterion])
    yes = [r for r in rows if str(r["ANSWER"]).strip('"').lower() in ("true", "yes")]
    for r in yes or rows:
        lane_int.record_answer(ctx, r["ITEM_ID"], str(r["ANSWER"]).strip('"'), path, by, stage=stage)
