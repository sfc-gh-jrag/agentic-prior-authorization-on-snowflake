"""pas-gateway -- payer UM hub (runs on SPCS in the payer account). Mirrors the provider hub's architecture.

- PAS door: POST /fhir/Claim/$submit (+ $inquire). controller.receive stores the request of record, queues a durable
  triage job and returns a queued ClaimResponse. Auth fails closed: the shared X-PA-Token when configured, otherwise
  only SPCS-ingress-authenticated callers (or a local run).
- controller.py orchestrates: triage (pre_route + gate, snowflake-decision confirming) -> Auto (L0) / UM nurse (L1,
  LangGraph) / physician (L2, agent thread) -> determination gate -> um.outbox -> notice relay -> provider /pas/notify.
- Snowflake Postgres (um.*) is the source of truth; um.event / um.task / um.auth_request NOTIFY um_events, streamed as SSE.
  Every event is hash-chained into AUDIT.EVENT_LEDGER and mirrored to WORKFLOW.UM_EVENT.
"""
import asyncio
import json
import os
import pathlib
import re
import tempfile
import threading
from contextlib import asynccontextmanager

import httpx
import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import audit
import ai_usage
import controller
import demo
import determination
import lane_md
import metrics
import notice
import steps
from db import DB, IN_SPCS, IllegalTransition, busy, auth_row, emit, jload, job_worker, pg_dsn, pg_exec, pg_one, sf_rows

INBOUND_TOKEN = os.environ.get("PAS_INBOUND_TOKEN", "")
ADMIN_TOKEN = os.environ.get("PA_ADMIN_TOKEN", "")
STATIC = pathlib.Path(__file__).parent / "static"
SCHEMA_SQL = pathlib.Path(__file__).parent / "schema.sql"
AUTH_DOCS = f"{DB}.WORKFLOW.AUTH_DOCS"
STATE = {"schema": None, "last_error": None, "received": 0}


def _boot():
    try:
        pg_exec(SCHEMA_SQL.read_text())
        STATE["schema"] = "applied"
        print("schema applied", flush=True)
    except Exception as e:  # noqa: BLE001
        STATE["schema"] = "error"
        STATE["last_error"] = "schema: " + str(e)[:400]
        print("schema error:", e, flush=True)
        return
    threading.Thread(target=job_worker, args=(controller.on_job_error,), daemon=True, name="job-worker").start()
    threading.Thread(target=notice.relay_loop, daemon=True, name="notice-relay").start()
    demo.start_persona_if_enabled()


@asynccontextmanager
async def lifespan(_):
    threading.Thread(target=_boot, daemon=True).start()
    yield


app = FastAPI(title="pas-gateway (payer UM hub)", lifespan=lifespan)


def _user(req: Request, default="reviewer"):
    return req.headers.get("sf-context-current-user") or req.headers.get("x-pa-user") or default


def _inbound_ok(req: Request):
    """Fail closed: shared token when configured; else only callers authenticated by SPCS ingress (or a local run)."""
    if INBOUND_TOKEN:
        return req.headers.get("x-pa-token") == INBOUND_TOKEN
    return bool(req.headers.get("sf-context-current-user")) or not IN_SPCS


def _bad(e):
    if isinstance(e, KeyError):
        raise HTTPException(404, f"not found: {e}")
    if isinstance(e, PermissionError):
        raise HTTPException(409, str(e))
    raise HTTPException(409, str(e))


def _ctx(cid):
    ctx = steps.AuthContext.load(cid)
    if not ctx:
        raise HTTPException(404, "auth request not found")
    return ctx


# ---------------- health ----------------
@app.get("/healthz")
def healthz():
    return {"ok": True, "side": "payer", "orchestrator": "controller", **STATE, "relay": notice.STATE}


@app.post("/fn/health")
def fn_health():
    try:
        n = pg_exec("SELECT (SELECT count(*) FROM um.auth_request) AS auth_requests, (SELECT count(*) FROM um.event) AS events, "
                    "(SELECT count(*) FROM um.task WHERE state='open') AS open_tasks, "
                    "(SELECT count(*) FROM um.job WHERE state IN ('queued','running')) AS jobs", fetch=True)[0]
    except Exception as e:  # noqa: BLE001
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


# ---------------- PAS (Da Vinci PAS, trimmed) ----------------
@app.post("/fhir/Claim/$submit")
async def pas_submit(req: Request):
    if not _inbound_ok(req):
        raise HTTPException(401, "bad token")
    bundle = await req.json()
    try:
        out = await asyncio.to_thread(controller.receive, bundle, req.headers.get("x-provider-case"))
    except (ValueError, PermissionError) as e:
        raise HTTPException(409 if isinstance(e, PermissionError) else 400, str(e))
    STATE["received"] += 1
    return out


@app.post("/fhir/Claim/$inquire")
async def pas_inquire(req: Request):
    if not _inbound_ok(req):
        raise HTTPException(401, "bad token")
    p = {x.get("name"): x.get("valueString") for x in (await req.json()).get("parameter") or []}
    c = pg_one("SELECT * FROM um.auth_request WHERE auth_id=%s OR provider_case=%s LIMIT 1", (p.get("auth_id"), p.get("case_id")))
    if not c:
        raise HTTPException(404, "auth request not found")
    o = pg_one("SELECT payload FROM um.outbox WHERE auth_id=%s AND submission_seq=%s AND status='SENT'",
               (c["auth_id"], c["submission_seq"]))
    return jload(o["payload"]) if o else notice.queued_response(c)


@app.post("/admin/reset")
async def admin_reset(req: Request):
    if not (_inbound_ok(req) or (ADMIN_TOKEN and req.headers.get("x-pa-admin") == ADMIN_TOKEN)):
        raise HTTPException(401, "bad token")
    return await asyncio.to_thread(_reset)


def _reset():
    import agents as A
    # persona stays as configured (on by default) so a reset doesn't silently leave reviews waiting on a person
    r = sf_rows(f"CALL {DB}.WORKFLOW.RESET_DEMO()")
    pg_exec("SELECT um.reset_demo()")
    for t in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
        try:
            pg_exec(f"TRUNCATE {t}")
        except Exception:  # noqa: BLE001 - LangGraph tables not created yet
            pass
    STATE["received"] = 0
    return {"ok": True, "snowflake": jload(list(r[0].values())[0]) if r else None, "agent_threads_deleted": A.delete_pa_threads(),
            "audit_ledger": "kept"}


# ---------------- workbench: auth requests ----------------
@app.get("/api/cases")
def cases():
    return pg_exec("""SELECT c.auth_id AS case_id, c.auth_id, c.provider_case, c.member_id, c.member_name, c.provider_npi,
                             c.provider_name, c.cpt, c.service, c.policy_id, c.urgent, c.review_type, c.units, c.status, c.lane,
                             c.route_reason, c.escalation_path, c.submission_seq, c.auth_number, c.demo_batch, c.created_at,
                             c.updated_at, c.due_at, c.decided_at, c.clock_paused_s, c.determination->>'outcome' AS outcome,
                             (SELECT array_agg(kind) FROM um.task t WHERE t.auth_id = c.auth_id AND t.state='open') AS open_tasks,
                             (SELECT min(t.created_at) FROM um.task t WHERE t.auth_id = c.auth_id AND t.state='open') AS waiting_since,
                             (SELECT e.stage || ' · ' || e.node FROM um.event e WHERE e.auth_id = c.auth_id
                                ORDER BY e.seq DESC LIMIT 1) AS last_step,
                             (SELECT count(*) FROM um.event e WHERE e.auth_id = c.auth_id) AS events
                      FROM um.auth_request c ORDER BY c.updated_at DESC LIMIT 300""", fetch=True)


@app.get("/api/cases/{cid}")
def case(cid: str):
    c = pg_one("SELECT auth_id AS case_id, * FROM um.auth_request WHERE auth_id=%s", (cid,))
    if not c:
        raise HTTPException(404, "auth request not found")
    return {"case": c,
            "tasks": pg_exec("SELECT * FROM um.task WHERE auth_id=%s ORDER BY created_at", (cid,), fetch=True),
            "reviews": pg_exec("SELECT * FROM um.review WHERE auth_id=%s ORDER BY created_at", (cid,), fetch=True),
            "outbox": pg_exec("SELECT msg_id, submission_seq, kind, status, attempts, last_error, payload, created_at, sent_at "
                              "FROM um.outbox WHERE auth_id=%s ORDER BY submission_seq", (cid,), fetch=True),
            "inbox": pg_exec("SELECT * FROM um.inbox WHERE auth_id=%s ORDER BY received_at", (cid,), fetch=True),
            "busy": busy(cid)}


@app.get("/api/cases/{cid}/events")
def case_events(cid: str, after: int = 0):
    return pg_exec("""SELECT event_id, auth_id AS case_id, ts, seq, stage, node, via_edge, kind, actor, agent_fqn, agent_version,
                             tool, duration_ms, summary, why, citations, context, payload_ref, payload_hash, run_ref, tokens, credits_est
                      FROM um.event WHERE auth_id=%s AND seq > %s ORDER BY seq""", (cid, after), fetch=True)


@app.get("/api/cases/{cid}/events/{event_id}/payload")
def event_payload(cid: str, event_id: int):
    ev = pg_one("SELECT payload_ref FROM um.event WHERE auth_id=%s AND event_id=%s", (cid, event_id))
    if not ev or not ev["payload_ref"]:
        raise HTTPException(404, "no payload")
    r = sf_rows(f"SELECT PAYLOAD FROM {DB}.WORKFLOW.UM_EVENT_PAYLOAD WHERE PAYLOAD_REF=%s", [ev["payload_ref"]])
    if not r:
        raise HTTPException(404, "payload not mirrored yet")
    return {"payload_ref": ev["payload_ref"], "payload": jload(r[0]["PAYLOAD"])}


@app.get("/api/cases/{cid}/audit")
def case_audit(cid: str):
    return audit.timeline(cid)


@app.get("/api/cases/{cid}/audit/export")
def case_audit_export(cid: str):
    return Response(json.dumps(audit.export(cid), default=str, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{cid}-audit.json"'})


@app.get("/api/cases/{cid}/audit/{seq}")
def case_audit_step(cid: str, seq: int):
    s = audit.step(cid, seq)
    if not s:
        raise HTTPException(404, "not in ledger")
    return s


@app.get("/api/cases/{cid}/metrics")
def case_metrics(cid: str):
    return metrics.auth_request(cid)


@app.get("/api/cases/{cid}/triage")
def case_triage(cid: str):
    return sf_rows(f"""SELECT SUBMISSION_SEQ, PATH, PROBS, GATE_CHECKS, LANE, LATENCY_MS, CONFIG_VERSION, DECIDED_AT
                       FROM {DB}.WORKFLOW.TRIAGE_DECISION WHERE AUTH_ID=%s ORDER BY DECIDED_AT""", [cid])


@app.get("/api/cases/{cid}/document")
def document(cid: str, path: str):
    """A document the provider sent with this auth request, streamed from @AUTH_DOCS for the review UI."""
    pre = f"snowflake://{AUTH_DOCS}/"
    rel = path[len(pre):] if path.startswith(pre) else path
    if not (rel.startswith(f"{cid}/") or rel.startswith("_demo/")) or ".." in rel or "'" in rel:
        raise HTTPException(404, "not a document of this auth request")
    if rel.startswith("_demo/"):
        # Older demo auth requests captured the shared fixture link before their own copies existed: serve the
        # auth request's copy when the bundle has one, else the fixture, as long as the auth request really carries it.
        name = "/" + os.path.basename(rel)
        urls = [u for u in re.findall(r'"url":\s*"([^"]+)"', json.dumps(jload((auth_row(cid) or {}).get("bundle")) or {}))
                if u.endswith(name)]
        if not urls:
            raise HTTPException(404, "not a document of this auth request")
        own = next((u for u in urls if u.startswith(f"{pre}{cid}/")), None)
        if own:
            rel = own[len(pre):]
    with tempfile.TemporaryDirectory() as d:
        sf_rows(f"GET '@{AUTH_DOCS}/{rel}' 'file://{d}/'")
        f = os.path.join(d, os.path.basename(rel))
        if not os.path.exists(f):
            raise HTTPException(404, "document not on stage")
        raw = open(f, "rb").read()
    mt = "text/plain; charset=utf-8" if rel.endswith(".txt") else "application/pdf"
    return Response(raw, media_type=mt, headers={"Content-Disposition": f'inline; filename="{os.path.basename(rel)}"',
                                                 "Cache-Control": "private, no-store"})


# ---------------- human actions ----------------
@app.post("/api/cases/{cid}/nurse")
async def nurse(cid: str, req: Request):
    b = await req.json()
    try:
        await asyncio.to_thread(controller.nurse_action, cid, b.get("action"), b.get("by") or _user(req, "UM nurse"),
                                b.get("comment"), b.get("requested"))
    except (ValueError, IllegalTransition) as e:
        _bad(e)
    return {"ok": True}


@app.get("/api/cases/{cid}/md/state")
def md_state(cid: str):
    return lane_md.state(_ctx(cid))


@app.post("/api/cases/{cid}/md/chat")
async def md_chat(cid: str, req: Request):
    b = await req.json()
    if not (b.get("message") or "").strip():
        raise HTTPException(400, "message required")
    try:
        return await asyncio.to_thread(lane_md.chat, _ctx(cid), b["message"], b.get("by") or _user(req, "physician"))
    except ValueError as e:
        _bad(e)


@app.post("/api/cases/{cid}/md/draft")
async def md_draft(cid: str, req: Request):
    b = await req.json()
    try:
        return await asyncio.to_thread(lane_md.set_draft, _ctx(cid), b.get("draft") or b, b.get("by") or _user(req, "physician"))
    except ValueError as e:
        _bad(e)


@app.post("/api/cases/{cid}/md/sign")
async def md_sign(cid: str, req: Request):
    b = await req.json()
    try:
        return await asyncio.to_thread(lane_md.sign, _ctx(cid), b.get("by") or _user(req, "physician"), b.get("comment"))
    except (ValueError, IllegalTransition) as e:
        _bad(e)


@app.post("/api/cases/{cid}/md/p2p")
async def md_p2p(cid: str, req: Request):
    b = await req.json()
    await asyncio.to_thread(lane_md.offer_p2p, _ctx(cid), b.get("by") or _user(req, "physician"), b.get("note"))
    return {"ok": True}


@app.post("/api/cases/{cid}/gate-preview")
async def gate_preview(cid: str, req: Request):
    b = await req.json()
    ctx = _ctx(cid)
    return determination.preview(ctx, b.get("lane") or (auth_row(cid) or {}).get("lane") or "nurse",
                                 lane_md.normalize(ctx, b.get("draft") or {}) or {"outcome": b.get("outcome")})


@app.post("/api/cases/{cid}/takeover")
async def takeover(cid: str, req: Request):
    b = await req.json()
    try:
        await asyncio.to_thread(controller.take_over, cid, b.get("by") or _user(req, "physician"), b.get("reason") or "physician took over")
    except ValueError as e:
        _bad(e)
    return {"ok": True}


@app.post("/api/cases/{cid}/retry")
async def retry(cid: str, req: Request):
    try:
        await asyncio.to_thread(controller.retry, cid, _user(req, "UM operations"))
    except (ValueError, IllegalTransition) as e:
        _bad(e)
    return {"ok": True}


@app.post("/api/cases/{cid}/notice/retry")
def notice_retry(cid: str):
    notice.retry_failed(cid)
    return {"ok": True}


# ---------------- tasks, metrics, ask ----------------
@app.get("/api/tasks")
def tasks():
    rows = pg_exec("""SELECT t.task_id, t.auth_id AS case_id, t.kind, t.assignee_role, t.detail, t.created_at, c.member_name,
                             c.service, c.cpt, c.review_type, c.due_at, c.demo_batch, c.status
                      FROM um.task t JOIN um.auth_request c ON c.auth_id = t.auth_id WHERE t.state='open' ORDER BY c.due_at""", fetch=True)
    counts = {}
    for r in rows:
        counts[r["kind"]] = counts.get(r["kind"], 0) + 1
    return {"counts": counts, "tasks": rows}


@app.get("/api/metrics")
def overview():
    return metrics.overview()


@app.post("/api/ask")
async def ask(req: Request):
    import agents as A
    b = await req.json()
    q = (f"(Context: auth request {b['case_id']}) " if b.get("case_id") else "") + b.get("question", "")
    res = await asyncio.to_thread(A.call, A.REVIEWER, q)
    return {"answer": res["text"]}


# ---------------- demo ----------------
@app.get("/api/admin/demo")
def demo_status():
    return demo.status()


@app.post("/api/admin/demo")
async def demo_ctl(req: Request):
    b = await req.json()
    a = b.get("action")
    try:
        if a == "burst":
            return demo.burst(b.get("persona"))
        if a == "configure":
            return demo.configure(b.get("persona"), b.get("speed"))
    except ValueError as e:
        _bad(e)
    raise HTTPException(400, "action must be burst | configure")


@app.get("/api/settings/ai-pricing")
def ai_pricing_get():
    return {**ai_usage.posture(), "editions": ai_usage.EDITIONS}


@app.put("/api/settings/ai-pricing")
async def ai_pricing_put(req: Request):
    if ADMIN_TOKEN and req.headers.get("x-pa-admin") != ADMIN_TOKEN:
        raise HTTPException(403, "admin token required")
    try:
        return ai_usage.set_posture(await req.json())
    except (ValueError, TypeError, KeyError) as e:
        raise HTTPException(400, f"invalid pricing: {e}")


@app.post("/api/admin/reset")
async def ui_reset(req: Request):
    b = await req.json()
    if b.get("confirm") != "RESET":
        raise HTTPException(400, "confirm=RESET required")
    if ADMIN_TOKEN and req.headers.get("x-pa-admin") != ADMIN_TOKEN:
        raise HTTPException(403, "admin token required")
    return await asyncio.to_thread(_reset)


# ---------------- live events (SSE) ----------------
@app.get("/api/events")
async def events():
    async def gen():
        async with await psycopg.AsyncConnection.connect(pg_dsn(), autocommit=True) as c:
            await c.execute("LISTEN um_events")
            yield "retry: 3000\nevent: hello\ndata: {}\n\n"
            while True:
                async for n in c.notifies(timeout=15):
                    yield f"data: {n.payload}\n\n"
                yield ": ping\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ---------------- static React app ----------------
if STATIC.exists():
    app.mount("/assets", StaticFiles(directory=STATIC / "assets"), name="assets")

    @app.get("/{path:path}")
    def spa(path: str):
        f = STATIC / path
        # the shell must revalidate each load so a redeploy is picked up; hashed /assets/* can stay cached
        return FileResponse(f if path and f.is_file() else STATIC / "index.html", headers={"Cache-Control": "no-cache"})
