"""AI usage: one row per Cortex Agent turn (tokens by type), live for every lane, priced with a configurable posture.

Two sources write the same row, keyed by the agent request id, so nothing is double counted:
- api:    the hub/gateway called the agent itself; the response carries usage + request id (written at emit time).
- trace:  managed CoCo called the agents (provider Automated lane); a poller reads
          SNOWFLAKE.LOCAL.GET_AI_OBSERVABILITY_EVENTS every POLL_S and matches each turn to a case by the order id
          in its prompt. Needs MONITOR on the agents and READ UNREDACTED AI OBSERVABILITY EVENTS TABLE.
Credits = tokens x per-token-type credit rates; approximate cost = credits x price per credit. Both come from the
pricing posture (<schema>.app_setting 'ai_pricing', editable in the app) and are recomputed on read, so a posture
change re-prices every request. Not billed figures. Managed CoCo's own model usage comes from its final response
event (recorded as agent MANAGED_COCO when the run ends). Not covered: AI Gateway triage calls.
"""
import json
import threading
import time

from db import DB, env, pg_exec, pg_one, sf_rows

SCHEMA = "um" if (env("SIDE") == "payer" or DB.upper().endswith("PAYER")) else "pa"
KEY = "auth_id" if SCHEMA == "um" else "case_id"
CASES = "auth_request" if SCHEMA == "um" else "pa_case"
LANES = ("auto", "nurse", "md") if SCHEMA == "um" else ("auto", "sup", "int")   # Automated, Supervised, Interactive
POLL_S = float(env("AI_TRACE_POLL_S", "10"))
LINGER_S = float(env("AI_TRACE_LINGER_S", "150"))        # keep polling this long after the lane ends
_P = "snow.ai.observability.agent.planning."

# Default posture: on-demand price per credit by edition (configurable: contracts usually differ), and credits per
# 1M tokens by model and token type (as observed in CORTEX_AGENT_USAGE_HISTORY.CREDITS_GRANULAR).
EDITIONS = {"Standard": 2.0, "Enterprise": 3.0, "Business Critical": 4.0}
DEFAULT_POSTURE = {
    "edition": "Enterprise", "price_per_credit": 3.0, "currency": "USD",
    "rates": {"claude-sonnet-5": {"input": 1.3, "output": 6.5, "cache_read": 0.13, "cache_write": 1.625},
              "claude-opus-5-5": {"input": 2.6, "output": 13.0, "cache_read": 0.13, "cache_write": 3.25}},
    "default_model": "claude-sonnet-5",
}
_posture = {"v": None, "at": 0}


def posture():
    if _posture["v"] is None or time.time() - _posture["at"] > 15:
        try:
            r = pg_one(f"SELECT value FROM {SCHEMA}.app_setting WHERE key = 'ai_pricing'")
            v = (r or {}).get("value")
            v = json.loads(v) if isinstance(v, str) else v
        except Exception:
            v = None
        merged = {**DEFAULT_POSTURE, **(v or {})}
        merged["rates"] = {**DEFAULT_POSTURE["rates"], **((v or {}).get("rates") or {})}
        _posture.update(v=merged, at=time.time())
    return _posture["v"]


def set_posture(p):
    cur = posture()
    new = {**cur, **{k: p[k] for k in ("edition", "price_per_credit", "currency", "rates", "default_model") if k in p}}
    price = float(new["price_per_credit"])
    if not (0 < price < 1000):
        raise ValueError("price_per_credit must be between 0 and 1000")
    new["price_per_credit"] = price
    for m, r in (new.get("rates") or {}).items():
        for t in ("input", "output", "cache_read", "cache_write"):
            if float(r.get(t, -1)) < 0:
                raise ValueError(f"rates.{m}.{t} must be >= 0")
            r[t] = float(r[t])
    pg_exec(f"""INSERT INTO {SCHEMA}.app_setting (key, value) VALUES ('ai_pricing', %s::jsonb)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""", (json.dumps(new),))
    _posture.update(v=new, at=time.time())
    return {**new, "editions": EDITIONS}


def estimate(model, tin, tout, tcr, tcw):
    p = posture()
    r = p["rates"].get(model or "") or p["rates"].get(p.get("default_model")) or DEFAULT_POSTURE["rates"]["claude-sonnet-5"]
    return round((tin * r["input"] + tout * r["output"] + tcr * r["cache_read"] + tcw * r["cache_write"]) / 1e6, 6)


def parse(usage, request_id=None):
    """Agent API usage -> {request_id, model, tin (uncached), tout, tcr, tcw, total, credits}."""
    u = dict(request_id=request_id, model=None, tin=0, tout=0, tcr=0, tcw=0)
    for t in (usage or {}).get("tokens_consumed", []) or []:
        i, o = t.get("input_tokens") or {}, t.get("output_tokens") or {}
        u["model"] = u["model"] or t.get("model_name")
        u["tcr"] += i.get("cache_read", 0) or 0
        u["tcw"] += i.get("cache_write", 0) or 0
        u["tin"] += i.get("uncached", max(0, (i.get("total", 0) or 0) - (i.get("cache_read", 0) or 0) - (i.get("cache_write", 0) or 0)))
        u["tout"] += o.get("total", 0) or 0
    u["total"] = u["tin"] + u["tout"] + u["tcr"] + u["tcw"]
    u["credits"] = estimate(u["model"], u["tin"], u["tout"], u["tcr"], u["tcw"])
    return u


def record(key, stage, agent, u, *, source="api", ms=None, started=None, ended=None):
    if not u or not u.get("request_id") or not u.get("total"):
        return
    grow = f"({SCHEMA}.ai_usage.source = 'trace' AND EXCLUDED.total_tokens > {SCHEMA}.ai_usage.total_tokens)"
    pg_exec(f"""INSERT INTO {SCHEMA}.ai_usage (request_id, {KEY}, stage, agent, model, input_tokens, output_tokens,
                  cache_read_tokens, cache_write_tokens, total_tokens, credits_est, duration_ms, source, started_at, ended_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now()),COALESCE(%s::timestamptz, now()))
                ON CONFLICT (request_id) DO UPDATE SET {KEY} = COALESCE({SCHEMA}.ai_usage.{KEY}, EXCLUDED.{KEY}),
                  stage = COALESCE({SCHEMA}.ai_usage.stage, EXCLUDED.stage),
                  -- a trace row grows while the request is still running; an api row is final as recorded
                  input_tokens = CASE WHEN {grow} THEN EXCLUDED.input_tokens ELSE {SCHEMA}.ai_usage.input_tokens END,
                  output_tokens = CASE WHEN {grow} THEN EXCLUDED.output_tokens ELSE {SCHEMA}.ai_usage.output_tokens END,
                  cache_read_tokens = CASE WHEN {grow} THEN EXCLUDED.cache_read_tokens ELSE {SCHEMA}.ai_usage.cache_read_tokens END,
                  cache_write_tokens = CASE WHEN {grow} THEN EXCLUDED.cache_write_tokens ELSE {SCHEMA}.ai_usage.cache_write_tokens END,
                  total_tokens = CASE WHEN {grow} THEN EXCLUDED.total_tokens ELSE {SCHEMA}.ai_usage.total_tokens END,
                  credits_est = CASE WHEN {grow} THEN EXCLUDED.credits_est ELSE {SCHEMA}.ai_usage.credits_est END,
                  ended_at = CASE WHEN {grow} THEN EXCLUDED.ended_at ELSE {SCHEMA}.ai_usage.ended_at END
                WHERE {SCHEMA}.ai_usage.total_tokens IS DISTINCT FROM EXCLUDED.total_tokens
                   OR {SCHEMA}.ai_usage.{KEY} IS NULL""",
            (u["request_id"], key, stage, (agent or "").split(".")[-1] or None, u.get("model"), u["tin"], u["tout"],
             u["tcr"], u["tcw"], u["total"], u["credits"], ms, source, started, ended))


# ---------------------------------------------------------------- trace poller (managed CoCo turns)
_watch, _lock, _thread = {}, threading.Lock(), None   # key -> {match, stage, t0, until}


def watch(key, match, stage, agents, alt=None):
    """Attribute observability turns whose prompt names `match` (order id) to `key`; `alt` (MRN) is used only
    when no other watched case shares it. Idempotent."""
    global _thread
    with _lock:
        w = _watch.setdefault(key, {"match": match, "alt": alt, "stage": stage, "t0": time.time() - 30, "agents": agents})
        w["until"] = None
        if not _thread or not _thread.is_alive():
            _thread = threading.Thread(target=_poll_loop, daemon=True, name="ai-trace-poller")
            _thread.start()


def unwatch(key):
    """Lane ended: keep polling LINGER_S more (trace delivery lags a few seconds)."""
    with _lock:
        if key in _watch:
            _watch[key]["until"] = time.time() + LINGER_S


def _poll_loop():
    while True:
        time.sleep(POLL_S)
        with _lock:
            now = time.time()
            for k in [k for k, w in _watch.items() if w["until"] and w["until"] < now]:
                _watch.pop(k)
            ws = dict(_watch)
        if not ws:
            return
        try:
            poll(ws)
        except Exception as e:  # observability is best effort; never break a lane
            print(f"ai_usage poll: {e}", flush=True)


def _tok(kind):
    """Sum one token type over every LLM step of the turn: planning/response steps + suggested-queries step.
    Matches CORTEX_AGENT_USAGE_HISTORY.TOKENS_GRANULAR exactly (the generic token_count.* keys repeat on parents)."""
    return (f'COALESCE(SUM(RECORD_ATTRIBUTES:"{_P}token_count.{kind}"::NUMBER), 0) + '
            f'COALESCE(SUM(RECORD_ATTRIBUTES:"snow.ai.observability.agent.suggested_queries.token_count.{kind}"::NUMBER), 0)')


def _trace_sql(agent, since):
    """One row per agent request. A request can span several traces (one per LLM round), so tokens are summed per
    trace and then per request id (the id is on each trace's root span)."""
    db, sch, name = agent.split(".")
    return f"""SELECT '{name}' AGENT, REQUEST_ID, MIN(T0)::STRING T0, MAX(T1)::STRING T1, MAX(MODEL) MODEL,
      SUM(TIN) TIN, SUM(TOUT) TOUT, SUM(TCR) TCR, SUM(TCW) TCW, MAX(MSG) MSG
    FROM (SELECT TRACE:trace_id::STRING TRACE_ID,
            MAX(RECORD_ATTRIBUTES:"snow.ai.observability.agent.request_id")::STRING REQUEST_ID,
            MIN(START_TIMESTAMP) T0, MAX(TIMESTAMP) T1, MAX(RECORD_ATTRIBUTES:"{_P}model")::STRING MODEL,
            {_tok("input")} TIN, {_tok("output")} TOUT, {_tok("cache_read_input")} TCR, {_tok("cache_write_input")} TCW,
            LEFT(MAX(RECORD_ATTRIBUTES:"snow.ai.observability.agent.messages")::STRING, 2000) MSG
          FROM TABLE(SNOWFLAKE.LOCAL.GET_AI_OBSERVABILITY_EVENTS('{db}', '{sch}', '{name}', 'CORTEX AGENT'))
          WHERE TIMESTAMP > TO_TIMESTAMP_LTZ({int(since)}) GROUP BY 1)
    WHERE REQUEST_ID IS NOT NULL GROUP BY 2"""


def _match(msg, ws):
    hits = [k for k, w in ws.items() if w["match"] and w["match"] in msg]
    if hits:
        return hits[0]
    alts = [k for k, w in ws.items() if w.get("alt") and w["alt"] in msg]
    return alts[0] if len(alts) == 1 else None   # an MRN shared by two watched cases is ambiguous: skip


def poll(ws):
    since = min(w["t0"] for w in ws.values())
    agents = sorted({a for w in ws.values() for a in w["agents"]})
    for r in sf_rows(" UNION ALL ".join(_trace_sql(a, since) for a in agents)):
        key = _match(r["MSG"] or "", ws)
        if not key:
            continue
        # planning input tokens include the cached part; split it out so types don't overlap
        tcr, tcw = int(r["TCR"]), int(r["TCW"])
        tin = max(0, int(r["TIN"]) - tcr - tcw)
        u = dict(request_id=r["REQUEST_ID"], model=r["MODEL"], tin=tin, tout=int(r["TOUT"]), tcr=tcr, tcw=tcw)
        u["total"] = tin + u["tout"] + tcr + tcw
        u["credits"] = estimate(u["model"], tin, u["tout"], tcr, tcw)
        record(key, ws[key]["stage"], r["AGENT"], u, source="trace", started=r["T0"], ended=r["T1"])


# ---------------------------------------------------------------- reads (metrics), priced at read time
_SUMS = """COUNT(*) calls, COALESCE(SUM(total_tokens),0) tokens, COALESCE(SUM(input_tokens),0) tin,
  COALESCE(SUM(output_tokens),0) tout, COALESCE(SUM(cache_read_tokens),0) tcr, COALESCE(SUM(cache_write_tokens),0) tcw,
  MAX(ended_at) last_at, BOOL_OR(ended_at > now() - interval '60 seconds') live"""


def _rollup(rows):
    """Rows grouped by model (plus caller keys) -> one shaped total, credits priced per model."""
    t = dict(calls=0, tokens=0, tin=0, tout=0, tcr=0, tcw=0, credits=0.0, last_at=None, live=False)
    for r in rows:
        for k in ("calls", "tokens", "tin", "tout", "tcr", "tcw"):
            t[k] += int(r[k] or 0)
        t["credits"] += estimate(r["model"], int(r["tin"] or 0), int(r["tout"] or 0), int(r["tcr"] or 0), int(r["tcw"] or 0))
        t["last_at"] = max([x for x in (t["last_at"], r["last_at"]) if x], default=None)
        t["live"] = t["live"] or bool(r["live"])
    p = posture()
    return {"calls": t["calls"], "tokens": t["tokens"], "input": t["tin"], "output": t["tout"], "cache_read": t["tcr"],
            "cache_write": t["tcw"], "cached_pct": round(100 * t["tcr"] / t["tokens"]) if t["tokens"] else 0,
            "credits": round(t["credits"], 4), "cost": round(t["credits"] * p["price_per_credit"], 2),
            "live": t["live"], "last_at": t["last_at"].isoformat() if t["last_at"] else None}


def _pricing():
    p = posture()
    return {"edition": p["edition"], "price_per_credit": p["price_per_credit"], "currency": p["currency"]}


def for_key(key):
    rows = pg_exec(f"SELECT stage, agent, model, {_SUMS} FROM {SCHEMA}.ai_usage WHERE {KEY} = %s GROUP BY 1, 2, 3",
                   (key,), fetch=True)
    by = {}
    for r in rows:
        by.setdefault((r["stage"], r["agent"]), []).append(r)
    return {**_rollup(rows), "pricing": _pricing(),
            "by_agent": [{"stage": s, "agent": a, **_rollup(rs)} for (s, a), rs in sorted(by.items(), key=lambda x: (x[0][0] or "", x[0][1] or ""))]}


def overview():
    today = pg_exec(f"SELECT model, {_SUMS}, COUNT(DISTINCT {KEY}) n FROM {SCHEMA}.ai_usage "
                    "WHERE started_at >= date_trunc('day', now()) GROUP BY 1", fetch=True)
    t = _rollup(today)
    n = pg_one(f"SELECT COUNT(DISTINCT {KEY}) n FROM {SCHEMA}.ai_usage WHERE started_at >= date_trunc('day', now())")["n"]
    t.update(requests=n, per_request=round(t["credits"] / n, 4) if n else 0, cost_per_request=round(t["cost"] / n, 2) if n else 0)
    # By the request's lane (triage, release-gate and agent calls all count toward the lane the request is in),
    # always listing the three review lanes so an idle lane shows as zero rather than disappearing.
    rows = pg_exec(f"""SELECT c.lane, model, {_SUMS} FROM {SCHEMA}.ai_usage
                       JOIN (SELECT {KEY}, lane FROM {SCHEMA}.{CASES}) c USING ({KEY}) GROUP BY 1, 2""", fetch=True)
    reqs = {r["lane"]: r["n"] for r in pg_exec(f"""SELECT c.lane, COUNT(DISTINCT {KEY}) n FROM {SCHEMA}.ai_usage
                                                JOIN (SELECT {KEY}, lane FROM {SCHEMA}.{CASES}) c USING ({KEY}) GROUP BY 1""", fetch=True)}
    by = {lane: [] for lane in LANES}
    for r in rows:
        by.setdefault(r["lane"], []).append(r)
    split = {}   # lane -> agent -> rows (where each route's spend goes)
    for r in pg_exec(f"""SELECT c.lane, agent, model, {_SUMS} FROM {SCHEMA}.ai_usage
                         JOIN (SELECT {KEY}, lane FROM {SCHEMA}.{CASES}) c USING ({KEY}) GROUP BY 1, 2, 3""", fetch=True):
        split.setdefault(r["lane"], {}).setdefault(r["agent"], []).append(r)
    lanes = []
    for s, rs in by.items():
        x, k = _rollup(rs), reqs.get(s, 0)
        lanes.append({"stage": s, "requests": k, **x, "avg_tokens": round(x["tokens"] / k) if k else 0,
                      "avg_credits": round(x["credits"] / k, 4) if k else 0, "avg_cost": round(x["cost"] / k, 2) if k else 0,
                      "by_agent": sorted(({"agent": a, **_rollup(ar)} for a, ar in split.get(s, {}).items()),
                                         key=lambda a: -a["cost"])})
    return {"today": t, "lanes": lanes, "pricing": _pricing()}
