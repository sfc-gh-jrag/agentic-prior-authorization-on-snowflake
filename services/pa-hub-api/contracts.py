"""Integration contracts: the seams a health system swaps when it adopts the accelerator.

  EHR -> hub      PA intake (intake.py): FHIR bundle, see fhir_pas.parse_request
  chart evidence  EvidenceSource: Cortex Search + CLINICAL.* tables the agents' tools read (agents.py / 30_agents.sql)
  hub -> payer    PayerChannel: submit / inquire a PAS Claim bundle; responses arrive on /pas/notify
  hub -> EHR      StatusSink: request status + auth number back to the EHR

Reference implementations: DaVinciPasChannel (FHIR $submit to a PAS endpoint, here the payer's pas-gateway) and
OutboxStatusSink (status row the EHR can poll + optional webhook push, retried). Select with PAYER_CHANNEL /
STATUS_SINK env vars; add a class and register it to plug in a clearinghouse, an X12 278 bridge or an EHR inbox.
"""
import json
import os
import time
from typing import Callable, Optional, Protocol

import httpx

from db import pg_exec, pg_one


class PayerChannel(Protocol):
    name: str

    def submit(self, case_id: str, bundle: dict) -> dict:
        """Send a PAS request bundle. Returns {"claim_id": payer tracking id, "raw": ack}. Raises on failure."""

    def inquire(self, case_id: str, claim_id: str) -> Optional[dict]:
        """Fetch the current ClaimResponse for a submitted claim, or None if the channel cannot inquire."""


class StatusSink(Protocol):
    def publish(self, request_id: str, status: str, detail: dict) -> None:
        """Record and deliver a status change for an EHR PA request."""


class DaVinciPasChannel:
    """Da Vinci PAS over FHIR: POST {base}/Claim/$submit, POST {base}/Claim/$inquire."""
    name = "davinci-pas"

    def __init__(self, base_url: str, auth: Callable[[], str], shared_token: str = ""):
        self.base, self.auth, self.token = base_url.rstrip("/"), auth, shared_token

    def _post(self, path, body, case_id):
        r = httpx.post(self.base + path, json=body, timeout=30,
                       headers={"Authorization": self.auth(), "X-Provider-Case": case_id, "X-PA-Token": self.token,
                                "Content-Type": "application/fhir+json"})
        r.raise_for_status()
        return r.json() or {}

    def submit(self, case_id, bundle):
        ack = self._post("/fhir/Claim/$submit", bundle, case_id)
        return {"claim_id": ack.get("claim_id") or next((i.get("value") for i in ack.get("identifier") or []
                                                        if i.get("system") != "urn:pa-hub:case"), None), "raw": ack}

    def inquire(self, case_id, claim_id):
        try:
            return self._post("/fhir/Claim/$inquire", {"resourceType": "Parameters", "parameter": [
                {"name": "claim_id", "valueString": claim_id}, {"name": "case_id", "valueString": case_id}]}, case_id)
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (404, 405, 501):
                return None
            raise


class OutboxStatusSink:
    """Writes pa.pa_request (what GET /pas/requests/{id} returns) and queues a push to the request's callback_url
    (or EHR_STATUS_WEBHOOK). Delivery is retried by deliver_pending() from the hub's background loop."""

    def __init__(self, default_webhook: str = "", token: str = ""):
        self.webhook, self.token = default_webhook, token

    def publish(self, request_id, status, detail):
        if not request_id:
            return
        row = pg_one("UPDATE pa.pa_request SET status=%s, status_detail=status_detail || %s::jsonb, updated_at=now() "
                     "WHERE request_id=%s RETURNING callback_url, order_id, case_id",
                     (status, json.dumps(detail, default=str), request_id))
        if not row:
            return
        payload = {"resourceType": "Task", "status": _task_status(status), "businessStatus": {"text": status},
                   "identifier": [{"system": "urn:pa-hub:request", "value": request_id}],
                   "focus": {"identifier": {"system": "urn:ehr:order", "value": row["order_id"]}},
                   "output": [{"type": {"text": k}, "valueString": json.dumps(v, default=str) if not isinstance(v, str) else v}
                              for k, v in (detail or {}).items() if v not in (None, "", [], {})],
                   "lastModified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        target = row["callback_url"] or self.webhook
        pg_exec("INSERT INTO pa.pa_status_out (request_id, payload, status) VALUES (%s, %s::jsonb, %s)",
                (request_id, json.dumps(payload), "PENDING" if target else "SKIPPED"))

    def deliver_pending(self):
        for m in pg_exec("""SELECT o.msg_id, o.payload, COALESCE(r.callback_url, %s) AS url FROM pa.pa_status_out o
                            JOIN pa.pa_request r USING (request_id) WHERE o.status='PENDING' ORDER BY o.msg_id LIMIT 20""",
                         (self.webhook or None,), fetch=True):
            if not m["url"]:
                pg_exec("UPDATE pa.pa_status_out SET status='SKIPPED' WHERE msg_id=%s", (m["msg_id"],))
                continue
            try:
                r = httpx.post(m["url"], json=m["payload"], timeout=15,
                               headers={"Content-Type": "application/fhir+json", **({"X-PA-Token": self.token} if self.token else {})})
                r.raise_for_status()
                pg_exec("UPDATE pa.pa_status_out SET status='SENT', sent_at=now(), attempts=attempts+1 WHERE msg_id=%s",
                        (m["msg_id"],))
            except Exception as e:  # noqa: BLE001 - retried on the next loop
                pg_exec("UPDATE pa.pa_status_out SET attempts=attempts+1, last_error=%s, "
                        "status=CASE WHEN attempts>=9 THEN 'FAILED' ELSE 'PENDING' END WHERE msg_id=%s",
                        (str(e)[:400], m["msg_id"]))


def _task_status(s):
    return {"received": "received", "in-progress": "in-progress", "submitted": "in-progress", "pended": "on-hold",
            "info-requested": "on-hold", "approved": "completed", "denied": "completed", "cancelled": "cancelled",
            "rejected": "rejected"}.get(s, "in-progress")


# Case status (pa.pa_case) -> request status the EHR sees
REQUEST_STATUS = {"DECIDING": "in-progress", "BUILDING": "in-progress", "AWAITING_COORDINATOR": "in-progress",
                  "AWAITING_COSIGN": "in-progress", "INTERACTIVE": "in-progress", "NEEDS_FIX": "in-progress", "FINALIZING": "in-progress",
                  "RELEASING": "in-progress", "SUBMITTED": "submitted", "PENDED": "pended", "INFO_REQUESTED": "info-requested",
                  "APPROVED": "approved", "DENIED": "denied", "CANCELLED": "cancelled", "NO_PA_REQUIRED": "approved",
                  "ERROR": "in-progress"}

_channel = None
_sink = None


def payer_channel(auth: Callable[[], str]) -> Optional[PayerChannel]:
    global _channel
    if _channel is None:
        url = os.environ.get("PAYER_PAS_URL", "")
        kind = os.environ.get("PAYER_CHANNEL", "davinci-pas")
        if not url:
            return None
        if kind != "davinci-pas":
            raise ValueError(f"unknown PAYER_CHANNEL {kind!r}; register it in contracts.py")
        _channel = DaVinciPasChannel(url, auth, os.environ.get("PAS_SHARED_TOKEN", ""))
    return _channel


def status_sink() -> StatusSink:
    global _sink
    if _sink is None:
        _sink = OutboxStatusSink(os.environ.get("EHR_STATUS_WEBHOOK", ""), os.environ.get("EHR_STATUS_TOKEN", ""))
    return _sink


def case_status_changed(case_id, status, detail=None):
    """Hook called wherever a case changes status; mirrors it onto the originating EHR request."""
    c = pg_one("SELECT c.request_id, r.status AS req_status FROM pa.pa_case c LEFT JOIN pa.pa_request r USING (request_id) "
               "WHERE c.case_id=%s", (case_id,))
    if not c or not c.get("request_id") or status not in REQUEST_STATUS:
        return
    if REQUEST_STATUS[status] == c.get("req_status") and not detail:
        return   # no change the EHR would see
    status_sink().publish(c["request_id"], REQUEST_STATUS[status], {"case_id": case_id, **(detail or {})})
