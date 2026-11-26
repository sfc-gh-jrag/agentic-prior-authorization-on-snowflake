"""Shared connections and the pa_event / pa_task writers.

Postgres (pa.*) is the source of truth for case state, events and tasks. Every event is also
mirrored to Snowflake WORKFLOW.PA_EVENT for analytics; full payloads go to WORKFLOW.PA_EVENT_PAYLOAD
(PHI-bearing, PA_TECH_VIEWER only) and the event keeps just a hash + reference.

Audit trail: each event's canonical record (fields + versions + payload hash) is SHA-256 hashed and chained
to the case's previous event (prev_hash). The record, hash and payload are appended to AUDIT.EVENT_LEDGER,
which the app can only INSERT into and demo resets never touch. audit.verify() re-checks the chain.
"""
import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone

import psycopg
import snowflake.connector
from psycopg.types.json import Jsonb


def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        raise RuntimeError(f"{name} is not set")
    return v


DB = env("PA_DB", "PA_PROVIDER")
WH = env("PA_WH", "PA_WH")
ROLE = env("PA_APP_ROLE", "PA_PROVIDER_APP")
IN_SPCS = os.path.exists("/snowflake/session/token")


# ---------------- Snowflake ----------------
def sf():
    if IN_SPCS:
        return snowflake.connector.connect(
            host=os.environ["SNOWFLAKE_HOST"], account=os.environ["SNOWFLAKE_ACCOUNT"],
            authenticator="oauth", token=open("/snowflake/session/token").read(),
            warehouse=WH, database=DB, role=ROLE, client_session_keep_alive=True)
    return snowflake.connector.connect(connection_name=env("SNOW_CONNECTION", required=True),
                                       warehouse=WH, database=DB, role=ROLE)


_local = threading.local()


def sf_rows(sql, params=None):
    if getattr(_local, "cx", None) is None:
        _local.cx = sf()
    try:
        cur = _local.cx.cursor(snowflake.connector.DictCursor)
        cur.execute(sql, params or [])
        return cur.fetchall()
    except snowflake.connector.errors.ProgrammingError as e:
        if "Authentication token has expired" in str(e) or "390114" in str(e):
            _local.cx = sf()
            return sf_rows(sql, params)
        raise


# Long-lived pool for independent reads: each worker keeps its own warm connection (sf_rows is per-thread), so a
# fan-out of N queries costs ~the slowest one instead of the sum.
_pool = __import__("concurrent.futures", fromlist=["ThreadPoolExecutor"]).ThreadPoolExecutor(
    max_workers=int(env("SF_POOL", "8")), thread_name_prefix="sf-read")


def sf_submit(sql, params=None):
    """Start a read in the pool; returns a Future whose .result() is the rows."""
    return _pool.submit(sf_rows, sql, params)


def sf_many(*queries):
    """Run (sql, params) pairs concurrently; returns their row lists in the same order.
    Inside a pool worker it runs them in turn (nested fan-out on a bounded pool can deadlock)."""
    if threading.current_thread().name.startswith("sf-read"):
        return [sf_rows(q, p) for q, p in queries]
    return [f.result() for f in [sf_submit(q, p) for q, p in queries]]


def bg(fn, *args, **kw):
    """Run any callable in the pool (e.g. a helper that issues several reads)."""
    return _pool.submit(fn, *args, **kw)


def run_all(*fns):
    """Call zero-arg callables concurrently in the pool; results in order. Serial when already on a pool worker."""
    if threading.current_thread().name.startswith("sf-read"):
        return [f() for f in fns]
    return [x.result() for x in [_pool.submit(f) for f in fns]]


def jload(v):
    return json.loads(v) if isinstance(v, str) else v


# ---------------- Postgres ----------------
def pg_dsn():
    return (f"host={env('PG_HOST', required=True)} port={env('PG_PORT', '5432')} dbname={env('PG_DB', 'postgres')} "
            f"user={env('PG_USER', required=True)} password={env('PG_PASSWORD', required=True)} "
            f"sslmode={env('PG_SSLMODE', 'require')} connect_timeout=15")


def pg_exec(sql, params=None, fetch=False):
    with psycopg.connect(pg_dsn(), autocommit=True) as c, c.cursor() as cur:
        cur.execute(sql, params)
        if fetch:
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def pg_one(sql, params=None):
    r = pg_exec(sql, params, fetch=True)
    return r[0] if r else None


# ---------------- PHI masking ----------------
_MRN = re.compile(r"\bLH-\d{5,}\b")
_MEMBER = re.compile(r"\b(?!MHP-|AUTH-)[A-Z]{2,4}-?\d{6,}\b")   # payer claim (MHP-) and auth (AUTH-) numbers aren't PHI
_DATE = re.compile(r"\b(19|20)\d{2}-\d{2}-\d{2}\b")


def mask(text, names=(), limit=600):
    """Deterministic mask for event text. AI_REDACT misses MRNs/member IDs, so these are regex-masked
    and the case's known patient name is replaced verbatim. Clinical dates are kept (service windows matter).
    limit: summaries stay short; `why` carries full agent replies (Interactive chat) and gets WHY_LIMIT."""
    if not text:
        return text
    t = _MRN.sub("[MRN]", str(text))
    t = _MEMBER.sub("[MEMBER_ID]", t)
    for n in names:
        for part in filter(None, [n] + (n or "").split()):
            if len(part) > 2:
                t = re.sub(rf"\b{re.escape(part)}\b", "[NAME]", t)
    return t[:limit]


WHY_LIMIT = 8000


# ---------------- events ----------------
_seq_lock = threading.Lock()
# Snowflake copies of each event (payload, audit ledger, PA_EVENT mirror) go through one FIFO worker so the caller
# only waits for the Postgres insert. One worker keeps the ledger in seq order; all three were best-effort already.
_sf_q = __import__("queue").Queue()


def _sf_worker():
    while True:
        what, sql, args = _sf_q.get()
        try:
            sf_rows(sql, args)
        except Exception as e:
            print(f"{what}:", e, flush=True)
        finally:
            _sf_q.task_done()


threading.Thread(target=_sf_worker, daemon=True, name="sf-event-mirror").start()


def flush_events(timeout=30):
    """Wait for queued Snowflake event writes (tests, shutdown)."""
    import time as _t
    end = _t.time() + timeout
    while _sf_q.unfinished_tasks and _t.time() < end:
        _t.sleep(0.1)


def _payload_ref(case_id, payload):
    body = json.dumps(payload, default=str, sort_keys=True)
    h = hashlib.sha256(body.encode()).hexdigest()
    ref = f"{case_id}:{uuid.uuid4().hex[:12]}"
    _sf_q.put(("payload store", f"INSERT INTO {DB}.WORKFLOW.PA_EVENT_PAYLOAD (PAYLOAD_REF, CASE_ID, PAYLOAD, PAYLOAD_HASH) "
               f"SELECT %s, %s, PARSE_JSON(%s), %s", [ref, case_id, body, h]))
    return ref, h, body


BUILD = os.environ.get("IMAGE_TAG") or os.environ.get("BUILD") or "local"
GENESIS = "0" * 64


def canonical(rec):
    return json.dumps(rec, default=str, sort_keys=True, separators=(",", ":"))


def emit(case_id, stage, node, kind, actor, *, summary=None, why=None, via_edge=None, agent_fqn=None,
         agent_version=None, tool=None, duration_ms=None, citations=None, context=None, payload=None,
         run_ref=None, tokens=None, credits_est=None, names=(), versions=None, usage=None):
    """Append one pa_event (Postgres NOTIFY drives the UI), chain it into the audit ledger and mirror it to Snowflake."""
    ref = h = body = None
    if payload is not None:
        ref, h, body = _payload_ref(case_id, payload)
    versions = {"build": BUILD, **(versions or {})}
    if agent_version:
        versions.setdefault("agent", agent_version)
    row = dict(case_id=case_id, stage=stage, node=node, via_edge=via_edge, kind=kind, actor=actor,
               agent_fqn=agent_fqn, agent_version=agent_version, tool=tool, duration_ms=duration_ms,
               summary=mask(summary, names), why=mask(why, names, WHY_LIMIT), citations=json.dumps(citations or []),
               context=json.dumps(context, default=str) if context is not None else None,
               payload_ref=ref, payload_hash=h, run_ref=run_ref, tokens=tokens, credits_est=credits_est,
               versions=json.dumps(versions, default=str))
    with _seq_lock:
        last = pg_one("SELECT seq, event_hash FROM pa.pa_event WHERE case_id=%s ORDER BY seq DESC LIMIT 1", (case_id,)) or {}
        seq, prev = (last.get("seq") or 0) + 1, last.get("event_hash") or GENESIS
        ts = datetime.now(timezone.utc)
        rec = {"case_id": case_id, "seq": seq, "ts": ts.isoformat(), "stage": stage, "node": node, "kind": kind,
               "actor": actor, "summary": row["summary"], "why": row["why"], "citations": citations or [],
               "context": context, "tool": tool, "agent_fqn": agent_fqn, "run_ref": run_ref,
               "payload_hash": h, "versions": versions, "prev_hash": prev}
        record = canonical(rec)
        eh = hashlib.sha256(record.encode()).hexdigest()
        ev = pg_one("""INSERT INTO pa.pa_event (case_id, seq, ts, stage, node, via_edge, kind, actor, agent_fqn, agent_version,
                         tool, duration_ms, summary, why, citations, context, payload_ref, payload_hash, run_ref, tokens,
                         credits_est, versions, prev_hash, event_hash)
                       VALUES (%(case_id)s, %(seq)s, %(ts)s, %(stage)s, %(node)s, %(via_edge)s, %(kind)s, %(actor)s,
                         %(agent_fqn)s, %(agent_version)s, %(tool)s, %(duration_ms)s, %(summary)s, %(why)s, %(citations)s::jsonb,
                         %(context)s::jsonb, %(payload_ref)s, %(payload_hash)s, %(run_ref)s, %(tokens)s, %(credits_est)s,
                         %(versions)s::jsonb, %(prev_hash)s, %(event_hash)s)
                       RETURNING event_id, seq, ts""", {**row, "seq": seq, "ts": ts, "prev_hash": prev, "event_hash": eh})
        # queued inside the seq lock so the ledger worker sees events in chain order
        _sf_q.put(("audit ledger", f"""INSERT INTO {DB}.AUDIT.EVENT_LEDGER (CASE_ID, SEQ, TS, EVENT_HASH, PREV_HASH, RECORD, PAYLOAD_HASH, PAYLOAD_JSON)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""", [case_id, seq, ts, eh, prev, record, h, body]))
        _sf_q.put(("event mirror", f"""INSERT INTO {DB}.WORKFLOW.PA_EVENT (EVENT_ID, CASE_ID, TS, SEQ, STAGE, NODE, VIA_EDGE, KIND, ACTOR,
                      AGENT_FQN, AGENT_VERSION, TOOL, DURATION_MS, SUMMARY, WHY, CITATIONS, PAYLOAD_REF, PAYLOAD_HASH,
                      RUN_REF, TOKENS, CREDITS_EST)
                    SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,PARSE_JSON(%s),%s,%s,%s,%s,%s""",
                   [ev["event_id"], case_id, ev["ts"], ev["seq"], stage, node, via_edge, kind, actor, agent_fqn,
                    agent_version, tool, duration_ms, row["summary"], row["why"], row["citations"], ref, h,
                    run_ref, tokens, credits_est]))
    if usage:
        import ai_usage   # late: ai_usage imports db
        try:
            ai_usage.record(case_id, stage, agent_fqn, usage, ms=duration_ms)
        except Exception as e:
            print(f"ai_usage record: {e}", flush=True)
    return ev


# ---------------- tasks ----------------
def open_task(case_id, kind, assignee_role, detail=None):
    return pg_one("""INSERT INTO pa.pa_task (case_id, kind, assignee_role, detail) VALUES (%s,%s,%s,%s::jsonb)
                     ON CONFLICT (case_id, kind) WHERE state = 'open' DO UPDATE SET detail = EXCLUDED.detail
                     RETURNING task_id""", (case_id, kind, assignee_role, json.dumps(detail or {}, default=str)))


def close_task(case_id, kind, by, state="done"):
    pg_exec("UPDATE pa.pa_task SET state=%s, closed_at=now(), closed_by=%s WHERE case_id=%s AND kind=%s AND state='open'",
            (state, by, case_id, kind))


def set_case(case_id, **cols):
    if not cols:
        return
    sets = ", ".join(f"{k} = %({k})s" for k in cols)
    for k, v in cols.items():
        if isinstance(v, dict):
            cols[k] = Jsonb(v)
    pg_exec(f"UPDATE pa.pa_case SET {sets} WHERE case_id = %(case_id)s", {**cols, "case_id": case_id})
    if "status" in cols:   # mirror onto the originating EHR request (StatusSink); never fail the caller
        try:
            import contracts
            contracts.case_status_changed(case_id, cols["status"])
        except Exception as e:  # noqa: BLE001
            print("status sink:", e, flush=True)
