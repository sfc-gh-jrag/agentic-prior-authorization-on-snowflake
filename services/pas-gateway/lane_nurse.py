"""Nurse lane (L1, human in the loop): LangGraph with a PostgresSaver checkpointer on Snowflake Postgres.

prepare -> ask_review -> review (interrupt) --approve / request_info--> determine --sent--> END
                                         --refer--> END (controller escalates to the physician lane)
                                         --regrade--> prepare (re-run criteria, cap 2)
determine --blocked--> ask_review (the nurse sees why)
Side effects live in prepare / ask_review / determine, never in the interrupting node (LangGraph re-runs it on resume).
A UM nurse can approve, request information or refer; only a physician can deny or modify.
"""
from typing import Optional, TypedDict

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

import determination
import steps
from db import auth_row, close_task, emit, open_task, pg_dsn, set_auth, transition

MAX_REGRADES = 2


class S(TypedDict, total=False):
    auth_id: str
    decision: dict
    regrades: int
    blocked: Optional[list]
    outcome: str          # decided | refer | withdrawn


def _ctx(st):
    return steps.AuthContext.load(st["auth_id"])


def n_prepare(st):
    ctx = _ctx(st)
    regrade = (st.get("decision") or {}).get("action") == "regrade"
    if regrade or not ctx.criteria or ctx.evidence_fp != steps.evidence_fp(ctx.facts):
        steps.criteria(ctx, "nurse", force=regrade)
        ctx.save()
    return {"decision": None}


def n_ask_review(st):
    ctx = _ctx(st)
    c = auth_row(ctx.auth_id)
    if c["status"] != "NURSE_REVIEW":
        transition(ctx.auth_id, "NURSE_REVIEW")
    unmet = steps.unmet(ctx)
    open_task(ctx.auth_id, "nurse_review", "nurse",
              {"brief": steps.brief(ctx), "score": ctx.score, "unmet": [u["id"] for u in unmet],
               "hard_fails": [e["detail"] for e in ctx.facts.get("hard_fails") or []], "due_at": c["due_at"],
               "blocked": st.get("blocked")})
    emit(ctx.auth_id, "nurse", "review", "handoff", "system",
         summary="Waiting for UM nurse review" + (" (determination gate blocked the last decision)" if st.get("blocked") else ""),
         why=("; ".join(x["detail"] for x in st["blocked"]) if st.get("blocked") else steps.brief(ctx)),
         context={"score": ctx.score, "attempts": ctx.attempts}, names=ctx.names())
    return {}


def n_review(st):
    return {"decision": interrupt({"auth_id": st["auth_id"], "await": "nurse"})}


def r_review(st):
    a = (st.get("decision") or {}).get("action")
    if a in ("approve", "request_info"):
        return "determine"
    if a == "regrade":
        return "prepare" if st.get("regrades", 0) < MAX_REGRADES else "ask_review"
    return "end"


def n_determine(st):
    ctx = _ctx(st)
    d = st["decision"]
    det = {"outcome": "approved" if d["action"] == "approve" else "pended", "rationale": d.get("comment"),
           "requested": d.get("requested") or []}
    r = determination.determine(ctx, "nurse", det, d.get("by", "nurse"))
    if r["sent"]:
        return {"outcome": "decided", "blocked": None}
    return {"blocked": [x for x in r["checks"] if not x["pass"]], "decision": None}


def r_determine(st):
    return END if st.get("outcome") == "decided" else "ask_review"


def n_regrade_count(st):
    return {"regrades": st.get("regrades", 0) + 1}


def n_end(st):
    a = (st.get("decision") or {}).get("action")
    return {"outcome": {"refer": "refer", "withdraw": "withdrawn"}.get(a, "refer")}


def build():
    g = StateGraph(S)
    for name, fn in [("prepare", n_prepare), ("ask_review", n_ask_review), ("review", n_review), ("determine", n_determine),
                     ("regrade", n_regrade_count), ("end", n_end)]:
        g.add_node(name, fn)
    g.add_edge(START, "prepare")
    g.add_edge("prepare", "ask_review")
    g.add_edge("ask_review", "review")
    g.add_conditional_edges("review", r_review, {"determine": "determine", "prepare": "regrade", "ask_review": "ask_review", "end": "end"})
    g.add_edge("regrade", "prepare")
    g.add_conditional_edges("determine", r_determine, [END, "ask_review"])
    g.add_edge("end", END)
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


def _cfg(auth_id):
    c = auth_row(auth_id) or {}
    return {"configurable": {"thread_id": c.get("run_id") or f"nurse:{auth_id}"}}


def start(auth_id):
    c = auth_row(auth_id)
    thread = f"nurse:{auth_id}:s{c['submission_seq']}"
    set_auth(auth_id, run_id=thread)
    return graph().invoke({"auth_id": auth_id, "regrades": 0}, {"configurable": {"thread_id": thread}})


def resume(auth_id, decision):
    close_task(auth_id, "nurse_review", decision.get("by", "nurse"))
    return graph().invoke(Command(resume=decision), _cfg(auth_id))


def waiting_on(auth_id):
    snap = graph().get_state(_cfg(auth_id))
    for t in snap.tasks or []:
        for i in t.interrupts or []:
            return (i.value or {}).get("await")
    return None
