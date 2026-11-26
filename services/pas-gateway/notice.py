"""Determination notices: PAS ClaimResponse builder and the outbox relay to the provider.

Review actions (X12 278 / Da Vinci PAS): A1 certified in total, A2 certified partial (modified), A3 not certified
(denied), A4 pended (communicationRequest lists what the plan needs). The relay mirrors the provider's: rows are
claimed with SKIP LOCKED, POSTed to the provider's /pas/notify, retried with exponential backoff, and the auth request only
reaches its final status once the notice is delivered.
"""
import os
import time

import httpx

from db import dumps, emit, jload, pg_exec, pg_one, transition

PROVIDER_URL = os.environ.get("PROVIDER_NOTIFY_URL", "")
PROVIDER_PAT = os.environ.get("PROVIDER_PAT", "")
# Key pair (preferred): JWT for provider user PROVIDER_USER, exchanged for a short-lived ingress token.
PROVIDER_KEY = os.environ.get("PROVIDER_KEY", "")
PROVIDER_ACCOUNT = os.environ.get("PROVIDER_ACCOUNT", "")
PROVIDER_USER = os.environ.get("PROVIDER_USER", "PA_PAYER_CALLER")
_tok = {"value": None, "exp": 0}
PROVIDER_TOKEN = os.environ.get("PROVIDER_NOTIFY_TOKEN", "")
EXT_REVIEW_ACTION = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/extension-reviewAction"
ACTION = {"approved": ("A1", "Certified in total"), "modified": ("A2", "Certified - partial"),
          "denied": ("A3", "Not certified"), "pended": ("A4", "Pended")}
FINAL_STATUS = {"approved": "APPROVED", "modified": "MODIFIED", "denied": "DENIED", "pended": "PENDED_INFO"}
MAX_ATTEMPTS = 12
STATE = {"sent": 0, "last_error": None}


def claim_response(c, d):
    """um.auth_request row + determination dict -> PAS ClaimResponse."""
    code, text = ACTION[d["outcome"]]
    adj = [{"category": {"coding": [{"code": "submitted"}]}, "extension": [{
        "url": EXT_REVIEW_ACTION,
        "extension": [{"url": "number", "valueCodeableConcept": {"coding": [{"code": code, "display": text}]}}]}]}]
    if d.get("approved_units") is not None:
        adj.append({"category": {"coding": [{"code": "approved"}]}, "value": float(d["approved_units"])})
    item = {"itemSequence": 1, "adjudication": adj}
    if d["outcome"] in ("denied", "modified"):
        item["reasonCode"] = [{"coding": [{"code": d.get("reason_code") or "medical_necessity"}],
                               "text": d.get("rationale")}]
    cr = {"resourceType": "ClaimResponse", "status": "active", "use": "preauthorization",
          "outcome": "queued" if d["outcome"] == "pended" else "partial" if d["outcome"] == "modified" else "complete",
          "identifier": [{"system": "urn:pa-hub:case", "value": c["provider_case"]},
                         {"system": "urn:meridian:claim", "value": c["auth_id"]}],
          "created": d.get("decided_at"), "disposition": d.get("rationale"), "decidedBy": d.get("decided_by"),
          "preAuthRef": d.get("auth_number"), "item": [item],
          "extension": [{"url": "urn:pa-hub:submission", "valueInteger": int(d.get("submission_seq") or 1)},
                        {"url": "urn:meridian:review-level", "valueString": d.get("lane")}]}
    if d.get("approved_period"):
        cr["preAuthPeriod"] = d["approved_period"]
    if d.get("citations"):
        cr["extension"].append({"url": "urn:meridian:policy-basis", "valueString": "; ".join(d["citations"])[:1000]})
    if d.get("p2p_available"):
        cr["extension"].append({"url": "urn:meridian:peer-to-peer", "valueString": "Peer-to-peer review available on request"})
    if d["outcome"] == "pended":
        cr["communicationRequest"] = [{"resourceType": "CommunicationRequest", "status": "active",
                                       "payload": [{"contentString": q.get("text"), "linkId": q.get("linkId"),
                                                    "docType": q.get("docType")} for q in d.get("requested") or []]}]
    return cr


def queued_response(c):
    return {"resourceType": "ClaimResponse", "status": "active", "use": "preauthorization", "outcome": "queued",
            "identifier": [{"system": "urn:pa-hub:case", "value": c["provider_case"]},
                           {"system": "urn:meridian:claim", "value": c["auth_id"]}],
            "extension": [{"url": "urn:pa-hub:submission", "valueInteger": int(c.get("submission_seq") or 1)}]}


def provider_auth():
    """Authorization header for the provider ingress: key-pair token exchange when a key is mounted, else the PAT."""
    if not (PROVIDER_KEY.startswith("-----") and PROVIDER_ACCOUNT):
        return f'Snowflake Token="{PROVIDER_PAT}"'
    if _tok["value"] and time.time() < _tok["exp"] - 120:
        return f'Snowflake Token="{_tok["value"]}"'
    import base64
    import hashlib
    import jwt
    from cryptography.hazmat.primitives import serialization
    acct, user = PROVIDER_ACCOUNT.upper(), PROVIDER_USER.upper()
    key = serialization.load_pem_private_key(PROVIDER_KEY.encode(), password=None)
    der = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(der).digest()).decode()
    now = int(time.time())
    assertion = jwt.encode({"iss": f"{acct}.{user}.{fp}", "sub": f"{acct}.{user}", "iat": now, "exp": now + 3000},
                           key, algorithm="RS256")
    host = PROVIDER_URL.replace("https://", "").split("/")[0]
    r = httpx.post(f"https://{acct.lower()}.snowflakecomputing.com/oauth/token", timeout=30, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "scope": f"session:role:{user} {host}",
        "assertion": assertion})
    if r.status_code != 200:
        raise RuntimeError(f"token exchange {r.status_code}: {r.text[:300]}")
    _tok["value"], _tok["exp"] = r.text.strip(), time.time() + 3000
    return f'Snowflake Token="{_tok["value"]}"'


def _deliver(body):
    if not PROVIDER_URL:
        return "no provider endpoint configured (local run): recorded as delivered"
    r = httpx.post(PROVIDER_URL.rstrip("/") + "/pas/notify", json=body, timeout=30,
                   headers={"Authorization": provider_auth(), "X-PA-Token": PROVIDER_TOKEN})
    r.raise_for_status()
    return f"provider acknowledged ({r.status_code})"


def relay_once():
    """Send due notices. One row per call so a slow provider doesn't hold the lock on others."""
    m = pg_one("""UPDATE um.outbox SET attempts = attempts + 1 WHERE msg_id = (
                    SELECT msg_id FROM um.outbox WHERE status='PENDING' AND next_at <= now()
                    ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
                  RETURNING msg_id, auth_id, submission_seq, payload, attempts""")
    if not m:
        return False
    body = jload(m["payload"])
    det = (pg_one("SELECT determination FROM um.auth_request WHERE auth_id=%s", (m["auth_id"],)) or {}).get("determination") or {}
    try:
        note = _deliver(body)
        pg_exec("UPDATE um.outbox SET status='SENT', sent_at=now(), last_error=NULL WHERE msg_id=%s", (m["msg_id"],))
        final = FINAL_STATUS[jload(det).get("outcome", "pended")]
        transition(m["auth_id"], final, decided_at=None if final == "PENDED_INFO" else _now())
        STATE["sent"] += 1
        emit(m["auth_id"], "notice", "sent", "step", "notice-relay",
             summary=f"Notice delivered to provider ({ACTION[jload(det).get('outcome', 'pended')][0]})", why=note)
    except Exception as e:  # noqa: BLE001
        STATE["last_error"] = str(e)[:300]
        if m["attempts"] >= MAX_ATTEMPTS:
            pg_exec("UPDATE um.outbox SET status='FAILED', last_error=%s WHERE msg_id=%s", (str(e)[:500], m["msg_id"]))
            emit(m["auth_id"], "notice", "sent", "error", "notice-relay",
                 summary=f"Notice delivery failed after {m['attempts']} attempts", why=str(e)[:300])
        else:
            wait = min(300, 2 ** m["attempts"])
            pg_exec("UPDATE um.outbox SET last_error=%s, next_at=now() + make_interval(secs => %s) WHERE msg_id=%s",
                    (str(e)[:500], wait, m["msg_id"]))
    return True


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def relay_loop():
    while True:
        try:
            while relay_once():
                pass
        except Exception as e:  # noqa: BLE001
            STATE["last_error"] = "relay: " + str(e)[:300]
            print("relay:", e, flush=True)
        time.sleep(1.5)


def retry_failed(auth_id):
    pg_exec("UPDATE um.outbox SET status='PENDING', attempts=0, next_at=now() WHERE auth_id=%s AND status='FAILED'", (auth_id,))
    return dumps({"ok": True})
