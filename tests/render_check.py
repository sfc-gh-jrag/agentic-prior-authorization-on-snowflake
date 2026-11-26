"""Offline check: every SQL template renders in both modes with no undefined <% %> placeholder.

Builds a fake .state from representative values (no Snowflake connection), renders both sides, and
fails on a KeyError or on any '<%' left in the output. Run: python3 tests/render_check.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import render  # noqa: E402

BASE = {"ORCHESTRATOR": "controller", "LLM_MODEL": "claude-sonnet-5", "DEMO_PERSONA": "1", "IMAGE_TAG": "v1.0.0",
        "BUILD": "1", "POOL_FAMILY": "CPU_X64_S", "SKILL_VERSION": "v3", "PG_HOST": "h.postgres.snowflake.app",
        "EGRESS_HOSTS": "'h.postgres.snowflake.app:5432'"}


def side(s, db, extra):
    return {**BASE, "SIDE": s, "PA_DB": db, "PA_DB_LOWER": db.lower(), "PA_WH": f"{db}_WH", "PA_ADMIN_ROLE": f"{db}_ADMIN",
            "PA_APP_ROLE": f"{db}_APP", "PA_POOL": f"{db}_POOL", "PA_SPG_INSTANCE": f"{db}_PG", "PA_EAI": f"{db}_EAI", **extra}


def main():
    bad = 0
    for mode in ("two", "single"):
        states = {
            "provider": side("provider", "PA_PROVIDER", {"VBC_DB": "PA_VBC" if mode == "two" else "PA_PAYER",
                                                         "VBC_ACCESS_SQL": "SELECT 1;", "PAYER_ACCOUNT": "ORG-PAYER",
                                                         "PAYER_PAS_URL": "https://p.snowflakecomputing.app"}),
            "payer": side("payer", "PA_PAYER", {"PROVIDER_ACCOUNT_LOCATOR": "AB12345", "PROVIDER_ACCOUNT": "ORG.PROV",
                                                "SHARE_ADD_ACCOUNTS": "SELECT 1;", "SHARE_OVERRIDE_GRANT": "-- x", "PROVIDER_JWT_ACCOUNT": "ORG-PROV", "PROVIDER_NOTIFY_URL": "https://x"}),
        }
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / ".state").mkdir()
            for s, d in states.items():
                (tmp / ".state" / f"{s}.json").write_text(json.dumps(d))
                (tmp / s).symlink_to(ROOT / s)
            render.ROOT = tmp
            for s in states:
                try:
                    render.main(s)
                except KeyError as e:
                    print(f"FAIL {mode} {s}: {e}")
                    bad += 1
                    continue
                for f in (tmp / "build" / s).glob("*.sql"):
                    if "<%" in f.read_text():
                        print(f"FAIL {mode} {s}: leftover placeholder in {f.name}")
                        bad += 1
        finally:
            shutil.rmtree(tmp)
    print("render check:", "OK" if not bad else f"{bad} failure(s)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
