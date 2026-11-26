"""Supervised lane: LangGraph with a PostgresSaver checkpointer on Snowflake Postgres.

coverage -> evidence -> critic -> ask_review -> review (interrupt) --approve--> ask_cosign -> cosign (interrupt) --sign--> release
                                                                  --refine---> evidence (affected items only, cap 3)
                                                                  --handoff/cancel--> END (controller dispatches)
Side effects live in the ask_* nodes, never in the interrupting node (LangGraph re-runs that node on resume).
"""
from typing import Optional, TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

import release
import steps
from db import DB, close_task, emit, open_task, pg_dsn, pg_exec, pg_one, set_case, sf_rows

MAX_REFINES = 3


class S(TypedDict, total=False):
    case_id: str
    decision: dict
    note: Optional[str]
    targets: list        # item ids the reviewer flagged on refine (re-asked even if answered)
    refines: int
    outcome: str          # released | handoff | cancelled | blocked


def _ctx(st):
    return steps.CaseContext.load(st["case_id"])


def n_coverage(st):
    ctx = _ctx(st)
    if not ctx.criteria:
        steps.coverage(ctx, "sup")
        ctx.save()
    return {}


def n_evidence(st):
    ctx = _ctx(st)
    facts = steps.facts(ctx.order_id)
    items = ctx.open_items(facts)
    # On escalation the Automated lane already produced cited answers (stored in ctx.answers and the overlay).
    # Only re-ask items that are still unanswered/uncited — the whole point of the escalation.
    have = {a.get("id") for a in ctx.answers if a.get("citation") and a.get("answer") not in (None, "unknown")}
    items = [i for i in items if i["item_id"] not in have]
    targets = set(st.get("targets") or [])
    if targets:   # refine: re-ask open items plus every item the reviewer flagged, answered or not
        have_open = {i["item_id"] for i in items}
        items += [i for i in facts["items"] if i["item_id"] in targets and i["item_id"] not in have_open]
    if st.get("note"):
        ctx.reviewer_notes.append(st["note"] + (f" [items: {', '.join(sorted(targets))}]" if targets else ""))
    if items:
        steps.evidence(ctx, "sup", items, note=st.get("note"))
    else:
        emit(ctx.case_id, "sup", "evidence", "step", "system", summary="All items cited from prior lane; no evidence call needed",
             names=ctx.names())
    ctx.save()
    return {"note": None, "targets": []}


def n_critic(st):
    ctx = _ctx(st)
    steps.critic(ctx, "sup", via_edge="refine" if st.get("refines") else None)
    ctx.save()
    return {}


def n_ask_review(st):
    ctx = _ctx(st)
    gate = ctx.gate
    set_case(ctx.case_id, status="AWAITING_COORDINATOR")
    open_task(ctx.case_id, "approve", "coordinator",
              {"readiness": gate.get("readiness"), "blocking": gate.get("blocking"), "gaps": steps.gaps_text(gate, ctx)})
    emit(ctx.case_id, "sup", "review", "handoff", "system", summary="Waiting for coordinator review",
         context={"gate": gate}, names=ctx.names())
    return {}


def n_review(st):
    d = interrupt({"case_id": st["case_id"], "await": "coordinator"})
    return {"decision": d}


def r_review(st):
    a = (st.get("decision") or {}).get("action")
    if a == "approve":
        return "ask_cosign"
    if a == "refine":
        return "refine" if st.get("refines", 0) < MAX_REFINES else "handoff"
    return "end"


def n_refine(st):
    d = st["decision"]
    pg_exec("UPDATE pa.pa_case SET sendback_count = sendback_count + 1 WHERE case_id=%s", (st["case_id"],))
    return {"note": d.get("comment"), "targets": d.get("items") or [], "refines": st.get("refines", 0) + 1}


def n_handoff(st):
    return {"outcome": "handoff"}


def n_end(st):
    a = (st.get("decision") or {}).get("action")
    return {"outcome": {"handoff": "handoff", "cancel": "cancelled"}.get(a, "cancelled")}


def n_ask_cosign(st):
    ctx = _ctx(st)
    set_case(ctx.case_id, status="AWAITING_COSIGN")
    claims = [{"id": c.get("id"), "met": c.get("met"), "citation": c.get("citation"), "reason": c.get("reason")}
              for c in ctx.critic.get("criteria", [])]
    open_task(ctx.case_id, "cosign", "clinician", {"claims": claims})
    emit(ctx.case_id, "sup", "cosign", "handoff", "system", summary="Coordinator approved; waiting for clinician co-sign",
         names=ctx.names())
    return {}


def n_cosign(st):
    d = interrupt({"case_id": st["case_id"], "await": "clinician"})
    return {"decision": d}


def r_cosign(st):
    a = (st.get("decision") or {}).get("action")
    return "release" if a == "cosign" else ("refine" if a == "return" else "end")


def n_release(st):
    ctx = _ctx(st)
    r = release.release(ctx, lane="sup", approvals={"approve": True, "cosign": True})
    return {"outcome": "released" if r["released"] else "blocked"}


def r_release(st):
    return END if st.get("outcome") == "released" else "ask_review"


def build():
    g = StateGraph(S)
    for name, fn in [("coverage", n_coverage), ("evidence", n_evidence), ("critic", n_critic),
                     ("ask_review", n_ask_review), ("review", n_review), ("refine", n_refine),
                     ("handoff", n_handoff), ("end", n_end), ("ask_cosign", n_ask_cosign),
                     ("cosign", n_cosign), ("release", n_release)]:
        g.add_node(name, fn)
    g.add_edge(START, "coverage")
    g.add_edge("coverage", "evidence")
    g.add_edge("evidence", "critic")
    g.add_edge("critic", "ask_review")
    g.add_edge("ask_review", "review")
    g.add_conditional_edges("review", r_review, ["ask_cosign", "refine", "handoff", "end"])
    g.add_edge("refine", "evidence")
    g.add_edge("handoff", END)
    g.add_edge("end", END)
    g.add_edge("ask_cosign", "cosign")
    g.add_conditional_edges("cosign", r_cosign, ["release", "refine", "end"])
    g.add_conditional_edges("release", r_release, [END, "ask_review"])
    return g


_graph = None


def graph():
    global _graph
    if _graph is None:
        pool = ConnectionPool(pg_dsn(), max_size=4, open=True,
                              kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        saver = PostgresSaver(pool)
        saver.setup()
        _graph = build().compile(checkpointer=saver)
    return _graph


def _thread(case_id):
    """Active Supervised thread. Each PAS round (initial build, then each payer info request) gets its own thread."""
    r = pg_one("SELECT run_id FROM pa.pa_case WHERE case_id=%s", (case_id,))
    rid = (r or {}).get("run_id") or ""
    return rid if rid.startswith(f"sup:{case_id}") else f"sup:{case_id}"


def _cfg(case_id, thread=None):
    return {"configurable": {"thread_id": thread or _thread(case_id)}}


def start(case_id, note=None, targets=None, round_no=None):
    """Start a Supervised run. note/targets seed the first evidence pass (used when the payer asks for more info)."""
    thread = f"sup:{case_id}" + (f":r{round_no}" if round_no and round_no > 1 else "")
    set_case(case_id, status="BUILDING", run_id=thread)
    return graph().invoke({"case_id": case_id, "refines": 0, "note": note, "targets": targets or []}, _cfg(case_id, thread))


def resume(case_id, decision):
    kind = {"approve": "approve", "refine": "approve", "handoff": "approve", "cancel": "approve",
            "cosign": "cosign", "return": "cosign"}[decision["action"]]
    close_task(case_id, kind, decision.get("by", "user"))
    return graph().invoke(Command(resume=decision), _cfg(case_id))


def waiting_on(case_id):
    """Which interrupt the case is parked at: 'coordinator' | 'clinician' | None."""
    snap = graph().get_state(_cfg(case_id))
    for t in snap.tasks or []:
        for i in t.interrupts or []:
            return (i.value or {}).get("await")
    return None
