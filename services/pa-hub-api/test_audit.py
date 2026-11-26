"""Audit chain: emit() links events by SHA-256; audit.verify() catches edits, deletions, reordering and drift
between the hub log and the ledger. Snowflake is replaced by an in-memory ledger. Postgres tests need PG_DB=*_test."""
import hashlib
import json
import os
import pathlib
import re

import pytest

os.environ.setdefault("SNOW_CONNECTION", "unused")
import db  # noqa: E402

PG = all(os.environ.get(k) for k in ("PG_HOST", "PG_USER", "PG_PASSWORD")) and os.environ.get("PG_DB", "").endswith("_test")
pg = pytest.mark.skipif(not PG, reason="PG_* not set")
LEDGER = []


def fake_sf(sql, params=None):
    if "AUDIT.EVENT_LEDGER" in sql and sql.lstrip().startswith("INSERT"):
        case, seq, ts, eh, prev, rec, ph, body = params
        LEDGER.append({"CASE_ID": case, "SEQ": seq, "TS": ts, "EVENT_HASH": eh, "PREV_HASH": prev, "RECORD": rec,
                       "PAYLOAD_HASH": ph, "PAYLOAD_JSON": body})
        return []
    if "AUDIT.EVENT_LEDGER" in sql:
        rows = [r for r in LEDGER if r["CASE_ID"] == params[0] and (len(params) < 2 or r["SEQ"] == params[1])]
        return sorted(rows, key=lambda r: r["SEQ"])
    return []


@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    import audit
    LEDGER.clear()
    monkeypatch.setattr(db, "sf_rows", fake_sf)
    monkeypatch.setattr(audit, "sf_rows", fake_sf)
    if PG:
        db.pg_exec(pathlib.Path(__file__).resolve().parents[2].joinpath("provider/pg/schema.sql").read_text())
    return LEDGER


def _case(cid):
    db.pg_exec("DELETE FROM pa.pa_case WHERE case_id=%s", (cid,))
    db.pg_exec("INSERT INTO pa.pa_case (case_id, order_id, mrn, patient_name, member_id, cpt, service) "
               "VALUES (%s,'ORD-T','LH-0000001','Test Patient','M1','93306','Echo')", (cid,))


def _three(cid):
    _case(cid)
    db.emit(cid, "decide", "triage", "decision", "triage", summary="Lane auto", why="all checks passed",
            payload={"model_call": {"request": {"model": "m"}, "response": {"p": 0.73}}}, versions={"model": "m"})
    db.emit(cid, "release", "gate", "decision", "release-gate", summary="PASS", payload={"checks": []})
    db.emit(cid, "submit", "outbox", "step", "release-gate", summary="queued", payload={"bundle": {"id": "b"}})


def test_mask_keeps_payer_refs():
    t = db.mask("Payer approved (auth AUTH-392093) claim MHP-1716686 member MER-00500100 mrn LH-0048213")
    assert "AUTH-392093" in t and "MHP-1716686" in t
    assert "MER-00500100" not in t and "LH-0048213" not in t


@pg
def test_chain_verifies_and_links():
    import audit
    _three("T-AUD")
    rows = [r for r in LEDGER if r["CASE_ID"] == "T-AUD"]
    assert [r["SEQ"] for r in rows] == [1, 2, 3]
    assert rows[0]["PREV_HASH"] == db.GENESIS and rows[1]["PREV_HASH"] == rows[0]["EVENT_HASH"]
    assert all(hashlib.sha256(r["RECORD"].encode()).hexdigest() == r["EVENT_HASH"] for r in rows)
    assert json.loads(rows[0]["RECORD"])["versions"]["model"] == "m"
    v = audit.verify("T-AUD")
    assert v["status"] == "verified" and v["ledger_events"] == 3 and not v["breaks"]
    s = audit.step("T-AUD", 1)
    assert s["payload_hash_ok"] is True and s["payload"]["model_call"]["response"]["p"] == 0.73


@pg
def test_edit_delete_and_drift_are_caught():
    import audit
    _three("T-TAM")
    rows = [r for r in LEDGER if r["CASE_ID"] == "T-TAM"]
    rows[1]["RECORD"] = rows[1]["RECORD"].replace('"PASS"', '"FAIL"')           # edited after writing
    assert any("edited" in b["problem"] for b in audit.verify("T-TAM")["breaks"])
    LEDGER.remove(rows[1])                                                       # deleted from the ledger
    probs = " ".join(b["problem"] for b in audit.verify("T-TAM")["breaks"])
    assert "gap" in probs and "missing from the ledger" in probs
    db.pg_exec("UPDATE pa.pa_event SET event_hash = repeat('f', 64) WHERE case_id='T-TAM' AND seq=3")   # hub log drift
    assert any("disagree" in b["problem"] for b in audit.verify("T-TAM")["breaks"])


@pg
def test_every_status_the_code_sets_is_allowed():
    """Guards the pa_case status CHECK constraint against new statuses (FINALIZING was once missing)."""
    here = pathlib.Path(__file__).parent
    code = " ".join(p.read_text() for p in here.glob("*.py") if not p.name.startswith("test_"))
    used = set(re.findall(r'status="([A-Z_]+)"', code)) | set(re.findall(r'"(?:sup|int)": "([A-Z_]+)"', code))
    used |= {"DECIDING", "PENDED", "INFO_REQUESTED", "APPROVED", "DENIED"}
    _case("T-ST")
    for s in sorted(used):
        db.set_case("T-ST", status=s)
    assert db.pg_one("SELECT status FROM pa.pa_case WHERE case_id='T-ST'")["status"] == sorted(used)[-1]


@pg
def test_cosign_sets_finalizing(monkeypatch):
    import controller
    _case("T-COS")
    monkeypatch.setattr(controller.lane_sup, "waiting_on", lambda cid: "clinician")
    monkeypatch.setattr(controller, "_spawn", lambda *a, **k: None)
    monkeypatch.setattr(controller.steps.CaseContext, "load", classmethod(lambda cls, cid: type("C", (), {"names": lambda s: ()})()))
    controller.cosign("T-COS", "cosign", "tester")
    assert db.pg_one("SELECT status FROM pa.pa_case WHERE case_id='T-COS'")["status"] == "FINALIZING"


@pg
def test_payload_tamper_is_caught():
    import audit
    _three("T-PAY")
    r = next(r for r in LEDGER if r["CASE_ID"] == "T-PAY" and r["SEQ"] == 1)
    r["PAYLOAD_JSON"] = re.sub(r"0\.73", "0.99", r["PAYLOAD_JSON"])
    assert audit.step("T-PAY", 1)["payload_hash_ok"] is False
