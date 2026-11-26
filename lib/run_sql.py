"""Run a rendered SQL file with `snow sql`, honoring USE ROLE without issuing it in-session.

Some logins (PATs with a role restriction) reject `USE ROLE` mid-session. This splits the file at
each `USE ROLE x;` line and runs each chunk as a separate `snow sql --role x` call.

usage: python deploy/run_sql.py <snow_connection> <file.sql> [default_role]
"""
import re
import subprocess
import sys


def _has_sql(s):
    return any(l.strip() and not l.strip().startswith("--") for l in s.splitlines())


def chunks(text, default_role):
    role, buf = default_role, []
    for line in text.splitlines(keepends=True):
        m = re.match(r"\s*USE\s+ROLE\s+([A-Za-z0-9_$]+)\s*;\s*$", line, re.I)
        if m:
            if _has_sql("".join(buf)):
                yield role, "".join(buf)
            role, buf = m.group(1), []
        else:
            buf.append(line)
    if _has_sql("".join(buf)):
        yield role, "".join(buf)


def main(conn, path, default_role="ACCOUNTADMIN"):
    ok = True
    for role, sql in chunks(open(path).read(), default_role):
        r = subprocess.run(["snow", "sql", "-c", conn, "--role", role, "-q", sql], capture_output=True, text=True)
        status = "ok" if r.returncode == 0 else "FAILED"
        print(f"[{role}] {status}")
        if r.returncode:
            ok = False
            print((r.stdout + r.stderr)[-1500:])
            break
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    main(*sys.argv[1:])
