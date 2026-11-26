"""Shared connections, the um.event / um.task writers, auth request state transitions and the durable job queue.

Mirrors the provider hub (pa-hub-api/db.py): Postgres (um.*) is the source of truth; every event is hash-chained per
auth request and copied to Snowflake (WORKFLOW.UM_EVENT_PAYLOAD, AUDIT.EVENT_LEDGER, WORKFLOW.UM_EVENT) by one FIFO worker,
so callers only wait for the Postgres insert. Payer-side additions: a pooled Postgres connection, a central
transition() that refuses illegal status moves, and um.job (claimed with SKIP LOCKED) so auth request work survives restarts.
"""
import hashlib
import json
import os
import queue
import re
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import psycopg
import snowflake.connector
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


def env(name, default=None, required=False):
    v = os.environ.get(name, default)
    if required and not v:
        raise RuntimeError(f"{name} is not set")
    return v


DB = env("PA_DB", "PA_PAYER")
WH = env("PA_WH", "PA_WH")
ROLE = env("PA_APP_ROLE", "PA_PAYER_APP")
IN_SPCS = os.path.exists("/snowflake/session/token")
BUILD = os.environ.get("IMAGE_TAG") or os.environ.get("BUILD") or "local"
GENESIS = "0" * 64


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


# Independent reads fan out on a long-lived pool (each worker keeps a warm connection).
_pool = ThreadPoolExecutor(max_workers=int(env("SF_POOL", "8")), thread_name_prefix="sf-read")


def _on_pool():
    return threading.current_thread().name.startswith("sf-read")


def sf_many(*queries):
    """Run (sql, params) pairs concurrently; row lists in order. Serial on a pool worker (no nested fan-out)."""
    if _on_pool():
        return [sf_rows(q, p) for q, p in queries]
    return [f.result() for f in [_pool.submit(sf_rows, q, p) for q, p in queries]]


def run_all(*fns):
    """Call zero-arg callables concurrently; results in order."""
    if _on_pool():
        return [f() for f in fns]
    return [x.result() for x in [_pool.submit(f) for f in fns]]


def bg(fn, *a, **kw):
    return _pool.submit(fn, *a, **kw)


def jload(v):
    return json.loads(v) if isinstance(v, str) else v


def dumps(o):
    return json.dumps(o, default=lambda v: float(v) if hasattr(v, "as_tuple") else str(v))


# ---------------- Postgres (pooled) ----------------
def pg_dsn():
    return (f"host={env('PG_HOST', required=True)} port={env('PG_PORT', '5432')} dbname={env('PG_DB', 'postgres')} "
            f"user={env('PG_USER', required=True)} password={env('PG_PASSWORD', required=True)} "
            f"sslmode={env('PG_SSLMODE', 'require')} connect_timeout=15")


_pg = None
_pg_lock = threading.Lock()


def pg_pool():
    global _pg
    if _pg is None:
        with _pg_lock:
            if _pg is None:
                _pg = ConnectionPool(pg_dsn(), min_size=1, max_size=int(env("PG_POOL", "10")), open=True,
                                     kwargs={"autocommit": True}, name="um")
    return _pg


def pg_exec(sql, params=None, fetch=False):
    with pg_pool().connection() as c, c.cursor() as cur:
        cur.execute(sql, params)
        if fetch:
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def pg_one(sql, params=None):
    r = pg_exec(sql, params, fetch=True)
    return r[0] if r else None


# ---------------- PHI masking ----------------
_MEMBER = re.compile(r"\b(?!MHP-|AUTH-)[A-Z]{2,4}-?\d{6,}\b")   # payer auth request (MHP-) and auth (AUTH-) numbers aren't PHI
_MRN = re.compile(r"\bLH-\d{5,}\b")
WHY_LIMIT = 8000


def mask(text, names=(), limit=600):
    """Deterministic mask for event text: member ids / MRNs regex-masked, the member's name replaced verbatim."""
    if not text:
        return text
    t = _MRN.sub("[MRN]", str(text))
    t = _MEMBER.sub("[MEMBER_ID]", t)
    for n in names:
        for part in filter(None, [n] + (n or "").split()):
            if len(part) > 2:
                t = re.sub(rf"\b{re.escape(part)}\b", "[NAME]", t)
    return t[:limit]


# ---------------- events ----------------
_seq_lock = threading.Lock()
_sf_q = queue.Queue()


def _sf_worker():
    while True:
        what, sql, args = _sf_q.get()
        try:
            sf_rows(sql, args)
        except Exception as e:  # noqa: BLE001 - mirrors are best-effort; Postgres has the row
            print(f"{what}:", e, flush=True)
        finally:
            _sf_q.task_done()


threading.Thread(target=_sf_worker, daemon=True, name="sf-event-mirror").start()


def flush_events(timeout=30):
    end = time.time() + timeout
    while _sf_q.unfinished_tasks and time.time() < end:
        time.sleep(0.1)


def canonical(rec):
    return json.dumps(rec, default=str, sort_keys=True, separators=(",", ":"))


def _payload_ref(auth_id, payload):
    body = json.dumps(payload, default=str, sort_keys=True)
    h = hashlib.sha256(body.encode()).hexdigest()
    ref = f"{auth_id}:{uuid.uuid4().hex[:12]}"
    _sf_q.put(("payload store", f"INSERT INTO {DB}.WORKFLOW.UM_EVENT_PAYLOAD (PAYLOAD_REF, AUTH_ID, PAYLOAD, PAYLOAD_HASH) "
               "SELECT %s, %s, PARSE_JSON(%s), %s", [ref, auth_id, body, h]))
    return ref, h, body


def emit(auth_id, stage, node, kind, actor, *, summary=None, why=None, via_edge=None, agent_fqn=None,
         agent_version=None, tool=None, duration_ms=None, citations=None, context=None, payload=None,
         run_ref=None, tokens=None, credits_est=None, names=(), versions=None, usage=None):
    """Append one um.event (NOTIFY drives the UI), chain it into the audit ledger and mirror it to Snowflake."""
    ref = h = body = None
    if payload is not None:
        ref, h, body = _payload_ref(auth_id, payload)
    versions = {"build": BUILD, **(versions or {})}
    if agent_version:
        versions.setdefault("agent", agent_version)
    row = dict(auth_id=auth_id, stage=stage, node=node, via_edge=via_edge, kind=kind, actor=actor,
               agent_fqn=agent_fqn, agent_version=agent_version, tool=tool, duration_ms=duration_ms,
               summary=mask(summary, names), why=mask(why, names, WHY_LIMIT), citations=json.dumps(citations or []),
               context=dumps(context) if context is not None else None,
               payload_ref=ref, payload_hash=h, run_ref=run_ref, tokens=tokens, credits_est=credits_est,
               versions=dumps(versions))
    with _seq_lock:
        last = pg_one("SELECT seq, event_hash FROM um.event WHERE auth_id=%s ORDER BY seq DESC LIMIT 1", (auth_id,)) or {}
        seq, prev = (last.get("seq") or 0) + 1, last.get("event_hash") or GENESIS
        ts = datetime.now(timezone.utc)
        rec = {"auth_id": auth_id, "seq": seq, "ts": ts.isoformat(), "stage": stage, "node": node, "kind": kind,
               "actor": actor, "summary": row["summary"], "why": row["why"], "citations": citations or [],
               "context": jload(row["context"]), "tool": tool, "agent_fqn": agent_fqn, "run_ref": run_ref,
               "payload_hash": h, "versions": versions, "prev_hash": prev}
        record = canonical(rec)
        eh = hashlib.sha256(record.encode()).hexdigest()
        ev = pg_one("""INSERT INTO um.event (auth_id, seq, ts, stage, node, via_edge, kind, actor, agent_fqn, agent_version,
                         tool, duration_ms, summary, why, citations, context, payload_ref, payload_hash, run_ref, tokens,
                         credits_est, versions, prev_hash, event_hash)
                       VALUES (%(auth_id)s, %(seq)s, %(ts)s, %(stage)s, %(node)s, %(via_edge)s, %(kind)s, %(actor)s,
                         %(agent_fqn)s, %(agent_version)s, %(tool)s, %(duration_ms)s, %(summary)s, %(why)s, %(citations)s::jsonb,
                         %(context)s::jsonb, %(payload_ref)s, %(payload_hash)s, %(run_ref)s, %(tokens)s, %(credits_est)s,
                         %(versions)s::jsonb, %(prev_hash)s, %(event_hash)s)
                       RETURNING event_id, seq, ts""", {**row, "seq": seq, "ts": ts, "prev_hash": prev, "event_hash": eh})
        _sf_q.put(("audit ledger", f"""INSERT INTO {DB}.AUDIT.EVENT_LEDGER (AUTH_ID, SEQ, TS, EVENT_HASH, PREV_HASH, RECORD,
                    PAYLOAD_HASH, PAYLOAD_JSON) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                   [auth_id, seq, ts, eh, prev, record, h, body]))
        _sf_q.put(("event mirror", f"""INSERT INTO {DB}.WORKFLOW.UM_EVENT (EVENT_ID, AUTH_ID, TS, SEQ, STAGE, NODE, VIA_EDGE,
                    KIND, ACTOR, AGENT_FQN, AGENT_VERSION, TOOL, DURATION_MS, SUMMARY, WHY, CITATIONS, PAYLOAD_REF,
                    PAYLOAD_HASH, RUN_REF, TOKENS, CREDITS_EST)
                    SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,PARSE_JSON(%s),%s,%s,%s,%s,%s""",
                   [ev["event_id"], auth_id, ev["ts"], ev["seq"], stage, node, via_edge, kind, actor, agent_fqn,
                    agent_version, tool, duration_ms, row["summary"], row["why"], row["citations"], ref, h,
                    run_ref, tokens, credits_est]))
    if usage:
        import ai_usage   # late: ai_usage imports db
        try:
            ai_usage.record(auth_id, stage, agent_fqn, usage, ms=duration_ms)
        except Exception as e:
            print(f"ai_usage record: {e}", flush=True)
    return ev


# ---------------- tasks ----------------
def open_task(auth_id, kind, assignee_role, detail=None):
    return pg_one("""INSERT INTO um.task (auth_id, kind, assignee_role, detail) VALUES (%s,%s,%s,%s::jsonb)
                     ON CONFLICT (auth_id, kind) WHERE state = 'open' DO UPDATE SET detail = EXCLUDED.detail
                     RETURNING task_id""", (auth_id, kind, assignee_role, dumps(detail or {})))


def close_task(auth_id, kind, by, state="done"):
    pg_exec("UPDATE um.task SET state=%s, closed_at=now(), closed_by=%s WHERE auth_id=%s AND kind=%s AND state='open'",
            (state, by, auth_id, kind))


def close_all_tasks(auth_id, by, state="done"):
    pg_exec("UPDATE um.task SET state=%s, closed_at=now(), closed_by=%s WHERE auth_id=%s AND state='open'",
            (state, by, auth_id))


# ---------------- auth request state ----------------
FINAL = {"APPROVED", "MODIFIED", "DENIED", "WITHDRAWN"}
# Allowed status moves. Anything else is a bug (or a race) and is refused rather than silently applied.
TRANSITIONS = {
    "RECEIVED": {"TRIAGE", "ERROR", "WITHDRAWN"},
    "TRIAGE": {"AUTO_REVIEW", "NURSE_REVIEW", "MD_REVIEW", "DETERMINING", "ERROR", "WITHDRAWN"},
    "AUTO_REVIEW": {"DETERMINING", "NURSE_REVIEW", "MD_REVIEW", "ERROR"},
    "NURSE_REVIEW": {"DETERMINING", "MD_REVIEW", "NURSE_REVIEW", "ERROR", "WITHDRAWN"},
    "MD_REVIEW": {"DETERMINING", "MD_REVIEW", "ERROR", "WITHDRAWN"},
    "DETERMINING": {"NOTIFYING", "AUTO_REVIEW", "NURSE_REVIEW", "MD_REVIEW", "ERROR"},
    "NOTIFYING": {"APPROVED", "MODIFIED", "DENIED", "PENDED_INFO", "ERROR"},
    "PENDED_INFO": {"TRIAGE", "DENIED", "WITHDRAWN", "ERROR"},
    "ERROR": {"TRIAGE", "NURSE_REVIEW", "MD_REVIEW", "WITHDRAWN", "ERROR"},
}


class IllegalTransition(RuntimeError):
    pass


def transition(auth_id, to, **cols):
    """Move an auth request to `to` (and set cols) only if the move is allowed from its current status. Atomic in one UPDATE."""
    allowed_from = [s for s, nxt in TRANSITIONS.items() if to in nxt]
    sets = ["status = %(to)s"] + [f"{k} = %({k})s" for k in cols]
    for k, v in cols.items():
        if isinstance(v, (dict, list)) and k != "escalation_path":
            cols[k] = Jsonb(v)
    r = pg_one(f"UPDATE um.auth_request SET {', '.join(sets)} WHERE auth_id = %(auth_id)s AND status = ANY(%(frm)s) "
               "RETURNING status", {**cols, "to": to, "auth_id": auth_id, "frm": allowed_from})
    if not r:
        cur = (pg_one("SELECT status FROM um.auth_request WHERE auth_id=%s", (auth_id,)) or {}).get("status")
        if cur == to and not cols:
            return cur
        raise IllegalTransition(f"{auth_id}: {cur} -> {to} is not allowed")
    return r["status"]


def set_auth(auth_id, **cols):
    """Non-status columns. Status changes go through transition()."""
    if not cols:
        return
    assert "status" not in cols, "use transition() for status"
    for k, v in cols.items():
        if isinstance(v, (dict, list)) and k != "escalation_path":
            cols[k] = Jsonb(v)
    pg_exec(f"UPDATE um.auth_request SET {', '.join(f'{k} = %({k})s' for k in cols)} WHERE auth_id = %(auth_id)s",
            {**cols, "auth_id": auth_id})


def auth_row(auth_id):
    return pg_one("SELECT * FROM um.auth_request WHERE auth_id=%s", (auth_id,))


# ---------------- durable jobs ----------------
_handlers = {}
_running = {}          # auth_id -> job kind currently executing in this process
_wake = threading.Event()


def job(kind):
    """Register a job handler: fn(auth_id, **args)."""
    def deco(fn):
        _handlers[kind] = fn
        return fn
    return deco


def enqueue(auth_id, kind, delay_s=0, **args):
    r = pg_one("INSERT INTO um.job (auth_id, kind, args, run_after) VALUES (%s,%s,%s::jsonb, now() + make_interval(secs => %s)) "
               "RETURNING job_id", (auth_id, kind, dumps(args), delay_s))
    _wake.set()
    return r["job_id"]


def busy(auth_id):
    if auth_id in _running:
        return True
    return bool(pg_one("SELECT 1 AS x FROM um.job WHERE auth_id=%s AND state IN ('queued','running') AND run_after <= now() + interval '5 seconds'",
                       (auth_id,)))


def _claim_next():
    # one auth request never runs two jobs at once: skip auth requests with a running job
    return pg_one("""UPDATE um.job SET state='running', locked_at=now(), attempts=attempts+1
                     WHERE job_id = (SELECT j.job_id FROM um.job j WHERE j.state='queued' AND j.run_after <= now()
                                       AND NOT EXISTS (SELECT 1 FROM um.job r WHERE r.auth_id=j.auth_id AND r.state='running')
                                     ORDER BY j.run_after, j.job_id LIMIT 1 FOR UPDATE SKIP LOCKED)
                     RETURNING job_id, auth_id, kind, args, attempts""")


def _run_job(j, on_error):
    cid = j["auth_id"]
    _running[cid] = j["kind"]
    try:
        _handlers[j["kind"]](cid, **(jload(j["args"]) or {}))
        pg_exec("UPDATE um.job SET state='done', finished_at=now() WHERE job_id=%s", (j["job_id"],))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        pg_exec("UPDATE um.job SET state='failed', finished_at=now(), last_error=%s WHERE job_id=%s",
                (f"{type(e).__name__}: {e}"[:1000], j["job_id"]))
        on_error(cid, e)
    finally:
        _running.pop(cid, None)
        _wake.set()


def job_worker(on_error, workers=None):
    """Poll um.job; run each claimed job on its own thread (bounded). Jobs left 'running' by a dead process
    are re-queued at startup."""
    pg_exec("UPDATE um.job SET state='queued', locked_at=NULL WHERE state='running'")
    sem = threading.BoundedSemaphore(int(workers or env("JOB_WORKERS", "12")))
    while True:
        try:
            sem.acquire()
            j = _claim_next()
            if not j:
                sem.release()
                _wake.wait(1.0)
                _wake.clear()
                continue

            def go(j=j):
                try:
                    _run_job(j, on_error)
                finally:
                    sem.release()
            threading.Thread(target=go, daemon=True, name=f"job-{j['kind']}-{j['auth_id']}").start()
        except Exception as e:  # noqa: BLE001
            sem.release()
            print("job worker:", e, flush=True)
            time.sleep(2)
