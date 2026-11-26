"""Payer demo mode: a burst of PAS requests through the same door ($submit -> controller.receive), and a clearly
labelled persona that acts on UM tasks after a delay. Off by default; the presenter turns it on in the Admin menu.

Persona (actors end in "(demo)" so metrics and the audit trail show they were scripted):
  R. Okafor RN (demo)   nurse review: requests information once on therapy episodes (REH-03), then approves;
                        otherwise approves when nothing is contradicted and edits are clean, else refers.
  Dr. L. Chen (demo)    physician review: oncology (ONC-19) is approved with changes (initial 12 weeks, re-review
                        with response imaging); otherwise takes the agent's first proposal the gate would pass.
The persona stands back on any auth request a person has acted on in the last 3 minutes.
Payer-only demo auth requests (provider case PAYER-DEMO-*) aren't sent to the provider; a provider simulator answers the
plan's request for information with a follow-up submission, so every path completes without the provider side.
"""
import json
import random
import threading
import time
import uuid

import controller
import lane_md
import steps
from db import DB, auth_row, emit, env, jload, pg_exec, pg_one, sf_rows

NURSE, MD = "R. Okafor RN (demo)", "Dr. L. Chen (demo)"
DEMO_PREFIX = "PAYER-DEMO-"
SCRIPT = [("93306", "clean echo -> Auto (L0)"), ("72148", "gold-card lumbar MRI -> Auto (L0)"),
          ("97110", "PT episode -> nurse requests information -> follow-up -> nurse approves"),
          ("J9271", "pembrolizumab, expedited -> physician approves with changes")]
S = {"running": False, "persona": env("DEMO_PERSONA", "1") == "1", "mode": None, "batch": None, "launched": 0,
     "log": [], "speed": 1, "persona_alive": False}


def _log(m):
    S["log"] = (S["log"] + [f"{time.strftime('%H:%M:%S')} {m}"])[-40:]
    print("demo:", m, flush=True)


def status():
    inflight = pg_one("""SELECT count(*) AS n FROM um.auth_request WHERE demo_batch IS NOT NULL
                         AND status NOT IN ('APPROVED','MODIFIED','DENIED','WITHDRAWN','ERROR')""") or {}
    return {**{k: v for k, v in S.items() if k != "persona_alive"}, "in_flight": inflight.get("n", 0),
            "templates": [{"cpt": c, "label": l} for c, l in SCRIPT]}


def configure(persona=None, speed=None):
    if persona is not None:
        S["persona"] = bool(persona)
        if S["persona"]:
            threading.Thread(target=_persona, daemon=True).start()
    if speed:
        S["speed"] = max(1, int(speed))
    return status()


def _bundle(cpt, case, seq=1, extra=None, response_to=None):
    r = sf_rows(f"SELECT BUNDLE FROM {DB}.WORKFLOW.DEMO_FIXTURE WHERE CPT = %s ORDER BY CAPTURED_AT DESC LIMIT 1", [cpt])
    if not r:
        raise ValueError(f"no demo fixture for CPT {cpt} (WORKFLOW.DEMO_FIXTURE)")
    b = jload(r[0]["BUNDLE"])
    b["identifier"]["value"] = case
    b["id"] = f"pas-{case}-{seq}"
    for e in b["entry"]:
        r = e["resource"]
        if r["resourceType"] == "Claim":
            r["identifier"] = [{"system": "urn:pa-hub:case", "value": case}, {"system": "urn:pa-hub:submission", "value": str(seq)}]
            r["id"] = f"claim-{case}-{seq}"
            # fresh service window so the coverage/network edits see current dates
            today = time.strftime("%Y-%m-%d")
            it = r["item"][0]
            it["servicedPeriod"] = {"start": today, "end": time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400 * (84 if cpt in ("97110", "J9271") else 30)))}
            if response_to:
                r["extension"] = [{"url": "urn:pa-hub:response-to", "valueString": response_to}]
        if r["resourceType"] == "QuestionnaireResponse" and extra:
            r["item"] += extra
    b["meta"]["tag"] = [t if t.get("system") != "urn:pa-hub:submission" else {**t, "code": str(seq)} for t in b["meta"]["tag"]]
    return b


def _with_docs(bundle, case, cpt, seq):
    """Demo fixtures reference documents in @AUTH_DOCS/_demo/<cpt>/. Copy them into the auth request's own folder and
    point the bundle there *before* it is received, so triage and the review UI only ever see auth request-scoped links."""
    auth_id = controller.auth_id_for(case)
    try:
        sf_rows(f"COPY FILES INTO @{DB}.WORKFLOW.AUTH_DOCS/{auth_id}/s{seq}/ FROM @{DB}.WORKFLOW.AUTH_DOCS/_demo/{cpt}/")
        return json.loads(json.dumps(bundle).replace(f"AUTH_DOCS/_demo/{cpt}/", f"AUTH_DOCS/{auth_id}/s{seq}/"))
    except Exception as e:  # noqa: BLE001 - fall back to the shared fixture copy
        _log(f"{auth_id}: document copy failed ({e})")
        return bundle


def launch(cpt, batch):
    case = f"{DEMO_PREFIX}{uuid.uuid4().hex[:6].upper()}"
    r = controller.receive(_with_docs(_bundle(cpt, case), case, cpt, 1), case=case, demo_batch=batch)
    S["launched"] += 1
    _log(f"{r['auth_id']} ({cpt}) received from {case}")
    return r


def burst(persona=None):
    if S["running"]:
        raise ValueError("a burst is already running")
    if persona is not None:
        S["persona"] = bool(persona)
    S.update(running=True, mode="burst", batch=f"pd-{time.strftime('%H%M%S')}", launched=0)

    def go():
        try:
            for cpt, label in SCRIPT:
                try:
                    launch(cpt, S["batch"])
                except Exception as e:  # noqa: BLE001
                    _log(f"{cpt}: {e}")
                time.sleep(1.5)
        finally:
            S.update(running=False, mode=None)
            _log(f"burst done: {S['launched']} launched")
    threading.Thread(target=go, daemon=True).start()
    threading.Thread(target=_persona, daemon=True).start()
    return status()


# ---------------- persona ----------------
def _delay():
    return random.uniform(8, 15) / S["speed"]


def _persona():
    if S["persona_alive"]:
        return
    S["persona_alive"] = True
    seen = {}
    try:
        while S["persona"]:
            for t in pg_exec("""SELECT t.task_id, t.auth_id, t.kind FROM um.task t JOIN um.auth_request c ON c.auth_id=t.auth_id
                                WHERE t.state='open' AND t.kind IN ('nurse_review','md_review')""", fetch=True):
                key = t["task_id"]
                if key not in seen:
                    seen[key] = time.time() + _delay()
                if time.time() < seen[key] or _person_active(t["auth_id"]):
                    continue
                seen[key] = time.time() + 120      # one attempt per task every two minutes at most
                try:
                    (_nurse if t["kind"] == "nurse_review" else _physician)(t["auth_id"])
                except Exception as e:  # noqa: BLE001
                    _log(f"persona {t['auth_id']} {t['kind']}: {e}")
            _simulate_provider()
            time.sleep(2)
    finally:
        S["persona_alive"] = False


def _person_active(auth_id, seconds=180):
    return bool(pg_one("""SELECT 1 AS x FROM um.event WHERE auth_id=%s AND kind IN ('review','step','tool_call')
                          AND stage IN ('nurse','md') AND actor NOT LIKE '%%(demo)' AND actor NOT IN ('system','controller')
                          AND ts > now() - make_interval(secs => %s) LIMIT 1""", (auth_id, seconds)))


def _nurse(auth_id):
    ctx = steps.AuthContext.load(auth_id)
    c = auth_row(auth_id)
    pol = (ctx.facts.get("policy") or {}).get("policy_id")
    if pol == "REH-03" and c["submission_seq"] == 1:
        controller.nurse_action(auth_id, "request_info", NURSE,
                                "Plan of care needs baseline measures and dated goals.",
                                [{"text": "Baseline functional measures (range of motion, strength, a standardized outcome score "
                                          "such as LEFS) and measurable goals with target dates in the signed plan of care."}])
        _log(f"{auth_id}: {NURSE} requested information")
    elif not (ctx.score or {}).get("not_met") and not ctx.facts.get("hard_fails"):
        controller.nurse_action(auth_id, "approve", NURSE, "Criteria supported by the submitted documentation.")
        _log(f"{auth_id}: {NURSE} approved")
    else:
        controller.nurse_action(auth_id, "refer", NURSE, "Evidence does not clearly meet policy; physician review needed.")
        _log(f"{auth_id}: {NURSE} referred to physician")


def _physician(auth_id):
    ctx = steps.AuthContext.load(auth_id)
    seeded = pg_one("SELECT count(*) AS n FROM um.event WHERE auth_id=%s AND stage='md' AND node='chat'", (auth_id,))
    if not (seeded or {}).get("n"):
        return     # wait for the agent's opening summary
    f = ctx.facts
    if (f.get("policy") or {}).get("policy_id") == "ONC-19":
        end = time.strftime("%Y-%m-%d", time.localtime(time.mktime(time.strptime(f["start"], "%Y-%m-%d")) + 86400 * 83))
        draft = {"outcome": "modified", "units": f.get("units"), "period_end": end, "reason_code": "medical_necessity",
                 "criteria": [x["id"] for x in f["policy"]["criteria"]],
                 "rationale": "Approved for an initial 12 weeks (4 cycles). Criteria C1-C3 are met; continued therapy "
                              "requires re-review with response imaging, per ONC-19."}
    else:
        last = pg_one("""SELECT context FROM um.event WHERE auth_id=%s AND stage='md' AND node='chat' ORDER BY seq DESC LIMIT 1""",
                      (auth_id,))
        props = (jload((last or {}).get("context")) or {}).get("proposals") or []
        ok = [p for p in props if (p.get("gate") or {}).get("ok")]
        draft = ok[0] if ok else {"outcome": "approved" if not (ctx.score or {}).get("not_met") else "pended",
                                  "rationale": "Reviewed by physician; criteria supported." if not (ctx.score or {}).get("not_met")
                                  else "Please send documentation supporting the unmet criteria.",
                                  "requested": [{"text": "Documentation supporting: " + ", ".join(u["id"] for u in steps.unmet(ctx))}]}
    lane_md.set_draft(ctx, draft, MD)
    ctx = steps.AuthContext.load(auth_id)
    r = lane_md.sign(ctx, MD, "Signed after review of the criteria and submitted records.")
    _log(f"{auth_id}: {MD} signed {draft['outcome']} ({'sent' if r['sent'] else 'blocked'})")


FOLLOW_UP = {   # what the (simulated) provider sends back, by service
    "97110": ("Baseline measures and dated goals (plan of care addendum)",
              "Baseline: knee flexion 95 deg, extension lag 10 deg, quad strength 3+/5, LEFS 31/80. Goals by week 6: flexion "
              "120 deg, full extension, strength 4+/5, LEFS 60/80. Addendum signed by Dr. A. Mensah.", "Baseline LEFS 31/80; goal 60/80 by week 6"),
    "J9271": ("Performance status and resectability",
              "ECOG performance status 1 (oncology visit). Tumor board: stage IIIB, unresectable; not a candidate for "
              "definitive chemoradiation.", "ECOG 1; tumor board: unresectable"),
}


def _answer(cpt, asked):
    title, text, quote = FOLLOW_UP.get(cpt, ("Additional information", f"Requested information enclosed: {asked}", asked[:120]))
    return {"linkId": "q-followup", "text": title,
            "answer": [{"valueString": text,
                        "extension": [{"url": "http://hl7.org/fhir/us/davinci-dtr/StructureDefinition/information-origin",
                                       "extension": [{"url": "source", "valueCode": "manual"}]},
                                      {"url": "urn:pa-hub:answer-source", "valueString": "addendum",
                                       "extension": [{"url": "quote", "valueString": quote}]}]}]}


def _simulate_provider():
    """Payer-only demo auth requests: answer the plan's request for information with a follow-up submission."""
    for c in pg_exec(f"""SELECT auth_id, provider_case, cpt, submission_seq FROM um.auth_request WHERE status='PENDED_INFO'
                         AND provider_case LIKE '{DEMO_PREFIX}%%' AND updated_at < now() - interval '10 seconds'""", fetch=True):
        seq = c["submission_seq"] + 1
        det = jload((auth_row(c["auth_id"]) or {}).get("determination")) or {}
        asked = "; ".join(q.get("text") or "" for q in det.get("requested") or [])
        extra = [_answer(c["cpt"], asked)]
        try:
            b = _bundle(c["cpt"], c["provider_case"], seq=seq, extra=extra, response_to=asked)
            controller.receive(_with_docs(b, c["provider_case"], c["cpt"], seq), case=c["provider_case"])
            _log(f"{c['auth_id']}: provider (simulated) sent follow-up #{seq}")
        except Exception as e:  # noqa: BLE001
            _log(f"{c['auth_id']}: simulated follow-up failed ({e})")


def start_persona_if_enabled():
    if S["persona"]:
        threading.Thread(target=_persona, daemon=True).start()
