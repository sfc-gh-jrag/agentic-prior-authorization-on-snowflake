"""Unit tests for the controller plumbing. No LLM calls; Snowflake writes are stubbed.
Postgres tests run only against a database whose name ends in _test (they truncate pa.*), e.g.:

    cd services/pa-hub-api && PG_HOST=localhost PG_PORT=55432 PG_USER=postgres PG_PASSWORD=dev PG_SSLMODE=disable \
        PG_DB=pa_test python -m pytest -q test_controller.py
"""
import os
import threading

import pytest

os.environ.setdefault("SNOW_CONNECTION", "unused")
import db  # noqa: E402

PG = all(os.environ.get(k) for k in ("PG_HOST", "PG_USER", "PG_PASSWORD")) and os.environ.get("PG_DB", "").endswith("_test")


@pytest.fixture(autouse=True)
def no_snowflake(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "sf_rows", lambda sql, params=None: calls.append((sql, params)) or [])
    return calls


# ---------------- pure helpers ----------------
def test_mask_removes_mrn_member_and_name():
    t = db.mask("Maria Lopez (MRN LH-0048213, member UHC-1234567) has 11 weeks LBP", names=("Maria Lopez",))
    assert "LH-0048213" not in t and "UHC-1234567" not in t and "Maria" not in t and "Lopez" not in t
    assert "11 weeks LBP" in t


def test_extract_json_fenced_and_trailing_text():
    import agents
    assert agents.extract_json('Here:\n```json\n{"a": 1, "b": [2]}\n```\nDone.') == {"a": 1, "b": [2]}
    assert agents.extract_json('{"x": {"y": 2}} trailing') == {"x": {"y": 2}}
    assert agents.extract_json("no json here") == {}
    assert agents.extract_json("```json\n{broken\n```") == {}


def test_usage_tokens_and_credits():
    import agents
    u = {"tokens_consumed": [{"input_tokens": {"total": 1000}, "output_tokens": {"total": 200}},
                             {"input_tokens": {"total": 50}, "output_tokens": {"total": 5}}]}
    assert agents.usage_tokens(u) == 1255
    assert agents.credits(1_000_000) == pytest.approx(agents.CREDITS_PER_MTOK)


def test_ready_requires_nonblocking_and_threshold():
    import steps
    assert steps.ready({"readiness": 0.9, "blocking": False})
    assert not steps.ready({"readiness": 0.9, "blocking": True})
    assert not steps.ready({"readiness": 0.8, "blocking": False})
    assert not steps.ready({})


def test_release_human_policy():
    import release
    assert release.HUMAN_POLICY["auto"] == set()
    assert release.HUMAN_POLICY["sup"] == {"approve", "cosign"}
    assert release.HUMAN_POLICY["int"] == {"signoff"}


def test_coco_tool_label_maps_agent_fqn():
    import agents
    import lane_auto
    name, fqn = lane_auto._tool_label({"name": "snowflake_sql_execute",
                                       "input": {"sql": f"SELECT SNOWFLAKE.CORTEX.DATA_AGENT_RUN('{agents.CRITIC}', ...)"}})
    assert name == "snowflake_sql_execute" and fqn == agents.CRITIC
    assert lane_auto._tool_label({"name": "skill", "input": {"command": "pa-automated-packet"}}) == ("skill", None)


# ---------------- Postgres-backed ----------------
pg = pytest.mark.skipif(not PG, reason="PG_* not set")


def _case(cid):
    db.pg_exec("DELETE FROM pa.pa_case WHERE case_id=%s", (cid,))
    db.pg_exec("INSERT INTO pa.pa_case (case_id, order_id, mrn, patient_name, member_id, cpt, service) "
               "VALUES (%s,'ORD-T','LH-0000001','Test Patient','M1','93306','Echo')", (cid,))


@pg
def test_event_seq_is_gapless_under_concurrency():
    _case("T-SEQ")
    ts = [threading.Thread(target=db.emit, args=("T-SEQ", "auto", f"n{i}", "step", "x")) for i in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    seqs = [r["seq"] for r in db.pg_exec("SELECT seq FROM pa.pa_event WHERE case_id='T-SEQ' ORDER BY seq", fetch=True)]
    assert seqs == list(range(1, 21))


@pg
def test_event_masks_phi_and_hashes_payload(no_snowflake):
    _case("T-PHI")
    db.emit("T-PHI", "sup", "evidence", "step", "agent", summary="Test Patient LH-0000001 note N-1",
            payload={"secret": "full text"}, names=("Test Patient",))
    e = db.pg_one("SELECT summary, payload_hash FROM pa.pa_event WHERE case_id='T-PHI'")
    assert "LH-0000001" not in e["summary"] and "Test" not in e["summary"] and "N-1" in e["summary"]
    assert e["payload_hash"] and len(e["payload_hash"]) == 64   # full SHA-256 (audit ledger)
    assert any("PA_EVENT_PAYLOAD" in sql for sql, _ in no_snowflake)   # full payload went to Snowflake only


@pg
def test_open_task_is_idempotent_and_closes():
    _case("T-TASK")
    a = db.open_task("T-TASK", "approve", "coordinator", {"v": 1})
    b = db.open_task("T-TASK", "approve", "coordinator", {"v": 2})
    assert a["task_id"] == b["task_id"]
    db.close_task("T-TASK", "approve", "me")
    db.open_task("T-TASK", "approve", "coordinator")
    rows = db.pg_exec("SELECT state FROM pa.pa_task WHERE case_id='T-TASK' ORDER BY task_id", fetch=True)
    assert [r["state"] for r in rows] == ["done", "open"]


@pg
def test_case_context_roundtrip():
    import steps
    _case("T-CTX")
    c = steps.CaseContext(case_id="T-CTX", order_id="ORD-T", mrn="LH-0000001", criteria=[{"id": "C1"}],
                          attempts=[{"lane": "auto", "outcome": "stalled"}])
    c.save()
    d = steps.CaseContext.load("T-CTX")
    assert d.criteria == [{"id": "C1"}] and d.attempts[0]["outcome"] == "stalled"


@pg
def test_reset_demo_clears_everything():
    _case("T-RST")
    db.emit("T-RST", "auto", "x", "step", "x")
    db.open_task("T-RST", "fix", "coordinator")
    db.pg_exec("SELECT pa.reset_demo()")
    n = db.pg_one("SELECT (SELECT count(*) FROM pa.pa_case) + (SELECT count(*) FROM pa.pa_event) "
                  "+ (SELECT count(*) FROM pa.pa_task) AS n")
    assert n["n"] == 0


@pg
def test_metrics_from_events():
    import metrics
    _case("T-MET")
    db.emit("T-MET", "sup", "evidence", "step", "PA_EVIDENCE_AGENT", agent_fqn="X.AI.PA_EVIDENCE_AGENT",
            duration_ms=1200, tokens=5000, credits_est=0.011)
    db.emit("T-MET", "sup", "review", "review", "coordinator")
    db.emit("T-MET", "submit", "outbox", "step", "release-gate")
    m = metrics.case("T-MET")
    assert m["technical"]["agent_calls"] == 1 and m["technical"]["tokens"] == 5000
    assert m["business"]["human_touches"] == 1 and m["business"]["staff_minutes"] == metrics.MIN_PER_TOUCH["review"]
    assert m["business"]["time_to_submit_s"] is not None


@pg
def test_release_refuses_already_released(monkeypatch):
    import release
    import steps
    _case("T-REL")
    db.pg_exec("INSERT INTO pa.pa_outbox (case_id, kind, payload) VALUES ('T-REL','pas_submit','{}'::jsonb)")
    called = []
    monkeypatch.setattr(steps, "critic", lambda *a, **k: called.append(1) or {})
    r = release.release(steps.CaseContext(case_id="T-REL", order_id="ORD-T"), lane="auto")
    assert not r["released"] and r["reason"][0]["id"] == "already_released" and not called


def test_stalled_coco_never_writes_answers(monkeypatch, no_snowflake):
    import lane_auto
    import steps
    final = '{"status":"stalled","answers":[{"question_id":"q2","answer":"x","citation":"N-1"}],"escalation_reason":"r"}'
    stream = [{"event": "response.text", "text": final}]
    monkeypatch.setattr(lane_auto.A, "coding_agent_stream", lambda body: iter(stream))
    monkeypatch.setattr(lane_auto, "emit", lambda *a, **k: None)
    monkeypatch.setattr(lane_auto, "set_case", lambda *a, **k: None)
    ctx = steps.CaseContext(case_id="T-CO", order_id="ORD-T")
    out, reason = lane_auto.run(ctx, {"items": [{"item_id": "q2", "answered": False, "cited": False, "required": True}]})
    assert out == "stalled" and reason == "r"
    assert not any("ANSWER_OVERLAY" in sql for sql, _ in no_snowflake)
    assert ctx.answers[0]["id"] == "q2"          # still carried as context for the next lane
