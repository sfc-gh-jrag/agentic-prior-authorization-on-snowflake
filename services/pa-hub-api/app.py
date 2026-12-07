"""pa-hub-api -- provider PA hub service (runs on SPCS).

- controller.py is the single orchestrator: decide -> Automated (managed CoCo) / Supervised (LangGraph) /
  Interactive (agent thread) -> common release gate -> pa.pa_outbox. Cortex Workflow is retired (legacy/).
- Snowflake Postgres (pa.*) is the source of truth for cases, events, tasks and the outbox. pa_event /
  pa_task inserts NOTIFY pa_events, which /api/events streams as SSE. WORKFLOW.PA_EVENT is an analytics mirror.
- Outbox relay: PENDING pa.pa_outbox rows are POSTed to the payer PAS gateway; /pas/notify takes decisions back.
"""
import asyncio
import json
import os
import pathlib
import threading
import time
from contextlib import asynccontextmanager

import httpx
import psycopg
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import ai_usage
import chart_attach
import controller
import contracts
import audit
import docstore
import ehr_mock
import fhir_pas
import intake
import lane_int
import metrics
import review_view
import steps
import triage
from db import DB, emit, jload, pg_dsn, pg_exec, pg_one, set_case, sf_rows
from facts import load_facts

PAYER_URL = os.environ.get("PAYER_PAS_URL", "")
PAYER_TOKEN = os.environ.get("PAYER_PAS_TOKEN", "")
NOTIFY_TOKEN = os.environ.get("PROVIDER_NOTIFY_TOKEN", "")
ADMIN_TOKEN = os.environ.get("PA_ADMIN_TOKEN", "")
SIDE = os.environ.get("SIDE", "provider")
STATIC = pathlib.Path(__file__).parent / "static"
SCHEMA_SQL = pathlib.Path(__file__).parent / "schema.sql"
STATE = {"last_relay": None, "last_error": None, "relayed": 0, "schema": None}

# ---- provider -> payer auth: key-pair JWT exchanged for a short-lived SPCS ingress token ----
_tok = {"value": None, "exp": 0}


def payer_auth():
    if PAYER_TOKEN:
        return f'Snowflake Token="{PAYER_TOKEN}"'
    if _tok["value"] and time.time() < _tok["exp"] - 120:
        return f'Snowflake Token="{_tok["value"]}"'
    import base64
    import hashlib
    import jwt
    from cryptography.hazmat.primitives import serialization
    acct = os.environ["PAYER_ACCOUNT"].upper()
    user = os.environ.get("PAYER_USER", "PA_PROVIDER_CALLER").upper()
    key = serialization.load_pem_private_key(os.environ["PAYER_KEY"].encode(), password=None)
    der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(der).digest()).decode()
    now = int(time.time())
    assertion = jwt.encode({"iss": f"{acct}.{user}.{fp}", "sub": f"{acct}.{user}", "iat": now, "exp": now + 3000},
                           key, algorithm="RS256")
    host = PAYER_URL.replace("https://", "").split("/")[0]
    role = os.environ.get("PAYER_ROLE", user)
    r = httpx.post(f"https://{acct.lower()}.snowflakecomputing.com/oauth/token", timeout=30, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "scope": f"session:role:{role} {host}",
        "assertion": assertion})
    if r.status_code != 200:
        raise RuntimeError(f"token exchange {r.status_code}: {r.text[:300]}")
    _tok["value"], _tok["exp"] = r.text.strip(), time.time() + 3000
    return f'Snowflake Token="{_tok["value"]}"'


# ---------------- background: outbox relay (PayerChannel) + EHR status delivery (StatusSink) ----------------
def relay_once():
    ch = contracts.payer_channel(payer_auth)
    if not ch:
        return
    for m in pg_exec("SELECT msg_id, case_id, kind, payload FROM pa.pa_outbox WHERE status='PENDING' ORDER BY msg_id LIMIT 10", fetch=True):
        try:
            ack = ch.submit(m["case_id"], docstore.hydrate(m["payload"]))   # base64 only in flight
            ref = ack.get("claim_id")
            pg_exec("UPDATE pa.pa_outbox SET status='SENT', sent_at=now(), attempts=attempts+1 WHERE msg_id=%s", (m["msg_id"],))
            set_case(m["case_id"], status="SUBMITTED", payer_ref=ref)
            emit(m["case_id"], "submit", "pas", "step", "outbox-relay",
                 summary=f"{'Follow-up submitted' if m['kind'] == 'pas_update' else 'Submitted'} to payer PAS via {ch.name} (ref {ref})")
            STATE["relayed"] += 1
        except Exception as e:
            row = pg_one("UPDATE pa.pa_outbox SET attempts=attempts+1, last_error=%s, "
                         "status=CASE WHEN attempts>=9 THEN 'FAILED' ELSE 'PENDING' END WHERE msg_id=%s RETURNING status",
                         (str(e)[:500], m["msg_id"]))
            if row and row["status"] == "FAILED":
                emit(m["case_id"], "submit", "pas", "error", "outbox-relay", summary=f"PAS submit failed: {str(e)[:200]}")


def loop():
    try:
        pg_exec(SCHEMA_SQL.read_text())
        STATE["schema"] = "applied"
        print("schema applied", flush=True)
    except Exception as e:
        STATE["schema"] = "error: " + str(e)[:300]
        print("schema error:", e, flush=True)
    while True:
        try:
            relay_once()
            contracts.status_sink().deliver_pending()
            STATE["last_relay"] = time.strftime("%H:%M:%S")
        except Exception as e:
            if STATE["last_error"] != str(e)[:500]:
                print("loop error:", e, flush=True)
            STATE["last_error"] = str(e)[:500]
        time.sleep(3)


@asynccontextmanager
async def lifespan(_):
    threading.Thread(target=loop, daemon=True).start()
    yield


app = FastAPI(title="pa-hub-api", lifespan=lifespan)


def _user(req: Request):
    # SPCS ingress sets the signed-in Snowflake user; locally fall back to a header/demo name.
    return req.headers.get("sf-context-current-user") or req.headers.get("x-pa-user") or "coordinator"


def _bad(e):
    if isinstance(e, KeyError):
        raise HTTPException(404, f"not found: {e}")
    raise HTTPException(409, str(e))


# ---------------- health ----------------
@app.get("/healthz")
def healthz():
    return {"ok": True, "side": SIDE, "orchestrator": "controller", **STATE}


@app.post("/fn/health")
def fn_health():
    try:
        n = pg_exec("SELECT (SELECT count(*) FROM pa.pa_case) AS cases, (SELECT count(*) FROM pa.pa_event) AS events, "
                    "(SELECT count(*) FROM pa.pa_task WHERE state='open') AS open_tasks", fetch=True)[0]
    except Exception as e:
        n = {"pg_error": str(e)[:300]}
    return {"data": [[0, {**STATE, **n, "orchestrator": "controller"}]]}


@app.post("/fn/call")
async def fn_call(req: Request):
    """Service function APP.PA_API(method, path, body): lets install.sh drive /api/* through SQL
    (no browser login or token on the installer's machine). Loops back to this process."""
    out = []
    for row in (await req.json()).get("data", []):
        i, method, path, body = (row + [None] * 4)[:4]
        if not str(path or "").startswith(("/api/", "/healthz")):
            out.append([i, {"error": "path must start with /api/ or /healthz"}])
            continue
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8080", timeout=280) as c:
            r = await c.request((method or "GET").upper(), path, json=body if body is not None else None,
                                headers={"sf-context-current-user": "INSTALLER", "x-pa-admin": ADMIN_TOKEN})
        try:
            out.append([i, {"status": r.status_code, "body": r.json()}])
        except ValueError:
            out.append([i, {"status": r.status_code, "body": r.text[:2000]}])
    return {"data": out}


# ---------------- cases ----------------
@app.get("/api/cases")
def cases():
    return pg_exec("""SELECT c.case_id, c.order_id, c.mrn, c.patient_name, c.cpt, c.service, c.policy_id, c.clinician,
                             c.urgent, c.status, c.lane, c.route_reason, c.escalation_path, c.sendback_count, c.readiness,
                             c.payer_ref, c.decision, c.demo_batch, c.created_at, c.updated_at,
                             (SELECT count(*) FROM pa.pa_event e WHERE e.case_id = c.case_id) AS events,
                             (SELECT array_agg(kind) FROM pa.pa_task t WHERE t.case_id = c.case_id AND t.state='open') AS open_tasks,
                             -- timing column: turnaround for closed cases, current wait for open ones
                             (SELECT min(e.ts) FROM pa.pa_event e WHERE e.case_id = c.case_id AND e.stage='submit'
                                AND e.node='pas' AND e.kind='step') AS submitted_at,
                             (SELECT max(e.ts) FROM pa.pa_event e WHERE e.case_id = c.case_id AND e.stage='payer'
                                AND e.kind='decision') AS decided_at,
                             -- PAS submissions sent (2+ = the payer asked for more information and we answered)
                             (SELECT count(*) FROM pa.pa_event e WHERE e.case_id = c.case_id AND e.stage='submit'
                                AND e.node='pas' AND e.kind='step') AS submissions,
                             (SELECT min(t.created_at) FROM pa.pa_task t WHERE t.case_id = c.case_id AND t.state='open') AS waiting_since,
                             (SELECT max(e.ts) FROM pa.pa_event e WHERE e.case_id = c.case_id) AS last_event_at,
                             (SELECT e.stage || ' · ' || e.node FROM pa.pa_event e WHERE e.case_id = c.case_id
                                ORDER BY e.ts DESC, e.seq DESC LIMIT 1) AS last_step
                      FROM pa.pa_case c ORDER BY c.updated_at DESC LIMIT 300""", fetch=True)


@app.get("/api/cases/{case_id}")
def case(case_id: str):
    c = pg_one("SELECT * FROM pa.pa_case WHERE case_id=%s", (case_id,))
    if not c:
        raise HTTPException(404, "case not found")
    tasks = pg_exec("SELECT * FROM pa.pa_task WHERE case_id=%s ORDER BY created_at", (case_id,), fetch=True)
    reviews = pg_exec("SELECT * FROM pa.pa_review WHERE case_id=%s ORDER BY created_at", (case_id,), fetch=True)
    outbox = pg_exec("SELECT msg_id, kind, status, attempts, last_error, payload, created_at, sent_at FROM pa.pa_outbox "
                     "WHERE case_id=%s", (case_id,), fetch=True)
    return {"case": c, "tasks": tasks, "reviews": reviews, "outbox": outbox, "busy": controller.busy(case_id)}


@app.get("/api/cases/{case_id}/events")
def case_events(case_id: str, after: int = 0):
    return pg_exec("""SELECT event_id, case_id, ts, seq, stage, node, via_edge, kind, actor, agent_fqn, agent_version, tool,
                             duration_ms, summary, why, citations, context, payload_ref, payload_hash, run_ref, tokens, credits_est
                      FROM pa.pa_event WHERE case_id=%s AND seq > %s ORDER BY seq""", (case_id, after), fetch=True)


@app.get("/api/cases/{case_id}/events/{event_id}/payload")
def event_payload(case_id: str, event_id: int):
    """Technical mode only: full payload from Snowflake (PA_TECH_VIEWER grants SELECT on PA_EVENT_PAYLOAD)."""
    ev = pg_one("SELECT payload_ref FROM pa.pa_event WHERE case_id=%s AND event_id=%s", (case_id, event_id))
    if not ev or not ev["payload_ref"]:
        raise HTTPException(404, "no payload")
    r = sf_rows(f"SELECT PAYLOAD FROM {DB}.WORKFLOW.PA_EVENT_PAYLOAD WHERE PAYLOAD_REF=%s", [ev["payload_ref"]])
    return {"payload_ref": ev["payload_ref"], "payload": jload(r[0]["PAYLOAD"]) if r else None}


@app.get("/api/cases/{case_id}/audit")
def case_audit(case_id: str):
    """Audit replay: every step with its why, versions and hashes, plus the hash-chain verdict."""
    return audit.timeline(case_id)


@app.get("/api/cases/{case_id}/audit/export")
def case_audit_export(case_id: str):
    return Response(json.dumps(audit.export(case_id), default=str, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{case_id}-audit.json"'})


@app.get("/api/cases/{case_id}/audit/{seq}")
def case_audit_step(case_id: str, seq: int):
    """One step exactly as recorded: hashed record + full input/output, with the payload hash re-checked."""
    r = audit.step(case_id, seq)
    if not r:
        raise HTTPException(404, "step not in the audit ledger")
    return r


@app.get("/api/cases/{case_id}/review")
def case_review(case_id: str):
    """Criterion-by-criterion review model: answers, sources, quotes, payer checks and attention flags."""
    r = review_view.build(case_id)
    if not r:
        raise HTTPException(404, "case not found")
    return r


@app.get("/api/cases/{case_id}/chart-docs")
def case_chart_docs(case_id: str):
    """Unattached files in the patient's chart, ranked against the payer's open asks and missing attachments."""
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    return chart_attach.chart_docs(ctx)


@app.post("/api/cases/{case_id}/attach")
async def case_attach(case_id: str, req: Request):
    """Attach a chart file to the order as the signed-in person (Supervised review or Interactive)."""
    b = await req.json()
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    try:
        return await asyncio.to_thread(chart_attach.attach, ctx, b.get("path") or "", b.get("by") or _user(req),
                                       b.get("ask"))
    except ValueError as e:
        _bad(e)


@app.get("/api/cases/{case_id}/sources/{doc_id:path}")
def case_source(case_id: str, doc_id: str):
    r = review_view.source_detail(case_id, doc_id)
    if not r:
        raise HTTPException(404, "source not found for this case")
    return r


@app.get("/api/cases/{case_id}/files/{doc_id:path}")
def case_file(case_id: str, doc_id: str):
    """The attachment's bytes, streamed by the hub (stage presigned URLs are not reachable from every network)."""
    r = review_view.source_detail(case_id, doc_id)
    if not r or r["kind"] != "attachment":
        raise HTTPException(404, "document not found for this case")
    name = doc_id.rsplit("/", 1)[-1]
    return Response(docstore.read(doc_id), media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{name}"', "Cache-Control": "private, no-store"})


@app.get("/api/cases/{case_id}/metrics")
def case_metrics(case_id: str):
    return metrics.case(case_id)


@app.get("/api/metrics")
def all_metrics():
    return metrics.overview()


@app.get("/api/tasks")
def tasks(role: str = None):
    q = """SELECT t.*, c.patient_name, c.order_id, c.cpt, c.service, c.lane, c.readiness, c.urgent, c.demo_batch
           FROM pa.pa_task t JOIN pa.pa_case c USING (case_id) WHERE t.state='open'"""
    rows = pg_exec(q + (" AND t.assignee_role=%s" if role else "") + " ORDER BY c.urgent DESC, t.created_at",
                   (role,) if role else None, fetch=True)
    counts = {k: sum(1 for r in rows if r["kind"] == k) for k in ("approve", "cosign", "takeover", "fix")}
    return {"counts": counts, "tasks": rows}


@app.post("/api/cases/{case_id}/review")
async def review(case_id: str, req: Request):
    b = await req.json()
    if b.get("action") not in ("approve", "refine", "handoff", "cancel"):
        raise HTTPException(400, "action must be approve|refine|handoff|cancel")
    try:
        controller.review(case_id, b["action"], b.get("by") or _user(req), b.get("comment"), b.get("items"))
    except (KeyError, ValueError) as e:
        _bad(e)
    return {"ok": True}


@app.post("/api/cases/{case_id}/cosign")
async def cosign(case_id: str, req: Request):
    b = await req.json()
    if b.get("action") not in ("cosign", "return"):
        raise HTTPException(400, "action must be cosign|return")
    try:
        controller.cosign(case_id, b["action"], b.get("by") or _user(req), b.get("comment"), b.get("items"))
    except (KeyError, ValueError) as e:
        _bad(e)
    return {"ok": True}


@app.post("/api/cases/{case_id}/takeover")
async def takeover(case_id: str, req: Request):
    b = await req.json() if (await req.body()) else {}
    controller.take_over(case_id, b.get("by") or _user(req), b.get("reason") or "coordinator took over")
    return {"ok": True}


@app.post("/api/cases/{case_id}/chat")
async def chat(case_id: str, req: Request):
    b = await req.json()
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    try:
        if b.get("answer"):
            a = b["answer"]
            lane_int.record_answer(ctx, a["item_id"], a.get("answer"), a.get("source_doc"), b.get("by") or _user(req),
                                   proposed_by="coordinator agent" if a.get("proposed") else None)
        if b.get("message"):
            return await asyncio.to_thread(lane_int.chat, ctx, b["message"], None, b.get("by") or _user(req))
    except ValueError as e:
        _bad(e)
    return {"ok": True}


@app.get("/api/cases/{case_id}/readiness")
def case_readiness(case_id: str):
    """Deterministic readiness on the data as it is now (same PA_GATE as the release check) + fix proposals."""
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    st = lane_int.state(ctx)
    return {**st, "verdict": lane_int.verdict_text(st), "proposals": lane_int._prepare(ctx, [], st)}


@app.post("/api/cases/{case_id}/apply")
async def case_apply(case_id: str, req: Request):
    """Apply one proposed change (agent's or hub's) as the signed-in person."""
    b = await req.json()
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    p = b.get("proposal") or {}
    if p.get("type") not in ("record_answer", "attach_document") or not p.get("item_id") or not p.get("source_doc"):
        raise HTTPException(400, "proposal needs type, item_id and source_doc")
    try:
        st = await asyncio.to_thread(lane_int.apply, ctx, p, b.get("by") or _user(req))
    except ValueError as e:
        _bad(e)
    return {**st, "verdict": lane_int.verdict_text(st)}


@app.post("/api/cases/{case_id}/apply-all")
async def case_apply_all(case_id: str, req: Request):
    """Apply a list of proposals in one request; each is validated on its own, failures are reported per item."""
    b = await req.json()
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    ps = [p for p in b.get("proposals") or []
          if p.get("type") in ("record_answer", "attach_document") and p.get("item_id") and p.get("source_doc")]
    if not ps:
        raise HTTPException(400, "no valid proposals")
    st, results = await asyncio.to_thread(lane_int.apply_all, ctx, ps, b.get("by") or _user(req))
    return {**st, "verdict": lane_int.verdict_text(st), "results": results}


@app.post("/api/cases/{case_id}/regrade")
async def case_regrade(case_id: str, req: Request):
    """Packet critic on the current packet, no release (Interactive 'Grade now')."""
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    st = await asyncio.to_thread(lane_int.regrade, ctx, _user(req))
    return {**st, "verdict": lane_int.verdict_text(st), "proposals": lane_int._prepare(ctx, [], st)}


@app.post("/api/cases/{case_id}/sign-off")
async def sign_off(case_id: str, req: Request):
    b = await req.json() if (await req.body()) else {}
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    r = await asyncio.to_thread(lane_int.sign_off, ctx, b.get("by") or _user(req))
    return {"released": r["released"], "reason": r["reason"]}


@app.post("/api/cases/{case_id}/release")
async def release_case(case_id: str):
    """Dry-run the release gate (fresh critic + PA_GATE) without changing lanes. Used by the Release panel."""
    import release as R
    ctx = steps.CaseContext.load(case_id)
    if not ctx:
        raise HTTPException(404, "case not found")
    gate = await asyncio.to_thread(steps.critic, ctx, "release")
    ctx.save()
    return {"gate": gate, "ready": steps.ready(gate, R.THRESHOLD), "gaps": steps.gaps_text(gate, ctx)}


# ---------------- orders ----------------
@app.get("/api/orders")
def orders():
    return sf_rows(f"""SELECT o.ORDER_ID, o.MRN, p.FIRST_NAME||' '||p.LAST_NAME AS PATIENT, o.CPT, s.SERVICE, o.ORDERED_AT
                       FROM {DB}.CLINICAL.ORDER_REQUEST o JOIN {DB}.CLINICAL.PATIENT p ON p.MRN=o.MRN
                       JOIN {DB}.CLINICAL.SERVICE_CATALOG s ON s.CPT=o.CPT ORDER BY o.ORDERED_AT DESC""")


def _case_by_order():
    return {r["order_id"]: r for r in pg_exec(
        "SELECT DISTINCT ON (order_id) order_id, case_id, status, lane FROM pa.pa_case ORDER BY order_id, created_at DESC",
        fetch=True)}


@app.post("/api/orders/{order_id}/triage")
def triage_order(order_id: str):
    try:
        d = controller.decide(order_id)
    except KeyError as e:
        _bad(e)
    return {"order_id": order_id, "lane": d["triage_lane"], "path": d["path"], "latency_ms": d["latency_ms"],
            "probs": d["probs"], "checks": d["checks"], "model": triage.MODEL, "threshold": triage.AUTO_THRESHOLD}


@app.get("/api/ehr/orders")
def ehr_orders():
    rows = sf_rows(f"""SELECT o.ORDER_ID, o.MRN, p.FIRST_NAME||' '||p.LAST_NAME AS PATIENT, o.CPT, s.SERVICE, o.STATUS,
                              o.URGENT, o.SIGNED_AT, o.SERVICE_START, o.CRD_RESULT:pa_needed::STRING AS PA_NEEDED,
                              o.CRD_RESULT:policy_id::STRING AS POLICY_ID, t.LANE AS LAST_OUTCOME
                       FROM {DB}.CLINICAL.ORDER_REQUEST o JOIN {DB}.CLINICAL.PATIENT p ON p.MRN = o.MRN
                       JOIN {DB}.CLINICAL.SERVICE_CATALOG s ON s.CPT = o.CPT
                       LEFT JOIN (SELECT ORDER_ID, LANE FROM {DB}.WORKFLOW.TRIAGE_DECISION
                                  QUALIFY ROW_NUMBER() OVER (PARTITION BY ORDER_ID ORDER BY DECIDED_AT DESC) = 1) t
                              ON t.ORDER_ID = o.ORDER_ID
                       WHERE o.STATUS IS NOT NULL ORDER BY o.ORDER_ID""")
    byo = _case_by_order()
    for r in rows:
        c = byo.get(r["ORDER_ID"]) or {}
        r["CASE_ID"], r["CASE_STATUS"], r["CASE_LANE"] = c.get("case_id"), c.get("status"), c.get("lane")
    return rows


@app.get("/api/ehr/orders/{order_id}")
def ehr_order(order_id: str):
    o = sf_rows(f"""SELECT o.ORDER_ID, o.MRN, p.FIRST_NAME||' '||p.LAST_NAME AS PATIENT, p.PAYER_MEMBER_ID AS MEMBER_ID,
                           o.CPT, s.SERVICE, o.ICD10, o.STATUS, o.URGENT, o.SIGNED_AT, o.SERVICE_START, o.SERVICE_END,
                           o.UNITS, o.PLACE_OF_SERVICE, o.PERFORMER_NPI, o.FACILITY_NPI, o.CRD_RESULT
                    FROM {DB}.CLINICAL.ORDER_REQUEST o JOIN {DB}.CLINICAL.PATIENT p ON p.MRN = o.MRN
                    JOIN {DB}.CLINICAL.SERVICE_CATALOG s ON s.CPT = o.CPT WHERE o.ORDER_ID = %s""", [order_id])
    if not o:
        raise HTTPException(404, "order not found")
    o = o[0]
    for k in ("ICD10", "CRD_RESULT"):
        o[k] = jload(o[k])
    policy = (o["CRD_RESULT"] or {}).get("policy_id")
    items = sf_rows(f"""SELECT q.SEQ, q.ITEM_ID, q.TEXT, q.REQUIRED, COALESCE(q.ITEM_TYPE, 'string') AS ITEM_TYPE,
                               q.CRITERION_ID, r.ANSWER::STRING AS ANSWER, r.SOURCE_DOC, r.SOURCE_SPAN, r.ANSWERED_BY
                        FROM {DB}.CLINICAL.QUESTIONNAIRE q
                        LEFT JOIN {DB}.CLINICAL.V_EFFECTIVE_RESPONSE r ON r.ITEM_ID = q.ITEM_ID AND r.ORDER_ID = %s
                        WHERE q.POLICY_ID = %s ORDER BY q.SEQ""", [order_id, policy]) if policy else []
    docs = sf_rows(f"""SELECT RELATIVE_PATH, DOC_TYPE, DOC_DATE, SOURCE, AUTHOR, TITLE
                       FROM {DB}.CLINICAL.DOCUMENT_ATTACHMENT WHERE ORDER_ID = %s ORDER BY DOC_DATE""", [order_id])
    checks = [{k: f[k] for k in ("CHECK_ID", "CHECK_NAME", "RESULT", "EVIDENCE", "SOURCE")} for f in steps.findings(order_id)]
    last = sf_rows(f"""SELECT LANE, PATH, PROBS, GATE_CHECKS, LATENCY_MS, DECIDED_AT FROM {DB}.WORKFLOW.TRIAGE_DECISION
                       WHERE ORDER_ID = %s ORDER BY DECIDED_AT DESC LIMIT 1""", [order_id])
    for t in last:
        for k in ("PROBS", "GATE_CHECKS"):
            t[k] = jload(t[k])
    c = _case_by_order().get(order_id) or {}
    return {"order": o, "questionnaire": items, "documents": docs, "presubmission": checks,
            "triage": last[0] if last else None, "case_id": c.get("case_id")}


@app.post("/api/orders/{order_id}/start")
def start(order_id: str, req: Request):
    """'Send to PA hub' from the mock EHR screen: builds the FHIR request the EHR would send and takes the intake path."""
    try:
        r = intake.receive(ehr_mock.request_bundle(order_id), source="urn:ehr:mock", actor=_user(req))
    except KeyError as e:
        _bad(e)
    except fhir_pas.RequestError as e:
        raise HTTPException(422, "; ".join(e.problems))
    return {"started": order_id, "orchestrator": "controller", **r}


@app.get("/api/orders/{order_id}/fhir")
def order_fhir(order_id: str):
    """The FHIR request bundle the mock EHR would POST to /pas/requests (for inspection and integration tests)."""
    try:
        return ehr_mock.request_bundle(order_id)
    except KeyError:
        raise HTTPException(404, "order not found")


@app.post("/api/orders/{order_id}/start-legacy")
def start_legacy(order_id: str, req: Request):
    try:
        r = controller.submit_order(order_id, actor=_user(req))
    except KeyError as e:
        _bad(e)
    return {"started": order_id, "orchestrator": "controller", **r}


# ---------------- ask (coordinator Q&A, stateless) ----------------
@app.post("/api/ask")
async def ask(req: Request):
    import agents as A
    b = await req.json()
    q = b.get("question", "")
    if b.get("case_id"):
        q = f"(Context: PA case {b['case_id']}) " + q
    res = await asyncio.to_thread(A.call, A.COORDINATOR, q)
    return {"answer": res["text"]}


# ---------------- live events (SSE) ----------------
@app.get("/api/events")
async def events():
    async def gen():
        async with await psycopg.AsyncConnection.connect(pg_dsn(), autocommit=True) as c:
            await c.execute("LISTEN pa_events")
            yield "retry: 3000\nevent: hello\ndata: {}\n\n"
            while True:
                # notifies(timeout=) ends cleanly after 15 s idle; cancelling __anext__ would kill the generator
                async for n in c.notifies(timeout=15):
                    yield f"data: {n.payload}\n\n"
                yield ": ping\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ---------------- payer callback (PAS ClaimResponse) ----------------
@app.post("/pas/notify")
async def pas_notify(req: Request):
    if NOTIFY_TOKEN and req.headers.get("x-pa-token") != NOTIFY_TOKEN:
        raise HTTPException(401, "bad token")
    b = await req.json()
    r = fhir_pas.parse_claim_response(b)
    case_id = r["case_id"] or b.get("provider_case")
    if not case_id or not pg_one("SELECT 1 AS x FROM pa.pa_case WHERE case_id=%s", (case_id,)):
        raise HTTPException(404, "unknown provider case")
    pg_exec("INSERT INTO pa.pa_inbox (case_id, payer_ref, kind, payload) VALUES (%s,%s,%s,%s::jsonb)",
            (case_id, r["claim_id"], r["status"], json.dumps(b)))
    controller.on_payer_response(case_id, r)
    return {"ok": True, "status": r["status"]}


# ---------------- admin (reset; demo is added by demo.py) ----------------
def require_admin(req: Request):
    if ADMIN_TOKEN and req.headers.get("x-pa-admin") != ADMIN_TOKEN:
        raise HTTPException(403, "admin token required")


@app.get("/api/settings/ai-pricing")
def ai_pricing_get():
    return {**ai_usage.posture(), "editions": ai_usage.EDITIONS}


@app.put("/api/settings/ai-pricing")
async def ai_pricing_put(req: Request):
    require_admin(req)
    try:
        return ai_usage.set_posture(await req.json())
    except (ValueError, TypeError, KeyError) as e:
        raise HTTPException(400, f"invalid pricing: {e}")


try:
    import admin
    admin.mount(app, require_admin)
except ImportError:
    pass
intake.mount(app, lambda r: _user(r))


# ---------------- static React app ----------------
if STATIC.exists():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = STATIC / path
        # the shell must revalidate each load so a redeploy is picked up; hashed /assets/* can stay cached
        return FileResponse(f if path and f.is_file() else STATIC / "index.html", headers={"Cache-Control": "no-cache"})
