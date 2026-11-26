"""Render templated SQL for one side.

Placeholders use <% NAME %> and are filled from .state/<side>.json (written by `lib/pa.py state` and
the later install steps). Output goes to build/<side>/ so rendered files are easy to inspect, run
with `snow sql -f`, or paste into a worksheet. Unknown placeholders are an error.

usage: python3 lib/render.py provider|payer
"""
import json
import os
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_env(side):
    p = ROOT / ".state" / f"{side}.json"
    if not p.exists():
        sys.exit(f"{p} missing: run ./install.sh (or python3 lib/pa.py state) first")
    env = {k: v for k, v in json.loads(p.read_text()).items() if isinstance(v, str)}
    env.setdefault("IMAGE_TAG", "latest")
    env.update({k: v for k, v in os.environ.items() if k in env and k.startswith("PA_OVERRIDE_")})
    return env


def render(text, env, name="?"):
    def sub(m):
        key = m.group(1)
        if key not in env:
            raise KeyError(f"{name}: undefined placeholder <% {key} %>")
        return env[key]
    return re.sub(r"<%\s*([A-Z0-9_]+)\s*%>", sub, text)


def main(side):
    env = load_env(side)
    src, out = ROOT / side / "sql", ROOT / "build" / side
    shutil.rmtree(out, ignore_errors=True)   # no stale files from earlier layouts get deployed
    out.mkdir(parents=True, exist_ok=True)
    for f in sorted(src.glob("*.sql")):
        (out / f.name).write_text(render(f.read_text(), env, f.name))


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("provider", "payer"):
        sys.exit(__doc__)
    main(sys.argv[1])
