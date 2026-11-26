"""Audit trail: read and verify a case's hash-chained ledger (AUDIT.EVENT_LEDGER, written by db.emit).

verify() recomputes every link from the ledger rows themselves (hash = SHA-256 of the stored record; record.prev_hash
= previous row's hash; seq contiguous from 1), then cross-checks the hub's own pa.pa_event chain against it so a gap
or edit on either side shows up. Events written before the chain existed are reported as 'legacy', not as breaks.
"""
import hashlib

from db import DB, GENESIS, jload, pg_exec, sf_rows


def ledger(case_id, with_payload=False):
    cols = "SEQ, TS, EVENT_HASH, PREV_HASH, RECORD, PAYLOAD_HASH" + (", PAYLOAD_JSON" if with_payload else "")
    return sf_rows(f"SELECT {cols} FROM {DB}.AUDIT.EVENT_LEDGER WHERE CASE_ID = %s ORDER BY SEQ, WRITTEN_AT", [case_id])


def verify(case_id, rows=None):
    rows = ledger(case_id) if rows is None else rows
    pg = pg_exec("SELECT seq, event_hash FROM pa.pa_event WHERE case_id=%s ORDER BY seq", (case_id,), fetch=True)
    legacy = [e["seq"] for e in pg if not e["event_hash"]]
    breaks, prev, seen = [], None, set()
    for r in rows:
        seq, rec = int(r["SEQ"]), r["RECORD"]
        if seq in seen:
            breaks.append({"seq": seq, "problem": "duplicate sequence number in ledger"})
            continue
        seen.add(seq)
        if hashlib.sha256(rec.encode()).hexdigest() != r["EVENT_HASH"]:
            breaks.append({"seq": seq, "problem": "record does not match its hash (edited after writing)"})
        if (jload(rec) or {}).get("prev_hash") != r["PREV_HASH"]:
            breaks.append({"seq": seq, "problem": "record's prev_hash differs from the ledger column"})
        expected = prev["EVENT_HASH"] if prev else (GENESIS if not legacy else r["PREV_HASH"])
        if r["PREV_HASH"] != expected:
            breaks.append({"seq": seq, "problem": f"chain broken: expected link to {'seq ' + str(prev['SEQ']) if prev else 'genesis'}"})
        if prev and seq != int(prev["SEQ"]) + 1:
            breaks.append({"seq": seq, "problem": f"gap: seq {int(prev['SEQ']) + 1}..{seq - 1} missing from ledger"})
        prev = r
    by_seq = {int(r["SEQ"]): r["EVENT_HASH"] for r in rows}
    for e in pg:
        if not e["event_hash"]:
            continue
        if e["seq"] not in by_seq:
            breaks.append({"seq": e["seq"], "problem": "event in the hub log but missing from the ledger"})
        elif by_seq[e["seq"]] != e["event_hash"]:
            breaks.append({"seq": e["seq"], "problem": "hub log and ledger disagree on this event's hash"})
    status = "broken" if breaks else ("verified" if rows else ("legacy" if legacy else "empty"))
    return {"status": status, "ledger_events": len(rows), "hub_events": len(pg), "legacy_events": legacy,
            "breaks": breaks, "head": rows[-1]["EVENT_HASH"] if rows else None}


def timeline(case_id):
    """Every event with its why, versions and hashes, plus the chain verdict."""
    rows = ledger(case_id)
    recs = {int(r["SEQ"]): r for r in rows}
    evs = pg_exec("""SELECT event_id, seq, ts, stage, node, kind, actor, agent_fqn, tool, duration_ms, summary, why,
                            citations, context, payload_hash, run_ref, tokens, versions, prev_hash, event_hash
                     FROM pa.pa_event WHERE case_id=%s ORDER BY seq""", (case_id,), fetch=True)
    for e in evs:
        e["in_ledger"] = e["seq"] in recs
        e["has_payload"] = bool(e["payload_hash"])
    return {"case_id": case_id, "verification": verify(case_id, rows), "events": evs}


def step(case_id, seq):
    """One step as recorded: the exact hashed record and the full input/output payload."""
    r = sf_rows(f"SELECT SEQ, TS, EVENT_HASH, PREV_HASH, RECORD, PAYLOAD_HASH, PAYLOAD_JSON FROM {DB}.AUDIT.EVENT_LEDGER "
                "WHERE CASE_ID = %s AND SEQ = %s ORDER BY WRITTEN_AT LIMIT 1", [case_id, seq])
    if not r:
        return None
    r = r[0]
    body = r["PAYLOAD_JSON"]
    ok = None if r["PAYLOAD_HASH"] is None else (body is not None and hashlib.sha256(body.encode()).hexdigest() == r["PAYLOAD_HASH"])
    return {"seq": int(r["SEQ"]), "ts": str(r["TS"]), "event_hash": r["EVENT_HASH"], "prev_hash": r["PREV_HASH"],
            "record": jload(r["RECORD"]), "payload": jload(body), "payload_hash": r["PAYLOAD_HASH"], "payload_hash_ok": ok}


def export(case_id):
    """Everything an auditor needs offline: records, payloads, hashes and the verdict. Re-verifiable with sha256."""
    rows = ledger(case_id, with_payload=True)
    return {"case_id": case_id, "format": "pa-hub audit export v1",
            "how_to_verify": "sha256(record) == event_hash; record.prev_hash == previous event_hash; first prev_hash = 64 zeros; "
                             "sha256(payload_json) == payload_hash",
            "verification": verify(case_id, rows),
            "events": [{"seq": int(r["SEQ"]), "ts": str(r["TS"]), "event_hash": r["EVENT_HASH"], "prev_hash": r["PREV_HASH"],
                        "record": r["RECORD"], "payload_hash": r["PAYLOAD_HASH"], "payload_json": r["PAYLOAD_JSON"]} for r in rows]}
