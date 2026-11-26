"""Helpers for install.sh. Each subcommand is one install step; all are idempotent.

  python3 lib/pa.py doctor                    prerequisite checks with a fix hint per failure
  python3 lib/pa.py state                     discover both accounts, write .state/{provider,payer}.json
  python3 lib/pa.py pg <side>                 Snowflake Postgres instance + network policy + PG_CREDS secret
  python3 lib/pa.py endpoints                 wait for both ingress URLs, record them in .state
  python3 lib/pa.py link                      cross-side identities: key pair (provider -> payer), PAT (payer -> provider)
  python3 lib/pa.py api <side> <METHOD> <path> [json]   call the app through its PA_API service function
  python3 lib/pa.py smoke [--runs N]          reset, burst the 7 demo templates, check every path
  python3 lib/pa.py status | urls
  python3 lib/pa.py pause | resume | uninstall --yes

Secrets (Postgres passwords, PATs, private keys) are written straight into Snowflake SECRETs and never printed.
"""
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / ".state"
CONF = Path(os.environ.get("PA_CONF", ROOT / "pa.conf"))
SIDES = ("payer", "provider")
DB = {"provider": "PA_PROVIDER", "payer": "PA_PAYER"}
SERVICE = {"provider": "PA_HUB_API", "payer": "PAS_GATEWAY"}
IMAGE = {"provider": "pa-hub-api", "payer": "pas-gateway"}

DEFAULTS = {
    "MODE": "two", "PROVIDER_CONNECTION": "", "PAYER_CONNECTION": "",
    "POOL_FAMILY": "CPU_X64_S", "PG_FAMILY": "STANDARD_M", "PG_STORAGE_GB": "10",
    "LLM_MODEL": "claude-sonnet-5", "DEMO_PERSONA": "1", "LOAD_CORPUS": "1",
    "IMAGE_SOURCE": "prebuilt", "IMAGE_REGISTRY": "ghcr.io/sfc-gh-jrag/agentic-prior-authorization-on-snowflake",
    "IMAGE_VERSION": "v1.0.0",
}

G, Y, R, D, B, X = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"
if not sys.stdout.isatty():
    G = Y = R = D = B = X = ""


def say(msg):
    print(f"   {msg}", flush=True)


def die(msg, hint=None):
    print(f"{R}!! {msg}{X}", file=sys.stderr)
    if hint:
        print(f"   fix: {hint}", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------- config + connections
def conf():
    c = dict(DEFAULTS)
    if CONF.exists():
        for line in CONF.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                c[k.strip()] = v.strip().strip('"')
    c.update({k: v for k, v in os.environ.items() if k in DEFAULTS and v})
    if c["MODE"] == "single":
        c["PAYER_CONNECTION"] = c["PAYER_CONNECTION"] or c["PROVIDER_CONNECTION"]
    return c


_cx = {}


def cx(side, role="ACCOUNTADMIN"):
    import snowflake.connector
    name = conf()[f"{side.upper()}_CONNECTION"]
    if not name:
        die(f"{side.upper()}_CONNECTION is not set in {CONF.name}", "run ./install.sh (the wizard writes pa.conf)")
    key = (name, role)
    if key not in _cx:
        _cx[key] = snowflake.connector.connect(connection_name=name, role=role, client_session_keep_alive=True)
    return _cx[key]


def q(side, sql, params=None, role="ACCOUNTADMIN"):
    cur = cx(side, role).cursor()
    cur.execute(sql, params)
    cols = [d[0].lower() for d in cur.description or []]
    return [dict(zip(cols, r)) for r in cur.fetchall()] if cols else []


def q1(side, sql, params=None, role="ACCOUNTADMIN"):
    rows = q(side, sql, params, role)
    return next(iter(rows[0].values())) if rows else None


def load(side):
    p = STATE / f"{side}.json"
    return json.loads(p.read_text()) if p.exists() else {}


def save(side, d):
    STATE.mkdir(exist_ok=True)
    cur = load(side)
    cur.update(d)
    (STATE / f"{side}.json").write_text(json.dumps(cur, indent=1, sort_keys=True))
    return cur


def egress_ranges(side):
    raw = json.loads(q1(side, "SELECT SYSTEM$GET_SNOWFLAKE_EGRESS_IP_RANGES()"))
    return [r["ipv4_prefix"] for r in raw]


def sqlist(vals):
    return ", ".join("'" + v.replace("'", "") + "'" for v in vals)


# ---------------------------------------------------------------- doctor
def doctor():
    import shutil
    import subprocess
    c, bad = conf(), []

    def check(ok, label, hint):
        print(f"   {G + 'ok ' + X if ok else R + 'FAIL' + X} {label}" + ("" if ok else f"\n        fix: {hint}"), flush=True)
        if not ok:
            bad.append(label)
        return ok

    check(shutil.which("snow") is not None, "Snowflake CLI (snow) on PATH",
          "pip install snowflake-cli  (or open the repo in GitHub Codespaces, where it is preinstalled)")
    dock = shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
    check(bool(dock), "Docker running (copies images into your account)",
          "start Docker Desktop (macOS: open -a Docker), or use Codespaces")
    sides = SIDES if c["MODE"] == "two" else ("provider",)
    acct = {}
    for s in sides:
        n = c[f"{s.upper()}_CONNECTION"]
        try:
            a = q(s, "SELECT CURRENT_ORGANIZATION_NAME() o, CURRENT_ACCOUNT_NAME() a, CURRENT_ACCOUNT() l, CURRENT_REGION() r")[0]
            acct[s] = a
            check(True, f"{s}: connection '{n}' as ACCOUNTADMIN ({a['o']}.{a['a']}, {a['r']})", "")
        except Exception as e:  # noqa: BLE001
            check(False, f"{s}: connection '{n}' as ACCOUNTADMIN", f"snow connection test -c {n}; the user needs the ACCOUNTADMIN role ({str(e)[:120]})")
            continue
        for label, sql, hint in [
            ("Snowpark Container Services", "SHOW COMPUTE POOLS LIMIT 1", "SPCS must be available in this account/region"),
            ("Snowflake Postgres", "SHOW POSTGRES INSTANCES", "Snowflake Postgres must be enabled in this account/region"),
            ("Cortex Agents", "SHOW AGENTS IN ACCOUNT LIMIT 1", "Cortex Agents must be available in this account"),
            (f"Cortex model {c['LLM_MODEL']}", f"SELECT AI_COMPLETE('{c['LLM_MODEL']}', 'Reply with OK')",
             "ALTER ACCOUNT SET CORTEX_ENABLED_CROSS_REGION = 'ANY_REGION'; or set LLM_MODEL in pa.conf to a model your region serves"),
        ]:
            try:
                q(s, sql)
                check(True, f"{s}: {label}", "")
            except Exception as e:  # noqa: BLE001
                check(False, f"{s}: {label}", f"{hint} ({str(e).splitlines()[0][:140]})")
    if c["MODE"] == "two" and len(acct) == 2:
        check(acct["payer"]["o"] == acct["provider"]["o"], "both accounts in the same organization (direct share)",
              "use two accounts in one org, or MODE=single")
        check(acct["payer"]["r"] == acct["provider"]["r"], "both accounts in the same region (direct share)",
              "use two accounts in one region, or MODE=single")
        check(acct["payer"]["l"] != acct["provider"]["l"], "provider and payer are different accounts",
              "point the two connections at different accounts, or set MODE=single")
    if bad:
        die(f"{len(bad)} check(s) failed", "fix the items above and re-run ./install.sh")
    print(f"   {G}all checks passed{X}")


# ---------------------------------------------------------------- state (discovery + per-side render values)
def state():
    c = conf()
    single = c["MODE"] == "single"
    info = {}
    for s in SIDES:
        a = q(s, "SELECT CURRENT_ORGANIZATION_NAME() o, CURRENT_ACCOUNT_NAME() a, CURRENT_ACCOUNT() l")[0]
        allow = json.loads(q1(s, "SELECT SYSTEM$ALLOWLIST()"))
        dep = next((h["host"] for h in allow if h.get("type") == "SNOWFLAKE_DEPLOYMENT"), None)
        info[s] = {"org": a["o"], "acct": a["a"], "locator": a["l"],
                   "ident": f"{a['o']}.{a['a']}", "url_ident": f"{a['o']}-{a['a']}".replace("_", "-"),
                   "deployment_host": dep}
    p, y = info["provider"], info["payer"]
    pp, yy = load("provider"), load("payer")
    keep = pp.get("IMAGE_TAG", "")
    tag = c["IMAGE_VERSION"] if c["IMAGE_SOURCE"] == "prebuilt" else (keep if keep.startswith("r") else time.strftime("r%Y%m%d%H%M%S"))
    common = {"ORCHESTRATOR": "controller", "LLM_MODEL": c["LLM_MODEL"], "DEMO_PERSONA": c["DEMO_PERSONA"],
              "IMAGE_TAG": tag,
              "BUILD": str(int(time.time()))}
    for s, me, peer in (("provider", p, y), ("payer", y, p)):
        db = DB[s]
        save(s, {**common, "SIDE": s, "SNOW_CONNECTION": c[f"{s.upper()}_CONNECTION"], "MODE": c["MODE"],
                 "PA_DB": db, "PA_DB_LOWER": db.lower(), "PA_WH": f"{db}_WH", "PA_ADMIN_ROLE": f"{db}_ADMIN",
                 "PA_APP_ROLE": f"{db}_APP", "PA_POOL": f"{db}_POOL", "PA_SPG_INSTANCE": f"{db}_PG",
                 "PA_EAI": f"{db}_EAI", "POOL_FAMILY": c["POOL_FAMILY"], "SKILL_VERSION": "v3",
                 "PG_HOST": load(s).get("PG_HOST", ""),
                 "ACCOUNT": me, "PEER": peer})
    # Payer: who the VBC share goes to (row filter + consumer).
    save("payer", {"PROVIDER_ACCOUNT_LOCATOR": p["locator"], "PROVIDER_ACCOUNT": p["ident"],
                   "SHARE_ADD_ACCOUNTS": "-- one account: no share consumer" if single
                   else f"ALTER SHARE PA_VBC_SHARE ADD ACCOUNTS = {p['ident']};",
                   "PROVIDER_NOTIFY_URL": yy.get("PROVIDER_NOTIFY_URL", "")})
    # Provider: where the payer's VBC views come from.
    if single:
        vbc_db = "PA_PAYER"
        access = "\n".join(f"GRANT USAGE ON DATABASE PA_PAYER TO ROLE {r};\nGRANT USAGE ON SCHEMA PA_PAYER.VBC TO ROLE {r};\n"
                           f"GRANT SELECT ON ALL VIEWS IN SCHEMA PA_PAYER.VBC TO ROLE {r};"
                           for r in ("PA_PROVIDER_ADMIN", "PA_PROVIDER_APP", "PA_AGENT_RUNNER"))
    else:
        vbc_db = "PA_VBC"
        access = (f"CREATE DATABASE IF NOT EXISTS PA_VBC FROM SHARE {y['ident']}.PA_VBC_SHARE\n"
                  "  COMMENT = 'Payer VBC share: policy, edits, contract terms and attributed-member data';\n"
                  "GRANT IMPORTED PRIVILEGES ON DATABASE PA_VBC TO ROLE PA_PROVIDER_ADMIN;\n"
                  "GRANT IMPORTED PRIVILEGES ON DATABASE PA_VBC TO ROLE PA_PROVIDER_APP;\n"
                  "GRANT IMPORTED PRIVILEGES ON DATABASE PA_VBC TO ROLE PA_AGENT_RUNNER;")
    save("provider", {"VBC_DB": vbc_db, "VBC_ACCESS_SQL": access, "PAYER_ACCOUNT": y["url_ident"].upper(),
                      "PAYER_PAS_URL": pp.get("PAYER_PAS_URL", "")})
    egress()
    say(f"provider {p['ident']} ({p['locator']})  payer {y['ident']} ({y['locator']})  mode={c['MODE']}")


def egress():
    """EGRESS_HOSTS per side from what is known so far (re-run once ingress URLs exist)."""
    p, y = load("provider"), load("payer")
    ph = [f"{p['PG_HOST']}:5432"] if p.get("PG_HOST") else []
    ph += [f"{y['ACCOUNT']['url_ident'].lower()}.snowflakecomputing.com:443"]
    if p["ACCOUNT"].get("deployment_host"):
        ph.append(f"{p['ACCOUNT']['deployment_host'].lower()}:443")
    if p.get("PAYER_PAS_URL"):
        ph.append(p["PAYER_PAS_URL"].replace("https://", "").rstrip("/") + ":443")
    yh = [f"{y['PG_HOST']}:5432"] if y.get("PG_HOST") else []
    if y.get("PROVIDER_NOTIFY_URL"):
        yh.append(y["PROVIDER_NOTIFY_URL"].replace("https://", "").rstrip("/") + ":443")
    if not yh:   # a network rule needs one entry; the payer's own deployment host is harmless
        yh = [f"{y['ACCOUNT']['url_ident'].lower()}.snowflakecomputing.com:443"]
    save("provider", {"EGRESS_HOSTS": sqlist(dict.fromkeys(ph))})
    save("payer", {"EGRESS_HOSTS": sqlist(dict.fromkeys(yh))})


# ---------------------------------------------------------------- Snowflake Postgres
def pg(side):
    st, c = load(side), conf()
    inst, db, admin = st["PA_SPG_INSTANCE"], st["PA_DB"], st["PA_ADMIN_ROLE"]
    ranges = egress_ranges(side)
    # Only SPCS egress may reach the instance (the services are its only clients).
    q(side, f"CREATE NETWORK RULE IF NOT EXISTS {db}.APP.{inst}_INGRESS TYPE = IPV4 MODE = POSTGRES_INGRESS "
            f"VALUE_LIST = ({sqlist(ranges)}) COMMENT = 'SPCS egress -> {inst}'")
    q(side, f"ALTER NETWORK RULE {db}.APP.{inst}_INGRESS SET VALUE_LIST = ({sqlist(ranges)})")
    q(side, f"CREATE NETWORK POLICY IF NOT EXISTS {inst}_POLICY ALLOWED_NETWORK_RULE_LIST = ('{db}.APP.{inst}_INGRESS')")
    rows = q(side, f"SHOW POSTGRES INSTANCES LIKE '{inst}'")
    has_secret = bool(q(side, f"SHOW SECRETS LIKE 'PG_CREDS' IN SCHEMA {db}.APP"))
    password = None
    if not rows:
        say(f"creating Postgres instance {inst} ({c['PG_FAMILY']}, {c['PG_STORAGE_GB']} GB) ...")
        cur = cx(side).cursor()
        cur.execute(f"CREATE POSTGRES INSTANCE {inst} COMPUTE_FAMILY = '{c['PG_FAMILY']}' STORAGE_SIZE_GB = {int(c['PG_STORAGE_GB'])} "
                    f"AUTHENTICATION_AUTHORITY = POSTGRES NETWORK_POLICY = '{inst}_POLICY' "
                    f"COMMENT = 'Prior auth {side} state (cases, tasks, outbox)'")
        res = dict(zip([d[0].lower() for d in cur.description], cur.fetchone()))
        roles = res.get("access_roles")
        roles = json.loads(roles) if isinstance(roles, str) else roles
        if isinstance(roles, list):
            roles = {r.get("name"): r.get("password") for r in roles}
        password = (roles or {}).get("snowflake_admin")
    else:
        q(side, f"ALTER POSTGRES INSTANCE {inst} SET NETWORK_POLICY = '{inst}_POLICY'")
        if not has_secret:   # instance exists but its login was never stored here: rotate it
            say(f"{inst} exists; resetting its snowflake_admin password into {db}.APP.PG_CREDS")
            cur = cx(side).cursor()
            cur.execute(f"ALTER POSTGRES INSTANCE {inst} RESET ACCESS FOR 'snowflake_admin'")
            res = dict(zip([d[0].lower() for d in cur.description], cur.fetchone()))
            password = res.get("password") or (json.loads(res["access_roles"]).get("snowflake_admin")
                                                if res.get("access_roles") else None)
    if password:
        cur = cx(side).cursor()
        cur.execute(f"CREATE OR REPLACE SECRET {db}.APP.PG_CREDS TYPE = PASSWORD USERNAME = 'snowflake_admin' "
                    f"PASSWORD = %s COMMENT = 'Snowflake Postgres login for {inst}'", (password,))
        q(side, f"GRANT OWNERSHIP ON SECRET {db}.APP.PG_CREDS TO ROLE {admin} COPY CURRENT GRANTS")
    elif not has_secret:
        die(f"could not read the {inst} password from Snowflake", f"ALTER POSTGRES INSTANCE {inst} RESET ACCESS FOR 'snowflake_admin' and re-run")


def pg_wait(side):
    st = load(side)
    inst = st["PA_SPG_INSTANCE"]
    t0 = time.time()
    while True:
        r = q(side, f"SHOW POSTGRES INSTANCES LIKE '{inst}'")[0]
        if r["state"] == "READY":
            break
        if r["state"] in ("SUSPENDED",):
            q(side, f"ALTER POSTGRES INSTANCE {inst} RESUME")
        if time.time() - t0 > 900:
            die(f"{inst} not READY after 15 min (state {r['state']})", "check SHOW POSTGRES INSTANCES; re-run ./install.sh to continue")
        say(f"{D}{inst}: {r['state']} ...{X}")
        time.sleep(20)
    save(side, {"PG_HOST": r["host"]})
    egress()
    say(f"{inst} READY at {r['host']}")


# ---------------------------------------------------------------- ingress endpoints
def endpoints():
    for s in SIDES:
        st = load(s)
        fq = f"{st['PA_DB']}.APP.{SERVICE[s]}"
        t0 = time.time()
        while True:
            try:
                rows = q(s, f"SHOW ENDPOINTS IN SERVICE {fq}", role=st["PA_ADMIN_ROLE"])
                url = next((r["ingress_url"] for r in rows if r.get("name", "").lower() == "ui"), "")
            except Exception:  # noqa: BLE001 - service still starting
                url = ""
            if url and "." in url and " " not in url:
                break
            if time.time() - t0 > 900:
                die(f"{fq} has no ingress URL after 15 min", f"SELECT SYSTEM$GET_SERVICE_STATUS('{fq}'); then re-run ./install.sh")
            say(f"{D}{SERVICE[s]}: waiting for ingress URL ...{X}")
            time.sleep(20)
        save(s, {"INGRESS_URL": f"https://{url}"})
        say(f"{s}: https://{url}")
    save("provider", {"PAYER_PAS_URL": load("payer")["INGRESS_URL"]})
    save("payer", {"PROVIDER_NOTIFY_URL": load("provider")["INGRESS_URL"]})
    egress()


def wait_ready(side, minutes=15):
    st = load(side)
    fq = f"{st['PA_DB']}.APP.{SERVICE[side]}"
    t0 = time.time()
    while time.time() - t0 < minutes * 60:
        try:
            s = json.loads(q1(side, f"SELECT SYSTEM$GET_SERVICE_STATUS('{fq}')", role=st["PA_ADMIN_ROLE"]))
            if s and all(x.get("status") == "READY" for x in s):
                return say(f"{SERVICE[side]} READY")
            say(f"{D}{SERVICE[side]}: {', '.join(x.get('status', '?') for x in s)} ...{X}")
        except Exception as e:  # noqa: BLE001
            say(f"{D}{SERVICE[side]}: {str(e)[:80]}{X}")
        time.sleep(20)
    die(f"{fq} not READY after {minutes} min",
        f"SELECT SYSTEM$GET_SERVICE_LOGS('{fq}', 0, 'api', 200); fix and re-run ./install.sh --from services")


# ---------------------------------------------------------------- cross-side link
def _caller_user(side, user, service_role, policy_rule_db):
    ranges = sqlist(egress_ranges(side))
    for s in [f"CREATE ROLE IF NOT EXISTS {user} COMMENT = 'Partner side caller (prior auth)'",
              f"CREATE NETWORK RULE IF NOT EXISTS {policy_rule_db}.APP.SPCS_EGRESS_IN TYPE = IPV4 MODE = INGRESS VALUE_LIST = ({ranges})",
              f"CREATE NETWORK POLICY IF NOT EXISTS {user}_POLICY ALLOWED_NETWORK_RULE_LIST = ('{policy_rule_db}.APP.SPCS_EGRESS_IN')",
              f"CREATE USER IF NOT EXISTS {user} TYPE = SERVICE DEFAULT_ROLE = {user} NETWORK_POLICY = {user}_POLICY",
              f"ALTER USER {user} SET NETWORK_POLICY = {user}_POLICY",
              f"GRANT ROLE {user} TO USER {user}",
              f"GRANT USAGE ON DATABASE {policy_rule_db} TO ROLE {user}",   # ingress must see the service
              f"GRANT USAGE ON SCHEMA {policy_rule_db}.APP TO ROLE {user}",
              f"GRANT SERVICE ROLE {service_role} TO ROLE {user}"]:
        q(side, s)


def _mint_pat(side, user):
    """PAT for service user <user>, restricted to its single role. Some accounts also require the session
    role to equal the restriction: then mint it as that role (temporarily granted to the installing user)."""
    import snowflake.connector
    sql = (f"ALTER USER {user} ADD PROGRAMMATIC ACCESS TOKEN PA_LINK ROLE_RESTRICTION = '{user}' "
           "DAYS_TO_EXPIRY = 365 COMMENT = 'prior auth partner link'")

    def run(conn):
        cur = conn.cursor()
        cur.execute(sql)
        return cur.fetchone()[[d[0].lower() for d in cur.description].index("token_secret")]
    try:
        return run(cx(side))
    except snowflake.connector.errors.ProgrammingError as e:
        if "099421" not in str(e):
            raise
    me = q1(side, "SELECT CURRENT_USER()")
    q(side, f"GRANT MODIFY PROGRAMMATIC AUTHENTICATION METHODS ON USER {user} TO ROLE {user}")
    q(side, f'GRANT ROLE {user} TO USER "{me}"')
    try:
        return run(cx(side, role=user))
    finally:
        q(side, f'REVOKE ROLE {user} FROM USER "{me}"')


def link():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    # provider -> payer: key pair on payer user PA_PROVIDER_CALLER; the private key lives in the provider account.
    _caller_user("payer", "PA_PROVIDER_CALLER", "PA_PAYER.APP.PAS_GATEWAY!CALLER", "PA_PAYER")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    pub = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    body = "".join(l for l in pub.splitlines() if "-----" not in l)
    q("payer", f"ALTER USER PA_PROVIDER_CALLER SET RSA_PUBLIC_KEY = '{body}'")
    cx("provider").cursor().execute("CREATE OR REPLACE SECRET PA_PROVIDER.APP.PAYER_KEY TYPE = GENERIC_STRING SECRET_STRING = %s "
                                    "COMMENT = 'RSA key for payer user PA_PROVIDER_CALLER'", (pem,))
    q("provider", "GRANT OWNERSHIP ON SECRET PA_PROVIDER.APP.PAYER_KEY TO ROLE PA_PROVIDER_ADMIN COPY CURRENT GRANTS")
    say("provider -> payer: key pair set on PA_PROVIDER_CALLER, private key in PA_PROVIDER.APP.PAYER_KEY")
    # payer -> provider: PAT for provider user PA_PAYER_CALLER, stored in the payer account.
    _caller_user("provider", "PA_PAYER_CALLER", "PA_PROVIDER.APP.PA_HUB_API!PA_USER", "PA_PROVIDER")
    try:
        q("provider", "ALTER USER PA_PAYER_CALLER REMOVE PROGRAMMATIC ACCESS TOKEN PA_LINK")
    except Exception:  # noqa: BLE001 - first run: no token yet
        pass
    tok = _mint_pat("provider", "PA_PAYER_CALLER")
    cx("payer").cursor().execute("CREATE OR REPLACE SECRET PA_PAYER.APP.PROVIDER_PAT TYPE = GENERIC_STRING SECRET_STRING = %s "
                                 "COMMENT = 'PAT for provider user PA_PAYER_CALLER'", (tok,))
    q("payer", "GRANT OWNERSHIP ON SECRET PA_PAYER.APP.PROVIDER_PAT TO ROLE PA_PAYER_ADMIN COPY CURRENT GRANTS")
    save("payer", {"LINKED_AT": time.strftime("%Y-%m-%d")})
    say("payer -> provider: PAT for PA_PAYER_CALLER in PA_PAYER.APP.PROVIDER_PAT (365 days; ./install.sh link rotates it)")


# ---------------------------------------------------------------- app API through the service function
def api(side, method, path, body=None):
    st = load(side)
    v = q1(side, f"SELECT {st['PA_DB']}.APP.PA_API(%s, %s, PARSE_JSON(%s))", (method, path, json.dumps(body) if body is not None else None),
           role=st["PA_ADMIN_ROLE"])
    v = json.loads(v) if isinstance(v, str) else v
    if not v or v.get("status", 500) >= 400:
        raise RuntimeError(f"{side} {method} {path}: {str(v)[:300]}")
    return v["body"]


EXPECT = {   # order -> (provider status, provider lanes, payer lanes); see docs/CUSTOMIZE.md "Demo templates"
    "DEMO-0001": ("APPROVED", "auto", "auto"),
    "DEMO-0002": ("APPROVED", "sup", "auto"),
    "DEMO-0003": ("APPROVED", "auto->sup", "auto"),
    "DEMO-0004": ("NEEDS_FIX", "fix", None),
    "DEMO-0005": ("NO_PA_REQUIRED", "no_pa", None),
    "DEMO-0006": ("APPROVED", "auto->sup", "nurse->nurse"),
    "DEMO-0007": ("APPROVED", "int", "md"),
}
FINAL = ("APPROVED", "MODIFIED", "DENIED", "NEEDS_FIX", "NO_PA_REQUIRED")


def _path(c):
    p = c.get("escalation_path") or [c.get("lane") or "?"]
    return "->".join(x for i, x in enumerate(p) if i == 0 or x != p[i - 1])


def _snapshot():
    lst = lambda r: r.get("cases", r) if isinstance(r, dict) else r
    prov = {c["order_id"]: c for c in lst(api("provider", "GET", "/api/cases")) if c.get("demo_batch")}
    pay = {p["provider_case"]: p for p in lst(api("payer", "GET", "/api/cases")) if p.get("provider_case")}
    out = {}
    for oid, c in prov.items():
        p = pay.get(c["case_id"])
        out[oid] = (c["status"], _path(c), "->".join(p.get("escalation_path") or [p.get("lane") or "?"]) if p else None,
                    p.get("status") if p else None)
    return out


def reset():
    api("provider", "POST", "/api/admin/reset", {"confirm": "RESET"})
    say("reset: provider cases, tasks, agent threads and payer UM state cleared")


def burst():
    api("payer", "POST", "/api/admin/demo", {"action": "configure", "persona": True})
    api("provider", "POST", "/api/admin/demo", {"action": "burst", "persona": True})
    say("demo burst started: 7 templates, demo persona acting on every review")


def smoke(runs=1, timeout_s=1200):
    ok_all = True
    for run in range(1, runs + 1):
        reset()
        burst()
        t0, snap = time.time(), {}
        while time.time() - t0 < timeout_s:
            time.sleep(30)
            try:
                snap = _snapshot()
            except Exception as e:  # noqa: BLE001 - transient while services are busy
                say(f"{D}poll: {str(e)[:100]}{X}")
                continue
            done = sum(1 for v in snap.values() if v[0] in FINAL and (v[0] != "APPROVED" or v[3]))
            say(f"{D}run {run}: {done}/7 settled ({int(time.time() - t0)}s){X}")
            if len(snap) == 7 and done == 7:
                break
        ok = True
        for oid, exp in EXPECT.items():
            got = snap.get(oid)
            match = bool(got) and got[:3] == exp
            ok &= match
            print(f"   {G + 'ok ' + X if match else R + 'BAD' + X} {oid}  provider {got[1] if got else '-'} -> "
                  f"{got[0] if got else '-'}  payer {got[2] if got else '-'}" + ("" if match else f"   expected {exp}"))
        print(f"   run {run}: {G + 'ALL 7 PATHS MATCH' + X if ok else R + 'MISMATCH' + X} in {int(time.time() - t0)}s")
        ok_all &= ok
    if not ok_all:
        die("smoke test found unexpected paths",
            "model outputs can vary; re-run ./install.sh demo, and see docs/TROUBLESHOOTING.md 'Smoke test mismatch'")


# ---------------------------------------------------------------- status / lifecycle
def urls():
    p, y = load("provider"), load("payer")
    print(f"""
{B}Provider PA hub (Lakeside Health){X}   {p.get('INGRESS_URL', '(not deployed)')}
{B}Payer UM gateway (Meridian Health){X}  {y.get('INGRESS_URL', '(not deployed)')}
   sign in with your Snowflake user; roles that can open them: PA_PROVIDER_ADMIN / PA_PAYER_ADMIN (granted to you)""")


def status():
    for s in SIDES:
        st = load(s)
        if not st.get("PA_DB"):
            print(f"   {s}: not installed")
            continue
        fq = f"{st['PA_DB']}.APP.{SERVICE[s]}"
        try:
            sv = json.loads(q1(s, f"SELECT SYSTEM$GET_SERVICE_STATUS('{fq}')", role=st["PA_ADMIN_ROLE"]))
            svc = ", ".join(x.get("status", "?") for x in sv)
        except Exception as e:  # noqa: BLE001
            svc = f"unavailable ({str(e)[:60]})"
        pool = q(s, f"SHOW COMPUTE POOLS LIKE '{st['PA_POOL']}'")
        pgi = q(s, f"SHOW POSTGRES INSTANCES LIKE '{st['PA_SPG_INSTANCE']}'")
        print(f"   {s:8} service {svc:10} pool {pool[0]['state'] if pool else '-':10} postgres {pgi[0]['state'] if pgi else '-'}")
    urls()


def pause():
    for s in SIDES:
        st = load(s)
        q(s, f"ALTER SERVICE IF EXISTS {st['PA_DB']}.APP.{SERVICE[s]} SUSPEND", role=st["PA_ADMIN_ROLE"])
        q(s, f"ALTER COMPUTE POOL IF EXISTS {st['PA_POOL']} SUSPEND")
        q(s, f"ALTER POSTGRES INSTANCE IF EXISTS {st['PA_SPG_INSTANCE']} SUSPEND")
        say(f"{s}: service, compute pool and Postgres suspended")
    say("storage only from here; ./install.sh resume brings both sides back (about 5 minutes)")


def resume():
    for s in SIDES:
        st = load(s)
        q(s, f"ALTER POSTGRES INSTANCE IF EXISTS {st['PA_SPG_INSTANCE']} RESUME")
        q(s, f"ALTER COMPUTE POOL IF EXISTS {st['PA_POOL']} RESUME")
        q(s, f"ALTER SERVICE IF EXISTS {st['PA_DB']}.APP.{SERVICE[s]} RESUME", role=st["PA_ADMIN_ROLE"])
    for s in SIDES:
        wait_ready(s)
    urls()


def uninstall(yes=False):
    c = conf()
    p, y = load("provider"), load("payer")
    if not p and not y:
        die("nothing to uninstall (.state is empty)", "if objects remain from another machine, run ./install.sh state first")
    # Order matters: users and policies before the network rules they use, instances before their
    # policies, the provider (which mounts the payer share) before the payer.
    plan = {
        "provider": ["ALTER COMPUTE POOL IF EXISTS PA_PROVIDER_POOL STOP ALL", "DROP COMPUTE POOL IF EXISTS PA_PROVIDER_POOL",
                     "DROP USER IF EXISTS PA_PAYER_CALLER", "DROP NETWORK POLICY IF EXISTS PA_PAYER_CALLER_POLICY",
                     "DROP USER IF EXISTS PA_COCO_RUNNER",
                     "DROP POSTGRES INSTANCE IF EXISTS PA_PROVIDER_PG", "DROP NETWORK POLICY IF EXISTS PA_PROVIDER_PG_POLICY",
                     "DROP EXTERNAL ACCESS INTEGRATION IF EXISTS PA_PROVIDER_EAI",
                     "DROP DATABASE IF EXISTS PA_VBC" if c["MODE"] == "two" else None,
                     "DROP DATABASE IF EXISTS PA_PROVIDER", "DROP WAREHOUSE IF EXISTS PA_PROVIDER_WH",
                     *[f"DROP ROLE IF EXISTS {r}" for r in ("PA_PAYER_CALLER", "PA_AGENT_RUNNER", "PA_TECH_VIEWER",
                                                            "PA_PROVIDER_APP", "PA_PROVIDER_ADMIN")]],
        "payer": ["ALTER COMPUTE POOL IF EXISTS PA_PAYER_POOL STOP ALL", "DROP COMPUTE POOL IF EXISTS PA_PAYER_POOL",
                  "DROP USER IF EXISTS PA_PROVIDER_CALLER", "DROP NETWORK POLICY IF EXISTS PA_PROVIDER_CALLER_POLICY",
                  "DROP POSTGRES INSTANCE IF EXISTS PA_PAYER_PG", "DROP NETWORK POLICY IF EXISTS PA_PAYER_PG_POLICY",
                  "DROP EXTERNAL ACCESS INTEGRATION IF EXISTS PA_PAYER_EAI",
                  "DROP SHARE IF EXISTS PA_VBC_SHARE", "DROP DATABASE IF EXISTS PA_PAYER", "DROP WAREHOUSE IF EXISTS PA_PAYER_WH",
                  *[f"DROP ROLE IF EXISTS {r}" for r in ("PA_PROVIDER_CALLER", "PA_PAYER_APP", "PA_PAYER_ADMIN")]],
    }
    print(f"{B}This permanently drops everything the installer created:{X}")
    for s in SIDES:
        print(f"  {s} ({c[f'{s.upper()}_CONNECTION']}):")
        for stmt in filter(None, plan[s]):
            print(f"    {stmt}")
    print("  Nothing else in the account(s) is touched.")
    if not yes:
        if input("Type UNINSTALL to continue: ").strip() != "UNINSTALL":
            die("aborted")
    # The provider mounts the payer share, so drop the provider side first.
    for s in ("provider", "payer"):
        for stmt in filter(None, plan[s]):
            try:
                q(s, stmt)
                say(f"{D}{stmt}{X}")
            except Exception as e:  # noqa: BLE001 - keep going; report what is left
                say(f"{Y}skipped: {stmt} ({str(e).splitlines()[0][:100]}){X}")
    for f in STATE.glob("*"):
        f.unlink()
    say(f"{G}uninstall complete{X}")


def main(argv):
    if not argv:
        sys.exit(__doc__)
    cmd, args = argv[0], argv[1:]
    if cmd == "api":
        body = json.loads(args[3]) if len(args) > 3 else None
        print(json.dumps(api(args[0], args[1], args[2], body), indent=1, default=str)[:20000])
    elif cmd == "smoke":
        smoke(int(args[args.index("--runs") + 1]) if "--runs" in args else 1)
    elif cmd == "uninstall":
        uninstall("--yes" in args)
    elif cmd in ("pg", "pg_wait", "wait_ready"):
        globals()[cmd](args[0])
    elif cmd in ("doctor", "state", "egress", "endpoints", "link", "reset", "burst", "status", "urls", "pause", "resume"):
        globals()[cmd]()
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
