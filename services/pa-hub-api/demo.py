"""Demo mode: synthetic orders flow through routing -> lanes -> release -> payer, live.

Each arrival clones a seeded template into a new DEMO-#### order (WORKFLOW.CLONE_DEMO_ORDER) and submits it.
Templates cover every path. Human steps can be auto-actioned by a clearly labelled demo persona (actor 'demo-bot')
after a delay. The persona is off by default; the presenter turns it on in the Admin menu. Stop leaves state; Reset clears it.
DEMO_REPLAY=1 replays recorded event traces from demo/traces/*.json with no LLM cost.
"""
import json
import pathlib
import random
import threading
import time

import controller
import lane_int
import steps
from db import DB, emit, env, pg_exec, pg_one, sf_rows

# (template order, expected path) - keep in sync with provider/sql/43_vbc_scenarios.sql
SCRIPT = [
    ("ORD-95002", "clean -> Automated"),
    ("ORD-90001", "gaps -> Supervised with one refine"),
    ("ORD-95105", "grey zone -> Automated stall -> Supervised (coordinator files nursing intake) -> approved"),
    ("ORD-90003", "hard fail -> Fix before submit"),
    ("ORD-95106", "no PA required"),
    ("ORD-95102", "clean -> Automated -> payer nurse RFI -> answered in Supervised -> approved"),
    ("ORD-90002", "required documents missing -> Interactive"),
]   # ORD-95103 (frequency-limit hard fail) dropped: one Fix-before-submit scenario (ORD-90003) is enough
# No lane pins: every template reaches its lane through triage on its seeded chart data (keep the data in
# provider/sql/43_vbc_scenarios.sql consistent with the labels above; reset clears anything a person attached).
# Scenario 8: the reports the payer requires arrive from the outside lab during the Interactive session.
# (relative path, item it satisfies, answer) - files are generate_chart_docs.py HELD; q1/q2 cite them too.
SIGNOFFS = {}        # case_id -> Interactive sign-offs the persona has made
MAX_SIGNOFFS = 2
HELD_DOCS = {"ORD-90002": [
    ("LH-0048214/2026-09-03_surgical_pathology.pdf", [("q1", "Adenocarcinoma NSCLC, clinical stage IIIB (cT3 N2 M0), unresectable per tumor board 2026-09-08; "
                                                           "EGFR not detected, ALK not detected (IHC D5F3)"), ("q3", "Surgical pathology report")]),
    ("LH-0048214/2026-09-05_pdl1_22c3_report.pdf", [("q2", "65"), ("q4", "PD-L1 22C3 report")]),
]}
TRACES = pathlib.Path(__file__).parent / "demo" / "traces"

S = {"running": False, "interval_s": int(env("DEMO_INTERVAL_S", "10")), "speed": 1.0,
     "persona": env("DEMO_PERSONA", "0") == "1",   # off by default: the presenter opts in from the Admin menu
     "replay": env("DEMO_REPLAY", "0") == "1", "mode": None, "batch": None, "launched": 0, "next_at": None, "log": []}
_lock = threading.Lock()


def _log(msg):
    S["log"] = (S["log"] + [f"{time.strftime('%H:%M:%S')} {msg}"])[-50:]
    print("demo:", msg, flush=True)


def status():
    inflight = pg_one("SELECT count(*) AS n FROM pa.pa_case WHERE demo_batch IS NOT NULL AND status NOT IN "
                      "('SUBMITTED','PENDED','APPROVED','DENIED','CANCELLED','NO_PA_REQUIRED','NEEDS_FIX','ERROR')")
    return {**{k: v for k, v in S.items() if k != "log"}, "in_flight": (inflight or {}).get("n", 0), "log": S["log"][-12:]}


def start(interval_s=None, speed=None, persona=None):
    with _lock:
        if interval_s:
            S["interval_s"] = max(10, min(60, int(interval_s)))
        if speed:
            S["speed"] = 2.0 if float(speed) >= 2 else 1.0
        if persona is not None:
            S["persona"] = bool(persona)
        if S["running"]:
            return status()
        S.update(running=True, run=S.get("run", 0) + 1, mode="stream", batch=time.strftime("demo-%Y%m%d-%H%M%S"))
        run = S["run"]
    threading.Thread(target=_arrivals, args=(run,), daemon=True).start()
    threading.Thread(target=_persona, daemon=True).start()
    _log(f"started batch {S['batch']} every {S['interval_s']}s x{S['speed']} persona={'on' if S['persona'] else 'off'}")
    return status()


def burst(persona=None):
    """Quick burst: launch every SCRIPT template once, all at the same time, then stop. Persona still finishes them."""
    with _lock:
        if persona is not None:
            S["persona"] = bool(persona)
        if S["running"]:
            return status()
        S.update(running=True, run=S.get("run", 0) + 1, mode="burst", batch=time.strftime("demo-%Y%m%d-%H%M%S"))
        run = S["run"]
    threading.Thread(target=_burst, args=(run,), daemon=True).start()
    threading.Thread(target=_persona, daemon=True).start()
    _log(f"burst {S['batch']}: {len(SCRIPT)} templates, one each, persona={'on' if S['persona'] else 'off'}")
    return status()


def _burst(run):
    # all templates at once: reserve the order ids up front so parallel launches don't collide
    # one set-based clone for all templates (parallel single clones serialize on the same tables), then intake in parallel.
    # The workers start first and open their Snowflake connections (~2 s each) while the clone runs.
    go, deferred, ids = threading.Event(), [], {}   # deferred: request records, written in one call afterwards
    def one(i, template, label):
        try:
            sf_rows("SELECT 1")           # warm this thread's connection during the clone
        except Exception:
            pass
        go.wait()
        if "n0" not in ids:
            return
        try:
            launch_one(template, label, f"DEMO-{ids['n0'] + i:04d}", cloned=True, deferred=deferred)
        except Exception as e:
            _log(f"launch failed ({template}): {e}")
    t0 = time.time()
    ts = [threading.Thread(target=one, args=(i, t, l), daemon=True) for i, (t, l) in enumerate(SCRIPT)]
    for t in ts:
        t.start()
    try:
        n0 = _next_n()
        r = sf_rows(f"CALL {DB}.WORKFLOW.CLONE_DEMO_ORDERS(PARSE_JSON(%s))",
                    [json.dumps([[t, f"DEMO-{n0 + i:04d}"] for i, (t, _) in enumerate(SCRIPT)])])
        res = json.loads(list(r[0].values())[0]) if r else {}
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "clone failed")
        ids["n0"] = n0
    except Exception as e:
        _log(f"burst failed: {e}")
    go.set()
    for t in ts:
        t.join()
    if "n0" not in ids:
        S.update(running=False, mode=None)
        return
    _log(f"burst: {len(deferred)} cases open in {time.time() - t0:.1f}s")
    try:
        import intake
        intake.record_deferred(deferred)
    except Exception as e:
        _log(f"burst: recording PA requests failed: {e}")
    if S.get("run") == run:
        S.update(running=False, mode=None)
        _log(f"burst done: {S['launched']} launched; persona keeps acting on in-flight cases")


def stop():
    S["running"] = False
    S["mode"] = None
    S["next_at"] = None
    _log("stopped (state kept; use Reset to clear)")
    return status()


def configure(interval_s=None, speed=None, persona=None):
    if interval_s:
        S["interval_s"] = max(10, min(60, int(interval_s)))
    if speed:
        S["speed"] = 2.0 if float(speed) >= 2 else 1.0
    if persona is not None:
        S["persona"] = bool(persona)
    return status()


def _next_id():
    return f"DEMO-{_next_n():04d}"


def _next_n():
    r = sf_rows(f"SELECT COALESCE(MAX(TRY_TO_NUMBER(SUBSTR(ORDER_ID, 6))), 0) + 1 AS N "
                f"FROM {DB}.CLINICAL.ORDER_REQUEST WHERE ORDER_ID LIKE 'DEMO-%%'")
    return int(r[0]["N"])


def launch_one(template, label, new=None, cloned=False, deferred=None):
    new = new or _next_id()
    if not cloned:
        sf_rows(f"CALL {DB}.WORKFLOW.CLONE_DEMO_ORDER(%s, %s)", [template, new])
    if S["replay"]:
        return _replay(template, new, label)
    # same door as real traffic: the mock EHR posts the FHIR PA request to intake
    import ehr_mock
    import intake
    r = intake.receive(ehr_mock.request_bundle(new), source="urn:ehr:mock:demo", demo_batch=S["batch"], actor="demo-intake",
                       defer_ingest=deferred)
    with _lock:   # burst launches run in parallel
        S["launched"] += 1
    _log(f"{new} (from {template}): {label} -> {r['case_id']}")
    return r


def _arrivals(run):
    # only the loop from the latest Start may launch: a quick Stop/Start must not leave two loops racing
    alive = lambda: S["running"] and S.get("run") == run
    while alive():
        # first case goes out the moment Start is pressed; the next ones keep a fixed cadence from each launch's start,
        # so a slow launch does not push the schedule back
        t0 = time.time()
        # DEMO-000N runs scenario ((N-1) mod 7)+1, cycling 1..7 with no back-to-back repeats. The position comes from the
        # orders already in Snowflake, so Stop/Start, a restart or a redeploy continue the cycle; Reset starts it at 1.
        try:
            n = _next_n()
        except Exception as e:
            _log(f"launch failed: {e}")
            n = None
        if n is not None:
            template, label = SCRIPT[(n - 1) % len(SCRIPT)]
            try:
                launch_one(template, label, f"DEMO-{n:04d}")
            except Exception as e:
                _log(f"launch failed: {e}")
        wait = S["interval_s"] / S["speed"]
        S["next_at"] = t0 + wait
        while alive() and time.time() < S["next_at"]:
            time.sleep(0.5)


# ---------------- demo persona ----------------
def _delay():
    return (8 + random.random() * 6) / S["speed"]


def _persona():
    """Acts on open tasks for demo cases. One refine on the first approve of each 'gaps' case."""
    if S.get("persona_alive"):   # one persona loop at a time (burst and Start both spawn one)
        return
    S["persona_alive"] = True
    try:
        _persona_loop()
    finally:
        S["persona_alive"] = False


def _demo_inflight():
    return (status().get("in_flight") or 0) > 0


def _persona_loop():
    seen = {}
    # keep going after arrivals stop while demo cases are still in flight: their human tasks may not exist yet
    while S["running"] or _open_demo_tasks() or _demo_inflight():
        if not S["persona"]:
            time.sleep(2)
            continue
        for t in _open_demo_tasks():
            key = (t["case_id"], t["kind"], t["task_id"])
            if key not in seen:
                seen[key] = time.time() + _delay()
                continue
            if time.time() < seen[key] or controller.busy(t["case_id"]):
                continue
            if t["kind"] == "takeover" and lane_int.human_active(t["case_id"]):
                seen[key] = time.time() + 30   # a person is working this case; check again later
                continue
            seen[key] = float("inf")
            try:
                _act(t)
            except Exception as e:
                _log(f"persona {t['case_id']} {t['kind']}: {e}")
        time.sleep(1)


def _open_demo_tasks():
    return pg_exec("""SELECT t.task_id, t.case_id, t.kind, t.detail, c.order_id, c.sendback_count, c.lane
                      FROM pa.pa_task t JOIN pa.pa_case c USING (case_id)
                      WHERE t.state='open' AND c.demo_batch IS NOT NULL ORDER BY t.created_at""", fetch=True)


MAX_REFINES = 2   # persona refines at most this often when the release gate still has blockers


def _blockers(cid):
    import review_view
    return (review_view.build(cid).get("gate") or {}).get("blockers") or []


def _act(t):
    cid, kind = t["case_id"], t["kind"]
    if kind == "approve":
        # 'gaps' template: refine once, then approve; grey-zone template: hand off to Interactive
        src = _source_template(t["order_id"])
        first_echo = src == "ORD-95105" and (t["sendback_count"] or 0) == 0   # files the nursing intake first
        held = [] if first_echo else _blockers(cid)
        if held and (t["sendback_count"] or 0) >= MAX_REFINES:
            _log(f"{cid}: release gate still blocked ({', '.join(b['label'] for b in held)}) after "
                 f"{t['sendback_count']} refines; left open for a person")
            return
        if src == "ORD-95105" and (t["sendback_count"] or 0) == 0:
            ctx = steps.CaseContext.load(cid)
            sf_rows(f"CALL {DB}.WORKFLOW.FILE_DEMO_NOTE(%s, %s)", [t["order_id"], "N-H0105"])
            emit(cid, "sup", "answer", "step", "demo-bot",
                 summary="Coordinator filed the pre-op nursing intake (N-H0105): new exertional dyspnea, ankle edema, suspected valvular disease",
                 citations=["N-H0105"], names=ctx.names())
            lane_int.record_answer(ctx, "q2", "true", "N-H0105", "demo-bot")
            controller.review(cid, "refine", "demo-bot", "Symptom answer now cites the nursing intake N-H0105; re-check")
            _log(f"{cid}: demo-bot filed the nursing intake, answered q2 from it and asked for a refine")
        elif held or (src == "ORD-90001" and (t["sendback_count"] or 0) == 0):
            items = "; ".join(f"{b['label']}: {', '.join(map(str, b['items']))}" for b in held)
            controller.review(cid, "refine", "demo-bot", f"Close the open items ({items})" if held
                              else "Re-check the PT documentation and neuro deficit wording")
            _log(f"{cid}: demo-bot asked for a refine" + (f" ({items})" if held else ""))
        else:
            controller.review(cid, "approve", "demo-bot", "Reviewed: criteria cited, approve")
            _log(f"{cid}: demo-bot approved")
    elif kind == "cosign":
        controller.cosign(cid, "cosign", "demo-bot", "Claims match the chart")
        _log(f"{cid}: demo-bot co-signed")
    elif kind == "takeover":
        ctx = steps.CaseContext.load(cid)
        rounds = SIGNOFFS.get(cid, 0)
        if rounds >= MAX_SIGNOFFS:   # a real coordinator would dig in here; the persona doesn't keep retrying
            _log(f"{cid}: release gate still blocked after {rounds} sign-offs; left open for a person")
            return
        docs = HELD_DOCS.get(_source_template(t["order_id"]))
        if docs and rounds == 0:
            lane_int.chat(ctx, "What is still missing before this can go to the payer?", actor="demo-bot")
            for path, answers in docs:
                sf_rows(f"CALL {DB}.WORKFLOW.ATTACH_DEMO_DOCUMENT(%s, %s)", [t["order_id"], path])
                emit(cid, "int", "answer", "step", "demo-bot", summary=f"Outside lab sent {path.split('/')[-1]}; attached to the order",
                     citations=[path], names=ctx.names())
                for item, answer in answers:
                    lane_int.record_answer(ctx, item, answer, path, "demo-bot")
            _log(f"{cid}: demo-bot attached {len(docs)} outside reports and answered from them")
        elif rounds:
            lane_int.chat(ctx, "The release check sent this back. What exactly is still unsupported?", actor="demo-bot")
        else:
            lane_int.chat(ctx, "Which open item still needs a chart source? Name the note.", actor="demo-bot")
        SIGNOFFS[cid] = rounds + 1
        r = lane_int.sign_off(steps.CaseContext.load(cid), "demo-bot")
        _log(f"{cid}: demo-bot signed off -> {'released' if r['released'] else 'blocked'}")
    elif kind == "fix":
        from db import close_task
        close_task(cid, "fix", "demo-bot")
        emit(cid, "route", "fix", "review", "demo-bot", summary="Fix-before-submit acknowledged (demo): routed to coordinator worklist")
        _log(f"{cid}: demo-bot acknowledged fix-before-submit")


def _source_template(order_id):
    """DEMO orders carry no back-pointer; match on CPT + policy to the script template."""
    r = sf_rows(f"""SELECT t.ORDER_ID FROM {DB}.CLINICAL.ORDER_REQUEST d JOIN {DB}.CLINICAL.ORDER_REQUEST t
                      ON t.CPT = d.CPT AND t.MRN = d.MRN AND t.ORDER_ID NOT LIKE 'DEMO-%%'
                    WHERE d.ORDER_ID = %s LIMIT 1""", [order_id])
    return r[0]["ORDER_ID"] if r else None


# ---------------- replay (no LLM cost) ----------------
def _replay(template, new, label):
    """Insert a case and re-emit a recorded trace with its original pacing (scaled by speed)."""
    f = TRACES / f"{template}.json"
    if not f.exists():
        _log(f"no trace for {template}; skipping (record one with demo.record('<case_id>'))")
        return {"case_id": None}
    trace = json.loads(f.read_text())
    case_id = f"PA-REPLAY-{new[5:]}"
    c = trace["case"]
    pg_exec("""INSERT INTO pa.pa_case (case_id, order_id, mrn, patient_name, member_id, cpt, service, policy_id, clinician,
                                       urgent, status, orchestrator, demo_batch, lane, escalation_path)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'DECIDING','replay',%s,%s,%s) ON CONFLICT DO NOTHING""",
            (case_id, new, c["mrn"], c["patient_name"], c["member_id"], c["cpt"], c["service"], c["policy_id"],
             c.get("clinician"), c.get("urgent", False), S["batch"], c.get("lane"), c.get("escalation_path") or []))

    def play():
        prev = None
        for e in trace["events"]:
            gap = 0 if prev is None else max(0.2, min(8.0, e["dt"] - prev))
            prev = e["dt"]
            time.sleep(gap / S["speed"])
            emit(case_id, e["stage"], e["node"], e["kind"], e["actor"], summary=e.get("summary"), why=e.get("why"),
                 via_edge=e.get("via_edge"), agent_fqn=e.get("agent_fqn"), tool=e.get("tool"),
                 duration_ms=e.get("duration_ms"), citations=e.get("citations"), tokens=e.get("tokens"),
                 credits_est=e.get("credits_est"))
            if e.get("status"):
                pg_exec("UPDATE pa.pa_case SET status=%s WHERE case_id=%s", (e["status"], case_id))
        pg_exec("UPDATE pa.pa_case SET status=%s, readiness=%s WHERE case_id=%s",
                (c["final_status"], c.get("readiness"), case_id))
    threading.Thread(target=play, daemon=True).start()
    S["launched"] += 1
    _log(f"{new} (replay of {template}): {label} -> {case_id}")
    return {"case_id": case_id}


def record(case_id):
    """Save a finished live case as a replay trace for its template order."""
    c = pg_one("SELECT * FROM pa.pa_case WHERE case_id=%s", (case_id,))
    ev = pg_exec("SELECT ts, stage, node, kind, actor, via_edge, agent_fqn, tool, duration_ms, summary, why, citations, "
                 "tokens, credits_est FROM pa.pa_event WHERE case_id=%s ORDER BY seq", (case_id,), fetch=True)
    t0 = ev[0]["ts"]
    template = _source_template(c["order_id"]) if c["order_id"].startswith("DEMO-") else c["order_id"]
    TRACES.mkdir(parents=True, exist_ok=True)
    out = {"template": template,
           "case": {k: c[k] for k in ("mrn", "patient_name", "member_id", "cpt", "service", "policy_id", "clinician",
                                      "urgent", "lane", "escalation_path", "readiness")} | {"final_status": c["status"]},
           "events": [{**{k: (float(v) if k == "credits_est" and v is not None else v) for k, v in e.items() if k != "ts"},
                       "dt": (e["ts"] - t0).total_seconds()} for e in ev]}
    (TRACES / f"{template}.json").write_text(json.dumps(out, default=str, indent=1))
    return str(TRACES / f"{template}.json")
