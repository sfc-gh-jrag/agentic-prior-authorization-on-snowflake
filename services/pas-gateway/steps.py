"""AuthContext (rides along on every lane hand-off) and the shared UM steps.

Pattern from the provider hub: the agent recommends, the hub validates, SQL scores. The criteria agent returns a
verdict per policy criterion with a citation into the submission; the hub drops citations that don't point at
evidence the provider actually sent; AI.UM_CRITERIA_SCORE decides what counts as met (versioned threshold).
"""
import hashlib
import json
import time
from dataclasses import asdict, dataclass, field

import agents as A
import facts as F
from db import DB, auth_row, dumps, emit, jload, pg_exec, sf_rows

_cfg = {"t": 0, "v": None}


def config(fresh=False):
    """AI.UM_CONFIG as {key: value, 'version': ...}; cached 5 minutes."""
    if fresh or not _cfg["v"] or time.time() - _cfg["t"] > 300:
        rows = sf_rows(f"SELECT KEY, VALUE, VERSION FROM {DB}.AI.UM_CONFIG")
        v = {r["KEY"]: jload(r["VALUE"]) for r in rows}
        v["version"] = max((r["VERSION"] for r in rows), default="default")
        _cfg.update(t=time.time(), v=v)
    return _cfg["v"]


def cfg(key, default=None):
    try:
        return config().get(key, default)
    except Exception:  # noqa: BLE001 - config table unreachable: fall back to safe defaults
        return default


@dataclass
class AuthContext:
    auth_id: str
    facts: dict = field(default_factory=dict)
    criteria: list = field(default_factory=list)       # agent verdicts after hub validation
    score: dict = field(default_factory=dict)          # AI.UM_CRITERIA_SCORE output
    summary: str = ""
    evidence_fp: str = ""                              # criteria graded against this evidence
    attempts: list = field(default_factory=list)       # lane outcomes, carried up the ladder
    notes: list = field(default_factory=list)          # nurse notes / referral reasons
    rfi: list = field(default_factory=list)            # requests for information sent [{seq, items, at}]
    draft: dict = field(default_factory=dict)          # physician's draft determination

    @classmethod
    def load(cls, auth_id):
        r = auth_row(auth_id)
        if not r:
            return None
        d = jload(r.get("context")) or {}
        return cls(auth_id=auth_id, **{k: v for k, v in d.items() if k in cls.__dataclass_fields__ and k != "auth_id"})

    def save(self):
        d = asdict(self)
        d.pop("auth_id")
        pg_exec("UPDATE um.auth_request SET context=%s::jsonb WHERE auth_id=%s", (dumps(d), self.auth_id))

    def names(self):
        r = auth_row(self.auth_id) or {}
        return tuple(n for n in [r.get("member_name")] if n)

    def handoff(self):
        """What a receiving lane is given (also recorded on the hand-off event)."""
        return {"attempts": self.attempts, "notes": self.notes[-5:], "score": self.score,
                "criteria": [{k: c.get(k) for k in ("id", "status", "citation", "confidence")} for c in self.criteria],
                "rfi_rounds": len(self.rfi)}


def evidence_fp(f):
    return hashlib.sha256(json.dumps(f.get("evidence"), sort_keys=True, default=str).encode()).hexdigest()[:16]


def refresh_facts(ctx):
    """Re-read the bundle and the plan's data for the current submission."""
    r = auth_row(ctx.auth_id)
    req = F.parse_bundle(jload(r["bundle"]))
    ctx.facts = F.load(ctx.auth_id, req)
    return ctx.facts


def _prompt(f):
    pol = f["policy"] or {}
    crit = "\n".join(f"{c['id']}: {c['text']}" for c in pol.get("criteria") or [])
    return (f"Medical policy {pol.get('policy_id')} v{pol.get('version')} - {pol.get('title')} (CPT {f['cpt']}).\n"
            f"CRITERIA\n{crit}\n\n"
            f"REQUEST: {f.get('service') or f['cpt']}, {f.get('units')} unit(s), service {f.get('start')} to {f.get('end')}, "
            f"diagnosis {', '.join(f.get('dx') or [])}"
            + (f"\nFOLLOW-UP SUBMISSION answering the plan's request: {f['response_to']}" if f.get("response_to") else "")
            + f"\n\nSUBMITTED EVIDENCE (cite the ref before the bar)\n{F.evidence_text(f)}\n\n"
            "Grade every criterion. Return only the JSON described in your instructions.")


def _validate(verdicts, f):
    """Hub check on the agent's output: one verdict per policy criterion, citations only to evidence actually sent."""
    refs = {e["ref"] for e in f["evidence"]}
    ids = [c["id"] for c in (f["policy"] or {}).get("criteria") or []]
    by_id, dropped = {}, []
    for v in verdicts or []:
        if not isinstance(v, dict) or v.get("id") not in ids or v["id"] in by_id:
            continue
        cit = v.get("citation")
        cits = [c.strip() for c in (cit if isinstance(cit, list) else str(cit or "").split(",")) if c and str(c).strip()]
        ok = [c for c in cits if c in refs]
        if cits and not ok:
            dropped.append(f"{v['id']}: {', '.join(cits)}")
        try:
            conf = max(0.0, min(1.0, float(v.get("confidence") or 0)))
        except (TypeError, ValueError):
            conf = 0.0
        status = v.get("status") if v.get("status") in ("met", "not_met", "unclear") else "unclear"
        by_id[v["id"]] = {"id": v["id"], "status": status, "citation": ", ".join(ok) or None,
                          "quote": (v.get("quote") or "")[:400], "confidence": conf, "why": (v.get("why") or "")[:500],
                          "text": next((c["text"] for c in f["policy"]["criteria"] if c["id"] == v["id"]), "")}
    return [by_id.get(i) or {"id": i, "status": "unclear", "citation": None, "quote": "", "confidence": 0.0,
                             "why": "not graded", "text": next(c["text"] for c in f["policy"]["criteria"] if c["id"] == i)}
            for i in ids], dropped


def score(ctx):
    """Deterministic: AI.UM_CRITERIA_SCORE over the validated verdicts with the configured confidence threshold."""
    mc = float(cfg("min_criterion_confidence", 0.7))
    r = sf_rows(f"SELECT {DB}.AI.UM_CRITERIA_SCORE(PARSE_JSON(%s), PARSE_JSON(%s), %s) S",
                [dumps(ctx.criteria), dumps((ctx.facts.get("policy") or {}).get("criteria") or []), mc])
    s = jload(r[0]["S"]) if r else {}
    s["all_met"] = bool(s.get("total")) and s.get("met") == s.get("total")
    s["min_confidence"] = mc
    ctx.score = s
    return s


def criteria(ctx, stage, *, force=False, actor=None):
    """Grade the policy criteria against the submission. Reused when the evidence hasn't changed."""
    f = ctx.facts
    if not f.get("policy"):
        ctx.criteria, ctx.score = [], {"total": 0, "met": 0, "not_met": 0, "unclear": 0, "all_met": False}
        emit(ctx.auth_id, stage, "criteria", "step", "system", summary=f"No medical policy on file for CPT {f.get('cpt')}",
             names=ctx.names())
        return ctx.score
    fp = evidence_fp(f)
    if ctx.criteria and ctx.evidence_fp == fp and not force:
        emit(ctx.auth_id, stage, "criteria", "step", "system",
             summary=f"Criteria reused (submission unchanged): {ctx.score.get('met')}/{ctx.score.get('total')} met",
             names=ctx.names())
        return ctx.score
    res = A.call(A.CRITERIA, _prompt(f))
    ctx.criteria, dropped = _validate((res["json"] or {}).get("criteria"), f)
    ctx.summary = (res["json"] or {}).get("summary") or ctx.summary
    ctx.evidence_fp = fp
    s = score(ctx)
    cites = sorted({c for v in ctx.criteria for c in (v["citation"] or "").split(", ") if c})
    emit(ctx.auth_id, stage, "criteria", "tool_call", actor or "criteria-agent", agent_fqn=A.CRITERIA,
         duration_ms=res["ms"], tokens=res["tokens"], credits_est=res["credits"], usage=res.get("usage"), tool=", ".join(res["tools"][:3]) or None,
         summary=f"Criteria {s.get('met')}/{s.get('total')} met"
                 + (f", {s.get('not_met')} not met" if s.get("not_met") else "")
                 + (f", {s.get('unclear')} unclear" if s.get("unclear") else ""),
         why="; ".join(f"{v['id']} {v['status']}{' (' + v['citation'] + ')' if v['citation'] else ''}: {v['why'][:120]}"
                       for v in ctx.criteria)
             + (f" | citations dropped (not in the submission): {'; '.join(dropped)}" if dropped else ""),
         citations=cites, context={"score": s},
         payload={"prompt": res["prompt"], "json": res["json"], "text": res["text"], "tool_uses": res["tool_uses"],
                  "validated": ctx.criteria, "score": s, "dropped_citations": dropped},
         versions={"policy": f"{f['policy']['policy_id']} v{f['policy']['version']}", "rubric": cfg("rubric_version", "um-r1"),
                   "config": cfg("version", "default"), "score_fn": "AI.UM_CRITERIA_SCORE"},
         names=ctx.names())
    return s


def brief(ctx):
    """Deterministic one-paragraph case brief for reviewers (no LLM)."""
    f = ctx.facts
    p = f.get("provider") or {}
    fails = [e["detail"] for e in f.get("hard_fails") or []]
    return (f"{f.get('service') or f.get('cpt')} x{f.get('units')} for dx {', '.join(f.get('dx') or [])}; "
            f"{'expedited' if f.get('urgent') else 'standard'} review. Requesting provider {p.get('name') or p.get('npi')}"
            f"{' (gold card)' if p.get('gold_card') else ''}. "
            + (f"Administrative edits failing: {'; '.join(fails)}. " if fails else "Administrative edits clean. ")
            + (f"Criteria {ctx.score.get('met')}/{ctx.score.get('total')} met." if ctx.score.get("total") else ""))


def unmet(ctx):
    return [c for c in ctx.criteria if c["status"] != "met" or not c["citation"]
            or c["confidence"] < float(ctx.score.get("min_confidence") or 0.7)]
