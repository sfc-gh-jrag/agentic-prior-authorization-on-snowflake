"""API smoke test against real Snowflake + a scratch Postgres (no payer). Fix/no-PA paths only: no LLM lanes.

    cd services/pa-hub-api && <PG_* / SNOW_CONNECTION env> python smoke_api.py
"""
import time

from fastapi.testclient import TestClient

import app as A

c = TestClient(A.app)
print("health", c.get("/healthz").json()["orchestrator"])
print("reset w/o confirm:", c.post("/api/admin/reset", json={}).status_code)
r = c.post("/api/admin/reset", json={"confirm": "RESET", "include_payer": False}).json()
print("reset:", {k: r[k] for k in r if k != "snowflake"}, (r.get("snowflake") or {}).get("ok"))
print("tasks:", c.get("/api/tasks").json()["counts"])
s = c.get("/api/admin/demo").json()
print("demo status:", {k: s[k] for k in ("running", "interval_s", "speed", "persona", "replay")})
f = c.post("/api/admin/demo", json={"action": "launch", "template": "ORD-90003"}).json()
n = c.post("/api/admin/demo", json={"action": "launch", "template": "ORD-95106"}).json()
print("launched:", f["case_id"], n["case_id"])
time.sleep(25)
for cid in (f["case_id"], n["case_id"]):
    d = c.get(f"/api/cases/{cid}").json()
    print(cid, d["case"]["order_id"], d["case"]["status"], d["case"]["lane"], [t["kind"] for t in d["tasks"]])
    print("  events:", [(e["stage"], e["node"], e["kind"]) for e in c.get(f"/api/cases/{cid}/events").json()])
print("tasks:", c.get("/api/tasks").json()["counts"])
print("kpis:", c.get("/api/metrics").json()["kpis"])
print("case metrics:", c.get(f"/api/cases/{f['case_id']}/metrics").json()["business"])
print("review on non-sup case ->", c.post(f"/api/cases/{f['case_id']}/review", json={"action": "approve"}).status_code)
print("bad action ->", c.post(f"/api/cases/{f['case_id']}/review", json={"action": "x"}).status_code)
print("cases:", len(c.get("/api/cases").json()),
      "| ehr orders with a case:", sum(1 for o in c.get("/api/ehr/orders").json() if o["CASE_ID"]))
