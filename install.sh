#!/usr/bin/env bash
# Agentic Prior Authorization on Snowflake: one-command install and lifecycle.
#
#   ./install.sh                 guided install (asks a few questions the first time, then saves pa.conf)
#   ./install.sh --yes           non-interactive (needs pa.conf; see pa.conf.example)
#   ./install.sh --from <step>   re-run from a step   (steps: ./install.sh steps)
#   ./install.sh --dry-run       render all SQL into build/ and list what would be created; changes nothing
#
#   ./install.sh doctor          check prerequisites (CLI, Docker, connections, SPCS, Postgres, Cortex)
#   ./install.sh status | urls   service / pool / Postgres state and the two app URLs
#   ./install.sh demo            reset, then run the 7-case demo burst and check every path
#   ./install.sh reset           clear all cases on both sides (keeps the install)
#   ./install.sh pause | resume  suspend everything between demos (storage-only cost) / bring it back
#   ./install.sh link            re-create the cross-side identities (rotates both key pairs)
#   ./install.sh uninstall       drop everything the installer created (asks to confirm)
set -euo pipefail
cd "$(dirname "$0")"
ROOT=$(pwd)
export PA_CONF="$ROOT/pa.conf"
STEPS=(doctor state payer_sql provider_sql postgres network images services endpoints link restart smoke)
YES=0; FROM=""; DRY=0; CMD=install
while [ $# -gt 0 ]; do
  case "$1" in
    --yes|-y) YES=1 ;;
    --from) FROM=${2:?--from needs a step}; shift ;;
    --dry-run) DRY=1 ;;
    --build-local) export IMAGE_SOURCE=local ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) CMD=$1 ;;
  esac
  shift
done

if [ -t 1 ]; then B=$'\033[1m'; G=$'\033[32m'; R=$'\033[31m'; D=$'\033[2m'; X=$'\033[0m'; else B=''; G=''; R=''; D=''; X=''; fi
T0=$(date +%s)
hdr() { printf "\n${B}[%s/%s] %s${X} ${D}(%ss)${X}\n" "$1" "${#STEPS[@]}" "$2" "$(( $(date +%s) - T0 ))"; }
fail() { printf "${R}!! %s${X}\n   see docs/TROUBLESHOOTING.md; fix and re-run ./install.sh (it resumes at the failed step)\n" "$1" >&2; exit 1; }
trap 'fail "step \"${CUR:-setup}\" failed (line $LINENO)"' ERR

# ------------------------------------------------------------------ python env for lib/
PY=python3
command -v $PY >/dev/null || fail "python3 is required (3.9+)"
if [ ! -x .venv/bin/python ]; then
  echo "${D}== one-time: creating .venv with the installer's Python dependencies${X}"
  $PY -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r lib/requirements.txt
fi
PY=$ROOT/.venv/bin/python
pa() { PYTHONWARNINGS=ignore "$PY" lib/pa.py "$@"; }
cfg() { grep -E "^$1=" pa.conf 2>/dev/null | head -1 | cut -d= -f2- | sed 's/[[:space:]]*#.*$//' | tr -d '"'; }
st() { "$PY" -c "import json,sys; print(json.load(open('.state/$1.json')).get('$2',''))"; }

# ------------------------------------------------------------------ first-run wizard
wizard() {
  [ -f pa.conf ] && return
  [ "$YES" = 1 ] && fail "pa.conf missing: cp pa.conf.example pa.conf and set the connections (or run without --yes)"
  command -v snow >/dev/null || fail "Snowflake CLI not found: pip install snowflake-cli (or open this repo in GitHub Codespaces)"
  echo "${B}Agentic Prior Authorization on Snowflake: setup${X}"
  echo "This deploys a provider (health system) side and a payer (health plan) side, links them, and runs a smoke test."
  echo
  CONNS=()
  while IFS= read -r c; do [ -n "$c" ] && CONNS+=("$c"); done < <(snow connection list --format json 2>/dev/null \
    | "$PY" -c "import json,sys; [print(c['connection_name']) for c in json.load(sys.stdin)]" || true)
  [ ${#CONNS[@]} -gt 0 ] || fail "no Snowflake CLI connections found. Add one: snow connection add  (it needs a user with ACCOUNTADMIN)"
  echo "Snowflake CLI connections on this machine:"; for i in "${!CONNS[@]}"; do echo "  $((i + 1))) ${CONNS[$i]}"; done
  pick() { local a; read -r -p "$1 [1-${#CONNS[@]}]: " a; [[ "$a" =~ ^[0-9]+$ ]] && [ "$a" -ge 1 ] && [ "$a" -le ${#CONNS[@]} ] || { echo "   pick a number"; pick "$1"; return; }; PICK=${CONNS[$((a - 1))]}; }
  echo
  echo "Deployment mode:"
  echo "  1) two accounts: provider and payer in separate accounts, linked by a secure share (recommended, most realistic)"
  echo "  2) one account:  both sides in the same account (quickest)"
  read -r -p "Mode [1]: " m; MODE=$([ "${m:-1}" = 2 ] && echo single || echo two)
  pick "Connection for the PROVIDER account"; PC=$PICK
  if [ "$MODE" = two ]; then pick "Connection for the PAYER account"; YC=$PICK; else YC=$PC; fi
  [ "$MODE" = two ] && [ "$PC" = "$YC" ] && fail "two-account mode needs two different connections (or choose mode 2)"
  sed -e "s/^MODE=.*/MODE=$MODE/" -e "s/^PROVIDER_CONNECTION=.*/PROVIDER_CONNECTION=$PC/" -e "s/^PAYER_CONNECTION=.*/PAYER_CONNECTION=$YC/" \
    pa.conf.example > pa.conf
  echo "${G}saved pa.conf${X} (edit it to change sizes, models or the image source; re-run ./install.sh any time)"
}

# ------------------------------------------------------------------ helpers
sql() { # sql <side> <file-stem>: run build/<side>/<stem>.sql if it exists
  local f="build/$1/$2.sql"; [ -f "$f" ] || return 0
  printf "   %-22s" "$2"; "$PY" lib/run_sql.py "$(st "$1" SNOW_CONNECTION)" "$f" | tr '\n' ' '; echo
}
render() { "$PY" lib/render.py "$1"; }
done_step() { mkdir -p .state; echo "$1" >> .state/steps; }
is_done() { [ -f .state/steps ] && grep -qx "$1" .state/steps; }

side_sql() { # data, AI, agents, workflow objects for one side, in dependency order
  local s=$1; render "$s"
  for f in 00_setup 10_data 12_vbc_data 20_ai 25_vbc_share 40_workflow 30_agents 42_order_model 43_vbc_scenarios \
           44_pas_intake 46_gate 46_um 47_skills 48_reset 49_audit 50_pool; do sql "$s" $f; done
  if [ "$(cfg LOAD_CORPUS)" != 0 ]; then sql "$s" 45_corpus; fi
}

s_doctor()   { pa doctor; }
s_state()    { pa state; }
s_payer_sql()    { side_sql payer; }
s_provider_sql() {
  side_sql provider
  local C; C=$(st provider SNOW_CONNECTION)
  echo "   skills -> @PA_PROVIDER.AI.PA_SKILLS/*/v3/"
  for d in skills/*/; do snow stage copy "$d" "@PA_PROVIDER.AI.PA_SKILLS/$(basename "$d")/v3/" -c "$C" --role PA_PROVIDER_ADMIN --overwrite >/dev/null; done
  echo "   synthetic chart PDFs -> @PA_PROVIDER.CLINICAL.CHART_DOCS"
  "$PY" provider/docs/generate_chart_docs.py >/dev/null
  for m in provider/docs/out/*/; do snow stage copy "$m" "@PA_PROVIDER.CLINICAL.CHART_DOCS/$(basename "$m")/" -c "$C" --role PA_PROVIDER_ADMIN --overwrite >/dev/null; done
  snow sql -c "$C" --role PA_PROVIDER_ADMIN -q "ALTER STAGE PA_PROVIDER.CLINICAL.CHART_DOCS REFRESH" >/dev/null
}
s_postgres() { pa pg payer; pa pg provider; pa pg_wait payer; pa pg_wait provider; }  # both create in parallel
s_network()  { for s in payer provider; do render $s; sql $s 55_network; done; }
s_images() {
  local SRC VER REGHOST; SRC=${IMAGE_SOURCE:-$(cfg IMAGE_SOURCE)}; SRC=${SRC:-prebuilt}
  VER=$(cfg IMAGE_VERSION); REGHOST=$(cfg IMAGE_REGISTRY)
  docker info >/dev/null 2>&1 || fail "Docker is not running (macOS: open -a Docker)"
  for s in payer provider; do
    local C DB IMG TAG REG; C=$(st $s SNOW_CONNECTION); DB=$(st $s PA_DB); TAG=$(st $s IMAGE_TAG)
    IMG=$([ $s = provider ] && echo pa-hub-api || echo pas-gateway)
    REG=$(snow spcs image-repository url "$DB.APP.IMAGES" -c "$C" --role "${DB}_ADMIN")
    snow spcs image-registry login -c "$C" --role "${DB}_ADMIN" >/dev/null
    if [ "$SRC" = prebuilt ] && docker pull -q --platform linux/amd64 "$REGHOST/$IMG:$VER" >/dev/null 2>&1; then
      echo "   $IMG:$VER  prebuilt image -> $REG"
      docker tag "$REGHOST/$IMG:$VER" "$REG/$IMG:$TAG"
    else
      [ "$SRC" = prebuilt ] && echo "   ${D}prebuilt $IMG:$VER not available; building from source (a few minutes)${X}"
      echo "   $IMG:$TAG  docker build -> $REG"
      docker build -q --platform linux/amd64 -f "services/$IMG/Dockerfile" -t "$REG/$IMG:$TAG" . >/dev/null
    fi
    docker push -q "$REG/$IMG:$TAG" >/dev/null
  done
}
s_services() { pa state >/dev/null; s_network; for s in payer provider; do render $s; sql $s 60_service; done; pa wait_ready payer; pa wait_ready provider; }
s_endpoints() { pa endpoints; s_network; }
s_link() { pa link; render provider; sql provider 70_vbc_mount; }
s_restart() { pa state >/dev/null; s_network; for s in payer provider; do render $s; sql $s 60_service; done
              sleep 20; pa wait_ready payer; pa wait_ready provider; }
s_smoke() { pa smoke; }

finish() {
  local mins=$(( ($(date +%s) - T0) / 60 ))
  printf "\n${G}${B}Installed in %s min.${X}\n" "$mins"
  pa urls
  cat <<EOF

${B}Next${X}
  1. Open the provider URL, go to Admin -> Demo mode and click ${B}Burst${X} (or run ./install.sh demo).
     Seven orders run through the Automated, Supervised and Interactive lanes; the payer decides each one.
  2. Open the payer URL to watch utilization review (auto, nurse, physician) on the same cases.

${B}Cost${X}  both sides idle at roughly: 2 small compute pools + 2 Postgres STANDARD_M instances, warehouses auto-suspend.
      ./install.sh pause   suspends everything between demos;  ./install.sh resume  brings it back.
${B}Manage${X} ./install.sh status | reset | demo | link | uninstall      docs: README.md, docs/
EOF
}

dry_run() {
  [ -f pa.conf ] || fail "pa.conf missing (run ./install.sh once, or cp pa.conf.example pa.conf)"
  pa state; pa egress
  for s in payer provider; do render $s; done
  echo; echo "${B}Rendered SQL (nothing was run):${X}"; ls build/*/ | sed 's/^/   /'
  echo; echo "${B}Objects the install creates, per side:${X}"
  grep -hoiE "CREATE (OR REPLACE )?(SECURE )?(ROLE|USER|WAREHOUSE|DATABASE|SCHEMA|COMPUTE POOL|SERVICE|SHARE|SECRET|NETWORK RULE|EXTERNAL ACCESS INTEGRATION|AGENT|CORTEX SEARCH SERVICE|IMAGE REPOSITORY)( IF NOT EXISTS)? [A-Za-z0-9_.<>% ]+" build/*/*.sql \
    | sed -E 's/ +(IF NOT EXISTS )?/ /' | sort -u | sed 's/^/   /' | head -80
  echo "   + 2 Snowflake Postgres instances (PA_PROVIDER_PG, PA_PAYER_PG) and their network policies"
}

# ------------------------------------------------------------------ dispatch
case "$CMD" in
  install)
    wizard
    [ "$DRY" = 1 ] && { dry_run; exit 0; }
    if [ -n "$FROM" ]; then
      printf '%s\n' "${STEPS[@]}" | grep -qx "$FROM" || fail "unknown step '$FROM' (steps: ${STEPS[*]})"
      [ -f .state/steps ] && "$PY" - "$FROM" <<'PY'
import sys, pathlib
p = pathlib.Path(".state/steps"); order = ["doctor","state","payer_sql","provider_sql","postgres","network","images","services","endpoints","link","restart","smoke"]
keep = order[:order.index(sys.argv[1])]
p.write_text("".join(f"{s}\n" for s in p.read_text().split() if s in keep))
PY
    fi
    echo "${B}Agentic Prior Authorization on Snowflake${X}  mode=$(cfg MODE)  provider=$(cfg PROVIDER_CONNECTION)  payer=$(cfg PAYER_CONNECTION)"
    i=0
    for STEP in "${STEPS[@]}"; do   # not $s: the step functions loop over sides with s
      i=$((i + 1)); CUR=$STEP
      if is_done "$STEP" && [ "$STEP" != doctor ]; then printf "${D}[%s/%s] %s (done)${X}\n" $i ${#STEPS[@]} "$STEP"; continue; fi
      hdr $i "$STEP"; "s_$STEP"; done_step "$STEP"
    done
    finish ;;
  steps) printf '%s\n' "${STEPS[@]}" ;;
  doctor) wizard; pa doctor ;;
  status) pa status ;;
  urls) pa urls ;;
  reset) pa reset ;;
  demo) pa smoke ;;
  burst) pa burst ;;
  pause) pa pause ;;
  resume) pa resume ;;
  link) pa link; s_restart ;;
  uninstall) if [ "$YES" = 1 ]; then pa uninstall --yes; else pa uninstall; fi ;;
  *) fail "unknown command '$CMD' (./install.sh --help)" ;;
esac
