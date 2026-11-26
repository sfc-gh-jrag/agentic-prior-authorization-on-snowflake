"""Thin wrapper over the Cortex Agent SDK: specialist calls, managed CoCo runs, Interactive conversations.

Auth: SPCS session token on the internal host inside the container; PAT locally (SNOWFLAKE_PAT, or the
`token` of SNOW_CONNECTION in ~/.snowflake/connections.toml). Every specialist call returns the parsed
JSON plus the numbers the event log records (duration, tokens, tool calls).
"""
import json
import os
import random
import time
import tomllib

from snowflake.cortex.agents.api import CortexAgentClient
from snowflake.cortex.agents.auth import OAuthAuth, PatAuth
from snowflake.cortex.agents.views import AgentResponseView

import ai_usage
from db import DB, IN_SPCS, env

COVERAGE = f"{DB}.AI.PA_COVERAGE_RULES_AGENT"
EVIDENCE = f"{DB}.AI.PA_EVIDENCE_AGENT"
CRITIC = f"{DB}.AI.PA_PACKET_CRITIC_AGENT"
COORDINATOR = f"{DB}.AI.PA_COORDINATOR_AGENT"
# Rough credits per 1M tokens for the estimate shown in Technical mode (not a bill).
CREDITS_PER_MTOK = float(env("CREDITS_PER_MTOK", "2.2"))
ORIGIN = "pa-hub"

_client = None


def client():
    global _client
    if _client is None:
        if IN_SPCS:
            _client = CortexAgentClient(base_url=f"https://{os.environ['SNOWFLAKE_HOST']}",
                                        auth=OAuthAuth(lambda: open("/snowflake/session/token").read().strip()))
        else:
            pat = os.environ.get("SNOWFLAKE_PAT")
            conn = env("SNOW_CONNECTION", required=not pat)
            cfg = {} if pat else tomllib.load(open(os.path.expanduser("~/.snowflake/connections.toml"), "rb"))[conn]
            _client = CortexAgentClient(account=env("SNOWFLAKE_ACCOUNT") or cfg["account"], auth=PatAuth(pat or cfg["token"]))
    return _client


def extract_json(text):
    """Last JSON object in an agent's text (fences stripped). {} if none."""
    if not text:
        return {}
    t = text.strip()
    if "```" in t:
        blocks = [b.split("\n", 1)[1] if "\n" in b else b for b in t.split("```")[1::2]]
        t = blocks[-1] if blocks else t
    s, e = t.find("{"), t.rfind("}")
    if s < 0:
        return {}
    try:
        return json.loads(t[s:e + 1])
    except json.JSONDecodeError:
        return {}


def usage_tokens(usage):
    n = 0
    for u in (usage or {}).get("tokens_consumed", []):
        n += (u.get("input_tokens") or {}).get("total", 0) + (u.get("output_tokens") or {}).get("total", 0)
    return n


def credits(tokens):
    return round((tokens or 0) / 1e6 * CREDITS_PER_MTOK, 5)


class AgentResult(dict):
    """{json, text, ms, tokens, credits, tools, attempts, agent}"""


def call(agent_fqn, prompt, *, retries=2):
    """Run one specialist agent synchronously. Raises after retries are exhausted."""
    db, sch, name = agent_fqn.split(".")
    body = {"messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]}
    last = None
    for attempt in range(retries + 1):
        t0 = time.perf_counter()
        try:
            v = AgentResponseView.from_stream(client().agent.stream_data(body, database=db, schema=sch, name=name))
            text = v.text or ""
            tok = usage_tokens(v.usage)
            usage = ai_usage.parse(v.usage, getattr(v, "request_id", None))
            tools = []
            for u in v.tool_uses or []:
                tu = u.get("tool_use", u) if isinstance(u, dict) else {}
                tools.append(tu.get("name") or tu.get("type") or "tool")
            return AgentResult(json=extract_json(text), text=text, ms=round((time.perf_counter() - t0) * 1000),
                               tokens=tok, credits=usage["credits"] if usage["total"] else credits(tok), usage=usage, tools=tools, attempts=attempt + 1, agent=agent_fqn,
                               prompt=prompt, tool_uses=list(v.tool_uses or []))   # kept for the audit trail
        except Exception as e:  # transient API / budget errors: back off and retry
            last = e
            time.sleep(min(8, 1.5 * 2 ** attempt) + random.random())
    raise RuntimeError(f"{agent_fqn} failed after {retries + 1} attempts: {last}")


def coding_agent_stream(body):
    return client().coding_agent.stream(body)


def _spec(agent_fqn):
    db, sch, name = agent_fqn.split(".")
    return {"type": "data", "spec": {"database": db, "schema": sch, "name": name}}


def new_conversation(agent_fqn):
    from snowflake.cortex.agents.conversation import ConversationsResource
    return ConversationsResource(client()).create(agent=_spec(agent_fqn), origin_application=ORIGIN)


def attach_conversation(thread_id, agent_fqn):
    from snowflake.cortex.agents.conversation import ConversationsResource
    return ConversationsResource(client()).attach(thread_id, agent=_spec(agent_fqn))


def delete_pa_threads():
    """Reset: remove Interactive threads this app created."""
    n = 0
    try:
        for t in client().threads.list(origin_application=ORIGIN, page_size=100):
            tid = t.get("thread_id") if isinstance(t, dict) else getattr(t, "thread_id", None)
            if tid:
                client().threads.delete(tid)
                n += 1
    except Exception as e:
        print("thread cleanup:", e, flush=True)
    return n
