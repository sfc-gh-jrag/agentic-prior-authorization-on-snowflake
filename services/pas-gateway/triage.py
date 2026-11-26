"""UM triage: pre_route stops, then a deterministic gate decides the review level.

Same contract as the provider hub (pa-hub-api/triage.py): named checks {id, pass, detail}; snowflake-decision (AI Gateway
REST) only supplies a confirming probability; it never routes against a failed check.

Review levels (who may decide what):
  auto  (L0)  no human. May approve, or pend for administrative information. Never denies or modifies.
  nurse (L1)  UM nurse. May approve, request information, or refer to a physician. Cannot deny.
  md    (L2)  physician reviewer. Only level that can deny or approve with changes (modify); cites the criterion.
A per-policy minimum level (AI.UM_CONFIG policy_review_level) can raise the level, never lower it.
"""
import os
import time

import httpx

import steps

MODEL = "snowflake-decision"
TIMEOUT_S = float(os.environ.get("DECISION_TIMEOUT_S", "2.0"))
RANK = {"auto": 0, "nurse": 1, "md": 2}
LEVEL_NAME = {"nurse": "UM nurse", "md": "physician"}
_client = httpx.Client(timeout=TIMEOUT_S)


def _local_conn():
    try:
        import tomllib
        return tomllib.load(open(os.path.expanduser("~/.snowflake/connections.toml"), "rb"))[os.environ["SNOW_CONNECTION"]]
    except Exception:  # noqa: BLE001
        return {}


def gateway_url():
    base = os.environ.get("AI_GATEWAY_URL")
    if not base and os.path.exists("/snowflake/session/token") and os.environ.get("SNOWFLAKE_HOST"):
        base = f"https://{os.environ['SNOWFLAKE_HOST']}/api/v2/aigateways/snowflake"
    if not base:
        acct = os.environ.get("SNOWFLAKE_ACCOUNT") or _local_conn().get("account")
        if not acct:
            return None
        base = f"https://{acct.lower()}.snowflakecomputing.com/api/v2/aigateways/snowflake"
    return base.rstrip("/") + "/v1/systemone"


def auth_headers():
    pat = os.environ.get("SNOWFLAKE_PAT")
    if not pat and not os.path.exists("/snowflake/session/token"):
        pat = _local_conn().get("token")
    if pat:
        return {"Authorization": f"Bearer {pat}", "X-Snowflake-Authorization-Token-Type": "PROGRAMMATIC_ACCESS_TOKEN"}
    if os.path.exists("/snowflake/session/token"):
        return {"Authorization": f"Bearer {open('/snowflake/session/token').read().strip()}",
                "X-Snowflake-Authorization-Token-Type": "OAUTH"}
    return None


def pre_route(f):
    """Stops ahead of review. Returns (lane, kind, checks) or None.
    - incomplete request -> auto lane pends for the missing administrative information (not adverse)
    - no coverage on the service date -> physician (an adverse determination needs a physician here)"""
    if f.get("completeness_missing"):
        return "auto", "rfi_admin", [{"id": "complete", "pass": False,
                                      "detail": "request is missing: " + ", ".join(f["completeness_missing"])}]
    if not f.get("eligible"):
        e = next((x for x in f["edits"] if x["id"] == "coverage_on_service_date"), {})
        return "md", "ineligible", [{"id": "eligible", "pass": False, "detail": e.get("detail") or "member not eligible"}]
    return None


def build_request(f, ctx):
    crit = ctx.criteria or []
    return {
        "model": MODEL,
        "state": {
            "service": f.get("service") or f.get("cpt"), "policy": (f.get("policy") or {}).get("policy_id"),
            "review_type": "expedited" if f.get("urgent") else "standard",
            "administrative_edits": [f"{e['id']}: {'pass' if e['pass'] else 'FAIL'} - {e['detail']}" for e in f["edits"]],
            "criteria": [f"{c['id']} {c['text']}: {c['status']} (confidence {c['confidence']:.2f}; evidence {c['citation'] or 'none'})"
                         for c in crit],
            "provider": f"{(f.get('provider') or {}).get('name')}; gold card {bool((f.get('provider') or {}).get('gold_card'))}",
        },
        "questions": {
            "route": {"type": "choice",
                      "instructions": "Can this prior authorization be approved without a clinical reviewer?",
                      "criteria": {"auto": "Every policy criterion is met by cited evidence and every administrative edit passes",
                                   "review": "A criterion is unclear, unsupported or not met, or an edit fails; a clinician should review"}},
            "adverse_risk": {"type": "noul",
                             "instructions": "The submitted evidence shows the request does not meet the medical policy."},
        },
    }


def decide(f, ctx):
    """(probs | None, latency_ms, path, raw | error)."""
    url, headers = gateway_url(), auth_headers()
    if not url or not headers:
        return None, 0, "gate_only", "AI Gateway URL or credentials not configured"
    body = build_request(f, ctx)
    t0 = time.perf_counter()
    try:
        r = _client.post(url, json=body, headers={**headers, "Content-Type": "application/json", "Accept": "application/json"})
        ms = round((time.perf_counter() - t0) * 1000)
        if r.status_code != 200:
            return None, ms, "gate_only", f"AI Gateway {r.status_code}: {r.text[:200]}"
        raw = r.json()
        a = raw.get("answers") or {}
        probs = {k: float(v) for k, v in (a.get("route", {}).get("probabilities") or {}).items()}
        if not probs:
            return None, ms, "gate_only", "response missing route probabilities"
        if "adverse_risk" in a:
            probs["adverse"] = float(a["adverse_risk"].get("noul", 0.0))
        return probs, ms, "rest", raw
    except httpx.HTTPError as e:
        return None, round((time.perf_counter() - t0) * 1000), "gate_only", f"{type(e).__name__}: {e}"


def gate(f, ctx, probs):
    """Deterministic routing. md when a denial or modification may be needed; auto only if every check passes."""
    s = ctx.score or {}
    p = f.get("provider") or {}
    thr = float(steps.cfg("auto_threshold", 0.5))
    exempt = bool(steps.cfg("gold_card_exempt", True)) and p.get("gold_card")
    soft = [e for e in f["edits"] if not e["pass"] and not e["hard"]]
    p_auto, p_adv = (probs or {}).get("auto"), (probs or {}).get("adverse")
    met_detail = f"{s.get('met', 0)}/{s.get('total', 0)} criteria met with cited evidence (confidence >= {s.get('min_confidence', 0.7)})"
    nm_detail = (f"{s.get('not_met')} criterion(s) contradicted by the evidence" if s.get("not_met") else "no criterion contradicted")
    if p_adv is not None:
        nm_detail += f" (model adverse risk {p_adv:.2f}; rule decides)"
    pol = (f.get("policy") or {}).get("policy_id")
    floor = (steps.cfg("policy_review_level", {}) or {}).get(pol)
    checks = [
        {"id": "eligible", "pass": bool(f.get("eligible")), "detail": "coverage in force on the service date"},
        {"id": "admin_edits", "pass": not f["hard_fails"],
         "detail": "all administrative edits pass" if not f["hard_fails"] else "; ".join(e["detail"] for e in f["hard_fails"])},
        {"id": "criteria_met", "pass": bool(s.get("all_met")) or bool(exempt),
         "detail": met_detail + (" - gold-card exemption applies" if exempt and not s.get("all_met") else "")},
        {"id": "none_contradicted", "pass": not s.get("not_met"), "detail": nm_detail},
        {"id": "within_policy_limits", "pass": not soft, "detail": "; ".join(e["detail"] for e in soft) or "units within policy limits"},
        {"id": "policy_review_level", "pass": not floor,
         "detail": f"{pol} requires at least {LEVEL_NAME.get(floor, floor)} review (UM_CONFIG)" if floor
         else "no minimum review level for this policy"},
        {"id": "model_confidence", "pass": p_auto is not None and p_auto >= thr,
         "detail": "decision model unavailable" if p_auto is None else f"p(auto) = {p_auto:.2f} (threshold {thr})"},
    ]
    lane = "md" if (s.get("not_met") or soft) else ("auto" if all(c["pass"] for c in checks) else "nurse")
    if floor and RANK.get(floor, 0) > RANK[lane]:
        lane = floor
    return lane, checks
