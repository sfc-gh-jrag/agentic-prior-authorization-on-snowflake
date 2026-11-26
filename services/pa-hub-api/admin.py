"""Admin endpoints: Reset (provider + payer) and Demo mode controls. Mounted by app.py.

Reset = Snowflake WORKFLOW.RESET_DEMO() + Postgres pa.reset_demo() + LangGraph checkpoint tables
+ Interactive agent threads tagged origin_application='pa-hub' + payer /admin/reset (shared token).
Idempotent; the UI asks for confirmation and sends {"confirm": "RESET"}.
"""
import asyncio
import os

import httpx
from fastapi import HTTPException, Request

import agents as A
import demo
from db import DB, jload, pg_exec, sf_rows

CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


def reset(include_payer=True):
    demo.stop()
    out = {}
    r = sf_rows(f"CALL {DB}.WORKFLOW.RESET_DEMO()")
    __import__("steps").clear_findings()
    out["snowflake"] = jload(list(r[0].values())[0]) if r else None
    pg_exec("SELECT pa.reset_demo()")
    for t in CHECKPOINT_TABLES:
        pg_exec(f"DO $$ BEGIN IF to_regclass('public.{t}') IS NOT NULL THEN TRUNCATE public.{t}; END IF; END $$")
    out["postgres"] = "truncated"
    out["agent_threads_deleted"] = A.delete_pa_threads()
    if include_payer and os.environ.get("PAYER_PAS_URL"):
        try:
            from app import payer_auth   # same cross-account auth as the outbox relay
            resp = httpx.post(os.environ["PAYER_PAS_URL"].rstrip("/") + "/admin/reset", timeout=60,
                              headers={"Authorization": payer_auth(), "X-PA-Token": os.environ.get("PAS_SHARED_TOKEN", "")})
            out["payer"] = resp.json() if resp.status_code == 200 else f"{resp.status_code}: {resp.text[:200]}"
        except Exception as e:
            out["payer"] = f"error: {e}"
    return out


def mount(app, require_admin):
    @app.post("/api/admin/reset")
    async def admin_reset(req: Request):
        require_admin(req)
        b = await req.json() if (await req.body()) else {}
        if b.get("confirm") != "RESET":
            raise HTTPException(400, 'send {"confirm": "RESET"} to reset all demo state')
        return await asyncio.to_thread(reset, b.get("include_payer", True))

    @app.get("/api/admin/demo")
    def demo_status():
        return demo.status()

    @app.post("/api/admin/demo")
    async def demo_ctl(req: Request):
        require_admin(req)
        b = await req.json() if (await req.body()) else {}
        action = b.get("action", "status")
        if action == "start":
            return demo.start(b.get("interval_s"), b.get("speed"), b.get("persona"))
        if action == "burst":    # each template once, then stop
            return demo.burst(b.get("persona"))
        if action == "stop":
            return demo.stop()
        if action == "configure":
            return demo.configure(b.get("interval_s"), b.get("speed"), b.get("persona"))
        if action == "launch":   # one-off arrival of a chosen template
            tpl = b.get("template") or demo.SCRIPT[0][0]
            label = dict(demo.SCRIPT).get(tpl, "manual")
            if not demo.S["batch"]:
                demo.S["batch"] = "demo-manual"
            return await asyncio.to_thread(demo.launch_one, tpl, label)
        if action == "record":
            return {"trace": await asyncio.to_thread(demo.record, b["case_id"])}
        return demo.status()
