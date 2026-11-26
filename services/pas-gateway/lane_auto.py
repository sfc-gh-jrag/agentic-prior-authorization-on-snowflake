"""Auto lane (L0, human on the loop): no reviewer. It may only approve on met or gold-card-exempt criteria with clean
edits, or pend for missing administrative information. Anything the determination gate refuses stalls the lane and
the controller escalates to the nurse lane with the context carried forward."""
import determination
from db import emit, transition


def run(ctx, kind="approve"):
    transition(ctx.auth_id, "AUTO_REVIEW")
    f = ctx.facts
    if kind == "rfi_admin":
        d = {"outcome": "pended", "requested": [{"text": f"Please supply the {m}."} for m in f["completeness_missing"]],
             "rationale": "The request is incomplete: " + ", ".join(f["completeness_missing"]) + "."}
    else:
        pol = (f.get("policy") or {}).get("policy_id")
        s = ctx.score or {}
        d = {"outcome": "approved",
             "rationale": (f"Approved: all {s.get('total')} {pol} criteria met by the submitted documentation; "
                           "administrative edits clean." if s.get("all_met") else
                           f"Approved: gold-card provider ({(f.get('provider') or {}).get('name')}) with clean administrative edits; "
                           f"{pol} review exempt.")}
    emit(ctx.auth_id, "auto", "decide", "step", "auto-lane", summary=f"Auto lane proposes: {d['outcome']}", why=d["rationale"],
         names=ctx.names())
    r = determination.determine(ctx, "auto", d, "auto-lane")
    if r["sent"]:
        return "decided", r
    return "stalled", "determination gate blocked: " + "; ".join(x["detail"] for x in r["checks"] if not x["pass"])
