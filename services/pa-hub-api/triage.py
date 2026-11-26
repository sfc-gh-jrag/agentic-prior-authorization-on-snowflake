"""Triage for the Agentic PA Composer (spec §4.1).

snowflake-decision is called over REST on the Cortex AI Gateway System One endpoint -- no warehouse, no SQL --
then a deterministic gate decides the lane. The model only supplies probabilities; it never explains,
so every lane decision is backed by named, inspectable checks.

Call pattern copied from member-decision-lab/app/api/decide/route.ts and verified on the provider demo account 2026-10-27.
"""
import os
import time

import httpx

MODEL = "snowflake-decision"
# Uncalibrated probabilities (PrPr doc). The deterministic checks carry the decision; the model is a confirming
# signal, so 0.50 = "more likely auto than review". Tune on labelled cases.
AUTO_THRESHOLD = float(os.environ.get("TRIAGE_AUTO_THRESHOLD", "0.50"))
TIMEOUT_S = float(os.environ.get("DECISION_TIMEOUT_S", "2.0"))

# One client per process keeps the TLS connection to the gateway alive across calls.
_client = httpx.Client(timeout=TIMEOUT_S, http2=False)


def gateway_url():
    base = os.environ.get("AI_GATEWAY_URL")
    if not base and os.path.exists("/snowflake/session/token") and os.environ.get("SNOWFLAKE_HOST"):
        # Inside SPCS the session token is only accepted on the account's internal host.
        base = f"https://{os.environ['SNOWFLAKE_HOST']}/api/v2/aigateways/snowflake"
    if not base:
        acct = os.environ.get("SNOWFLAKE_ACCOUNT") or os.environ.get("SNOWFLAKE_ACCOUNT_LOCATOR", "")
        if not acct:
            return None
        # Locator host, lowercase gateway segment. The org host from DESCRIBE AI GATEWAY contains '_'.
        base = f"https://{acct.lower()}.snowflakecomputing.com/api/v2/aigateways/snowflake"
    return base.rstrip("/") + "/v1/systemone"


def auth_headers():
    pat = os.environ.get("SNOWFLAKE_PAT")
    if pat:
        return {"Authorization": f"Bearer {pat}", "X-Snowflake-Authorization-Token-Type": "PROGRAMMATIC_ACCESS_TOKEN"}
    if os.path.exists("/snowflake/session/token"):
        tok = open("/snowflake/session/token").read().strip()
        return {"Authorization": f"Bearer {tok}", "X-Snowflake-Authorization-Token-Type": "OAUTH"}
    return None



def required_attachments(facts):
    """DTR 'attachment' items the payer marked required. None = the form can be decided on its answers alone."""
    return [i for i in facts["items"] if i["required"] and i.get("type") == "attachment"]


def pre_route(facts):
    """Stops that come before triage. Returns (outcome, checks) or None when the order should be triaged.

    - CRD 'no-auth' / 'satisfied': the payer needs no PA (or has already satisfied it), so DTR never launches.
    - Any hard FAIL from V_PRESUBMISSION_FINDINGS: submitting would fail payer administrative edits.
    """
    pa = facts.get("pa_needed")
    if pa in ("no-auth", "satisfied"):
        return "NO_PA_REQUIRED", [{"id": "crd", "pass": True, "detail": f"CRD: {pa} - released to scheduling"}]
    fails = facts.get("presubmission_failures") or []
    if fails:
        return "FIX_BEFORE_SUBMIT", [{"id": f["check"], "pass": False, "detail": f["evidence"], "source": f["source"]}
                                     for f in fails]
    return None


def build_request(facts):
    """State = only what the questions need (shorter input = lower latency)."""
    questions = [i for i in facts["items"] if i.get("type") != "attachment"]
    answered = [i for i in questions if i["answered"]]
    state = {
        "service": facts.get("service"), "policy": facts.get("policy_id"),
        "crd": facts.get("pa_needed"), "urgent": facts.get("urgent"),
        "payer_criteria": [f"{c['id']}: {c['text']}" for c in facts.get("criteria", [])],
        "questionnaire": f"{len(answered)}/{len(questions)} questions answered",
        "unanswered": [i["text"] for i in questions if not i["answered"]],
        "evidence": [f"{i.get('criterion') or 'info'} | {i['text']}: {i.get('answer')} [source {i.get('source') or 'none'}]"
                     for i in answered],
        "required_attachments": [f"{i['text']}: {'attached ' + i['source'] if i['answered'] else 'missing'}"
                                 for i in required_attachments(facts)],
    }
    return {
        "model": MODEL,
        "state": state,
        "questions": {
            "route": {
                "type": "choice",
                "instructions": "Can this prior authorization request be submitted to the payer without coordinator review?",
                "criteria": {
                    "auto": "Every payer criterion is answered and each answer is supported by a cited chart note",
                    "review": "A criterion is missing, ambiguous, uncited or needs supporting documents; a coordinator should review",
                },
            },
            "documented": {
                "type": "noul",
                "instructions": "The evidence documents every payer criterion for this service.",
            },
            # confirming signal for the deterministic required_docs_on_file check; logged, never routes
            "needs_outside_documents": {
                "type": "noul",
                "instructions": "A document the payer requires is not in the chart, so a person must obtain it before submission.",
            },
        },
    }


def decide(facts):
    """Returns (probs | None, latency_ms, path, raw | error string)."""
    url, headers = gateway_url(), auth_headers()
    if not url or not headers:
        return None, 0, "gate_only", "AI Gateway URL or credentials not configured"
    body = build_request(facts)
    t0 = time.perf_counter()
    try:
        r = _client.post(url, json=body, headers={**headers, "Content-Type": "application/json", "Accept": "application/json"})
        ms = round((time.perf_counter() - t0) * 1000)
        if r.status_code != 200:
            return None, ms, "gate_only", f"AI Gateway {r.status_code}: {r.text[:200]}"
        raw = r.json()
        a = raw.get("answers") or raw.get("value", {}).get("answers") or {}
        probs = {k: float(v) for k, v in (a.get("route", {}).get("probabilities") or {}).items()}
        if not probs:
            return None, ms, "gate_only", "response missing route probabilities"
        probs["documented"] = float(a.get("documented", {}).get("noul", 0.0))
        if "needs_outside_documents" in a:
            probs["needs_docs"] = float(a["needs_outside_documents"].get("noul", 0.0))
        return probs, ms, "rest", raw
    except httpx.HTTPError as e:
        return None, round((time.perf_counter() - t0) * 1000), "gate_only", f"{type(e).__name__}: {e}"



def missing_documents(facts):
    """Required attachment items with no linked document, when the order has no unlinked document that could fill them.
    Those need a person to obtain the document, so no AI lane can complete the packet."""
    missing = [i for i in required_attachments(facts) if not i["answered"]]
    linked = sum(1 for i in facts["items"] if i.get("type") == "attachment" and i["answered"])
    unlinked_on_file = max(0, (facts.get("attachments") or 0) - linked)
    return missing if missing and not unlinked_on_file else []


def gate(facts, probs):
    """Deterministic routing. Interactive when required documents are missing from the chart (checked first, ahead
    of urgency); otherwise Automated only if every check passes, else Supervised.
    Call pre_route() first: orders with no PA requirement or a pre-submission failure are never gated."""
    req = [i for i in facts["items"] if i["required"] and i.get("type") != "attachment"]
    ans = [i for i in facts["items"] if i["answered"] and i.get("type") != "attachment"]
    cited = [i for i in ans if i["cited"]]
    att = required_attachments(facts)
    gone = missing_documents(facts)
    p_auto = (probs or {}).get("auto")
    p_docs = (probs or {}).get("needs_docs")
    docs_detail = ("required documents on file" if not gone else
                   "not in the chart: " + ", ".join(i.get("text") or i["item_id"] for i in gone))
    if p_docs is not None:
        agrees = (p_docs >= 0.5) == bool(gone)
        docs_detail += f" (model {'agrees' if agrees else 'disagrees'}, p = {p_docs:.2f}; rule decides)"
    checks = [
        {"id": "required_docs_on_file", "pass": not gone, "detail": docs_detail},
        {"id": "crd", "pass": facts.get("pa_needed") == "auth-needed", "detail": f"CRD: {facts.get('pa_needed')}"},
        {"id": "questionnaire_only", "pass": not att,
         "detail": "payer form has no required attachments" if not att else
                   f"payer form requires {len(att)} attachment(s); {sum(1 for i in att if i['answered'])} linked"},
        {"id": "required_answered", "pass": all(i["answered"] for i in req),
         "detail": f"{sum(1 for i in req if i['answered'])}/{len(req)} required questions answered"},
        {"id": "answers_cited", "pass": len(cited) == len(ans), "detail": f"{len(cited)}/{len(ans)} answers cite a chart source"},
        {"id": "not_urgent", "pass": not facts.get("urgent"), "detail": "urgent: always supervised" if facts.get("urgent") else "standard"},
        {"id": "model_confidence", "pass": p_auto is not None and p_auto >= AUTO_THRESHOLD,
         "detail": "decision model unavailable" if p_auto is None else f"p(auto) = {p_auto:.2f} (threshold {AUTO_THRESHOLD})"},
    ]
    if gone:
        return "C_INTERACTIVE", checks
    return ("A_AUTOMATED" if all(c["pass"] for c in checks) else "B_SUPERVISED"), checks
