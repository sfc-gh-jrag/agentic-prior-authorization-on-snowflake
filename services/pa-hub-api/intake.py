"""PAS intake: the EHR's door into the hub.

POST /pas/requests          FHIR Bundle (PA-ready request after CRD + DTR). 202 + request id, or 422 OperationOutcome.
GET  /pas/requests/{id}     FHIR Task with the request's status (submitted, pended, info-requested, approved, denied...)
                            plus auth number, approved period/units, denial reasons and open payer requests.
Every case starts here; the seeded "EHR orders" screen and Demo mode go through ehr_mock -> receive().
"""
import json
import uuid

from fastapi import HTTPException, Request

import controller
import docstore
import fhir_pas
from contracts import status_sink
from db import DB, emit, pg_exec, pg_one, sf_rows


def receive(bundle, source="urn:ehr:unknown", callback_url=None, demo_batch=None, actor="ehr", force_lane=None,
            defer_ingest=None):
    """defer_ingest (demo burst only): a list. The order rows were already cloned in Snowflake, so the case opens
    right away and the request record is appended here for one batched RECORD_PA_REQUESTS call afterwards
    (eight parallel INGEST_PA_REQUEST calls serialize on the same tables and took 4-13 s each)."""
    n = fhir_pas.parse_request(bundle)            # raises RequestError
    order_id = n["order"]["order_id"]
    request_id = "REQ-" + uuid.uuid4().hex[:10].upper()
    n["documents"], problems = docstore.resolve(n["patient"].get("mrn") or "unknown", request_id, n["documents"])
    if problems:
        raise fhir_pas.RequestError(problems)
    bundle = _references_only(bundle, n["documents"])
    pg_exec("INSERT INTO pa.pa_request (request_id, order_id, source, callback_url) VALUES (%s,%s,%s,%s)",
            (request_id, order_id, source, callback_url))
    try:
        if defer_ingest is not None:
            r = controller.submit_order(order_id, demo_batch=demo_batch, actor=actor, force_lane=force_lane, request_id=request_id)
            defer_ingest.append([request_id, order_id, source, bundle, n])
        else:
            sf_rows(f"CALL {DB}.CLINICAL.INGEST_PA_REQUEST(%s, %s, PARSE_JSON(%s), PARSE_JSON(%s))",
                    [request_id, source, json.dumps(bundle), json.dumps(n, default=str)])
            r = controller.submit_order(order_id, demo_batch=demo_batch, actor=actor, force_lane=force_lane, request_id=request_id)
    except Exception as e:
        pg_exec("UPDATE pa.pa_request SET status='rejected', status_detail=%s::jsonb, updated_at=now() WHERE request_id=%s",
                (json.dumps({"error": str(e)[:400]}), request_id))
        raise
    pg_exec("UPDATE pa.pa_request SET case_id=%s WHERE request_id=%s", (r["case_id"], request_id))
    if r.get("existing"):
        emit(r["case_id"], "request", "intake", "step", actor,
             summary=f"Updated PA request {request_id} received for an open case; clinical data refreshed")
    status_sink().publish(request_id, "received", {"case_id": r["case_id"], "warnings": n["warnings"]})
    return {"request_id": request_id, "case_id": r["case_id"], "order_id": order_id, "existing": r.get("existing", False),
            "warnings": n["warnings"]}


def record_deferred(rows):
    """One call for a whole burst: PA_REQUEST rows + ORDER_REQUEST.REQUEST_ID (the rest was cloned already)."""
    if rows:
        sf_rows(f"CALL {DB}.CLINICAL.RECORD_PA_REQUESTS(PARSE_JSON(%s))", [json.dumps(rows, default=str)])


def _references_only(bundle, docs):
    """The stored request keeps stage references, never base64."""
    by_id = {d["id"]: d for d in docs}
    out = json.loads(json.dumps(bundle))
    for e in out.get("entry") or []:
        r = e.get("resource") or {}
        if r.get("resourceType") == "DocumentReference" and r.get("id") in by_id:
            for c in r.get("content") or []:
                att = c.get("attachment") or {}
                att.pop("data", None)
                d = by_id[r["id"]]
                att.update({"url": f"snowflake://{docstore.STAGE}/{d['path']}", "size": d.get("size")})
                if d.get("hash"):
                    att["hash"] = d["hash"]
    return out


def status(request_id):
    r = pg_one("SELECT * FROM pa.pa_request WHERE request_id=%s", (request_id,))
    if not r:
        return None
    c = pg_one("SELECT status, lane, payer_ref, decision, decision_note, payer_response, submission_seq FROM pa.pa_case "
               "WHERE case_id=%s", (r["case_id"],)) if r["case_id"] else None
    d = r["status_detail"] or {}
    pr = (c or {}).get("payer_response") or {}
    return {"resourceType": "Task", "id": request_id, "status": r["status"], "intent": "order",
            "identifier": [{"system": "urn:pa-hub:request", "value": request_id}],
            "focus": {"identifier": {"system": "urn:ehr:order", "value": r["order_id"]}},
            "authoredOn": r["received_at"].isoformat(), "lastModified": r["updated_at"].isoformat(),
            "businessStatus": {"text": r["status"]},
            "output": [o for o in [
                {"type": {"text": "case_id"}, "valueString": r["case_id"]},
                {"type": {"text": "payer_claim_id"}, "valueString": (c or {}).get("payer_ref")},
                {"type": {"text": "auth_number"}, "valueString": pr.get("auth_number") or d.get("auth_number")},
                {"type": {"text": "approved_period"}, "valueString": json.dumps(pr.get("period")) if pr.get("period") else None},
                {"type": {"text": "approved_units"}, "valueString": str(pr["units"]) if pr.get("units") is not None else None},
                {"type": {"text": "reasons"}, "valueString": "; ".join(pr.get("reasons") or []) or None},
                {"type": {"text": "payer_requests"}, "valueString": json.dumps(pr.get("requests")) if pr.get("requests") else None},
                {"type": {"text": "submissions"}, "valueString": str((c or {}).get("submission_seq") or 0)},
            ] if o.get("valueString")]}


def _outcome(problems, code="invalid"):
    return {"resourceType": "OperationOutcome",
            "issue": [{"severity": "error", "code": code, "diagnostics": p} for p in problems]}


def mount(app, user_of):
    @app.post("/pas/requests", status_code=202)
    async def pas_request(req: Request):
        try:
            bundle = await req.json()
        except Exception:
            raise HTTPException(400, "body must be a FHIR Bundle (JSON)")
        try:
            return receive(bundle, source=req.headers.get("x-source-system") or (bundle.get("meta") or {}).get("source")
                           or "urn:ehr:unknown", callback_url=req.headers.get("x-callback-url"), actor=user_of(req))
        except fhir_pas.RequestError as e:
            from fastapi.responses import JSONResponse
            return JSONResponse(_outcome(e.problems), status_code=422)

    @app.get("/pas/requests/{request_id}")
    def pas_request_status(request_id: str):
        s = status(request_id)
        if not s:
            raise HTTPException(404, "request not found")
        return s

    @app.get("/api/requests")
    def requests_list():
        return pg_exec("SELECT request_id, order_id, source, case_id, status, status_detail, received_at, updated_at "
                       "FROM pa.pa_request ORDER BY received_at DESC LIMIT 200", fetch=True)
