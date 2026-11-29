#!/bin/bash
# cnb-ai-watchdog.sh - external self-healing watchdog for every CNB account's relay.
#
# Runs from root crontab every minute. For each account in
# /etc/cnb-ai/config/accounts.json that has a repo and a personal token configured:
#   1. Probe the account's registered upstream directly (its /health).
#   2. If the workspace is running, re-register it (POST /ops/register with the
#      account's own REG_TOKEN) so the relay follows the current business_id.
#   3. If nothing is running, POST /-/workspace/start (10 min cooldown).
#   4. SECOND LEVEL fake-death: when re-registering a running workspace did not
#      help for >= FAKEDEATH_THRESHOLD rounds, re-check the unchanged generation
#      and the direct health before stopping it. Never stop a healthy target and
#      never stop a newly running generation. Stop/start uses a 30 min cooldown.
#
# The fixed domain itself is probed once: it is shared by every account, so a
# dead domain is reported once rather than once per account.
#
# Concurrency is guarded with flock; state lives in /var/lib/cnb-ai-watchdog.
#
# Config: environment or /etc/cnb-ai-watchdog.env (chmod 600; see docs/DEPLOYMENT.md)
# Log:    /var/log/cnb-ai-watchdog.log (rotated at 5 MiB -> .1)
#
set -uo pipefail

ENV_FILE="${CNB_AI_WATCHDOG_ENV:-/etc/cnb-ai-watchdog.env}"

# Explicit environment variables win over the env file (lets ops/tests override
# a single knob, e.g. FIXED_URL, without editing the root-only config).
_cfg_vars="FIXED_URL CNB_ACCOUNTS_FILE CNB_API WATCHDOG_LOG WATCHDOG_STATE_DIR PROBE_TIMEOUT START_COOLDOWN POLL_INTERVAL POLL_MAX REGISTER_WAIT FAKEDEATH_THRESHOLD FAKEDEATH_COOLDOWN FAKEDEATH_STOP_WAIT PYTHON"
declare -A _pre=()
for _v in $_cfg_vars; do _pre[$_v]="${!_v:-}"; done
[ -f "$ENV_FILE" ] && . "$ENV_FILE"
for _v in $_cfg_vars; do
  if [ -n "${_pre[$_v]}" ]; then printf -v "$_v" '%s' "${_pre[$_v]}"; fi
done
unset _pre _v

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

LOG="${WATCHDOG_LOG:-/var/log/cnb-ai-watchdog.log}"
STATE_DIR="${WATCHDOG_STATE_DIR:-/var/lib/cnb-ai-watchdog}"
FIXED="${FIXED_URL:-}"
ACCOUNTS="${CNB_ACCOUNTS_FILE:-/etc/cnb-ai/config/accounts.json}"
API="${CNB_API:-https://api.cnb.cool}"
PYTHON="${PYTHON:-python3}"

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }

# Fail fast on incomplete configuration. An empty FIXED_URL would otherwise look
# like an unhealthy probe, and probing a shared domain is the one check that is
# worth reporting before any account work.
[ -n "$FIXED" ] || { log "CONFIG: FIXED_URL missing (see $ENV_FILE); exiting without probing"; exit 78; }
[ -f "$ACCOUNTS" ] || { log "CONFIG: account registry $ACCOUNTS missing; exiting without probing"; exit 78; }

# Tunables (overridable from the env file)
PROBE_TIMEOUT="${PROBE_TIMEOUT:-10}"       # seconds per probe
START_COOLDOWN="${START_COOLDOWN:-600}"    # 10 min: never hammer workspace/start
POLL_INTERVAL="${POLL_INTERVAL:-15}"       # seconds between recovery polls
POLL_MAX="${POLL_MAX:-300}"                # 5 min recovery budget after a start
REGISTER_WAIT="${REGISTER_WAIT:-90}"       # seconds to wait after a re-register
FAKEDEATH_THRESHOLD="${FAKEDEATH_THRESHOLD:-5}"  # consecutive failures before stop+start
FAKEDEATH_COOLDOWN="${FAKEDEATH_COOLDOWN:-1800}" # 30 min between fake-deaths
FAKEDEATH_STOP_WAIT="${FAKEDEATH_STOP_WAIT:-5}"  # sleep between stop and start

mkdir -p "$STATE_DIR" 2>/dev/null || true
LOCK="$STATE_DIR/watchdog.lock"

if [ -f "$LOG" ] && [ "$(stat -c%s "$LOG" 2>/dev/null || echo 0)" -gt 5242880 ]; then
  mv -f "$LOG" "$LOG.1" 2>/dev/null || true
fi
touch "$LOG" 2>/dev/null || true

# One-line, length-capped helper so log lines stay readable.
oneline() { printf '%s' "$1" | tr '\n\r\t' '   ' | head -c "${2:-200}"; }

# probe_url: 0 = healthy, 1 = unhealthy. Sets PROBE_CODE / PROBE_BODY.
# Healthy means HTTP 200 with a JSON body whose status is "ok".
probe_url() {
  local url="$1" raw code body
  raw=$(curl -s --max-time "$PROBE_TIMEOUT" -w '\n%{http_code}' "$url" 2>/dev/null) || true
  if [ -z "$raw" ]; then
    PROBE_CODE="000"; PROBE_BODY="(no response / timeout)"
    return 1
  fi
  code="${raw##*$'\n'}"
  case "$code" in
    [0-9][0-9][0-9]) ;;
    *) code="000" ;;
  esac
  body="${raw%$'\n'*}"
  PROBE_CODE="$code"
  PROBE_BODY="$body"
  [ "$code" = "200" ] || return 1
  printf '%s' "$body" | "$PYTHON" -c '
import json, sys
try:
    doc = json.load(sys.stdin)
except (ValueError, OSError):
    sys.exit(1)
sys.exit(0 if isinstance(doc, dict) and doc.get("status") == "ok" else 1)
'
}

# probe_relay: 0 = relay alive, 1 = not. The relay's own /healthz is bare `ok`
# (it deliberately leaks no repo identity), so only the status code is checked
# here; per-account upstream health is judged by probe_url.
probe_relay() {
  local raw code
  raw=$(curl -s --max-time "$PROBE_TIMEOUT" -o /dev/null -w '%{http_code}' "$1" 2>/dev/null) || true
  case "$raw" in
    2[0-9][0-9]) PROBE_CODE="$raw"; return 0 ;;
    '') PROBE_CODE="000"; return 1 ;;
    *) PROBE_CODE="$raw"; return 1 ;;
  esac
}

# api_call <method> <url> [json_body] [timeout]: CNB OpenAPI request with the
# account's personal token. Sets API_CODE and API_BODY.
api_call() {
  local token="$1" method="$2" url="$3" data="${4:-}" timeout="${5:-30}" raw
  local args=(-s --max-time "$timeout" -X "$method" "$url"
              -H "Authorization: Bearer $token"
              -H 'Content-Type: application/json'
              -H 'Accept: application/json'
              -w '\n%{http_code}')
  [ -n "$data" ] && args+=(-d "$data")
  raw=$(curl "${args[@]}" 2>/dev/null) || true
  if [ -z "$raw" ]; then
    API_CODE="000"; API_BODY="(no response / timeout)"
    return 1
  fi
  API_CODE="${raw##*$'\n'}"
  case "$API_CODE" in [0-9][0-9][0-9]) ;; *) API_CODE="000" ;; esac
  API_BODY="${raw%$'\n'*}"
  return 0
}

# Each account is emitted as one line: id<TAB>repo<TAB>token<TAB>reg_token<TAB>port<TAB>upstream
# The registry is the single source of truth; a malformed file is a config error.
account_lines() {
  "$PYTHON" - "$ACCOUNTS" <<'PY'
import json, sys
try:
    doc = json.load(open(sys.argv[1], encoding='utf-8'))
except (OSError, ValueError) as exc:
    print('ERROR %s' % exc, file=sys.stderr)
    sys.exit(1)
for account_id, entry in sorted((doc.get('accounts') or {}).items()):
    if not entry.get('repo') or not entry.get('cnb_token'):
        continue
    print('\t'.join(str(x or '') for x in (
        account_id, entry.get('repo'), entry.get('cnb_token'),
        entry.get('reg_token'), entry.get('port') or 9001, entry.get('upstream'))))
PY
}

# list_running_info <token> <repo>: sets LIST_INFO="<sn> <business_id>" for the
# newest status=running workspace (empty on failure/running none).
# Exit: 0 = found, 1 = none running, 2 = API/parse error, 3 = transitioning.
LIST_INFO=""
list_running_info() {
  LIST_INFO=""
  api_call "$1" GET "$API/workspace/list?slug=$2" "" 20 || return 2
  [ "$API_CODE" = "200" ] || return 2
  LIST_INFO=$(printf '%s' "$API_BODY" | "$PYTHON" -c '
import sys, json
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(2)
if not isinstance(d, dict):
    sys.exit(2)
items = d.get("list", d.get("data"))
if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
    sys.exit(2)
running = [x for x in items if str(x.get("status", "")).lower() == "running"]
running.sort(key=lambda x: str(x.get("create_time") or ""), reverse=True)
if not running:
    transitional = {"starting", "pending", "creating", "stopping"}
    sys.exit(3 if any(str(x.get("status", "")).lower() in transitional for x in items) else 1)
sn = running[0].get("sn") or ""
bid = running[0].get("business_id") or ""
if not sn or not bid:
    sys.exit(2)
print("%s %s" % (sn, bid))
')
}

# register_upstream <reg_token> <business_id> <reg_url> <port>: point the account
# at that workspace. The registration service re-checks health before switching.
register_upstream() {
  local rt="$1" bid="$2" url="$3" port="$4" uri resp
  uri="https://${bid}-${port}.cnb.run"
  resp=$(curl -s --max-time 45 -X POST "$url" \
           -H "X-Reg-Token: $rt" -H 'Content-Type: application/json' \
           -d "{\"uri\":\"$uri\"}" 2>/dev/null) || true
  log "REGISTER: uri=$uri resp=$(oneline "$resp" 200)"
  case "$resp" in
    *'"ok": true'*|*'"ok":true'*) return 0 ;;
  esac
  return 1
}

# start_workspace <token> <repo>: dispatch workspace/start (only when nothing is
# running), with a 10-minute cooldown so a slow boot is never duplicated.
start_workspace() {
  local token="$1" repo="$2" now last
  now=$(date +%s)
  last=$(cat "$LAST_START_FILE" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  if [ $((now - last)) -lt "$START_COOLDOWN" ]; then
    log "START: cooling down ($((now - last))s < ${START_COOLDOWN}s since last dispatch), skip"
    return 1
  fi
  api_call "$token" POST "$API/$repo/-/workspace/start" '{"branch":"main"}' 60
  log "START: workspace/start http=$API_CODE resp=$(oneline "$API_BODY" 300)"
  case "$API_BODY" in
    *'"sn"'*)
      printf '%s\n' "$now" > "$LAST_START_FILE"
      return 0
      ;;
  esac
  return 1
}

# fake_death <token> <repo> <expected_sn>: SECOND-LEVEL recovery for "workspace
# alive, proxy dead". Stops the running workspace and starts a fresh one.
#   - only ever stops an sn that workspace/list reports status=running right now;
#   - 30 min cooldown (state file last_fakedeath) to avoid stop/start loops;
#   - every failure is logged and returns non-zero, never retried in a loop.
fake_death() {
  local token="$1" repo="$2" sn="$3" now last info fresh_sn fresh_bid
  now=$(date +%s)
  last=$(cat "$LAST_FAKEDEATH_FILE" 2>/dev/null || echo 0)
  case "$last" in ''|*[!0-9]*) last=0 ;; esac
  if [ $((now - last)) -lt "$FAKEDEATH_COOLDOWN" ]; then
    log "FAKEDEATH: cooling down ($((now - last))s < ${FAKEDEATH_COOLDOWN}s since last fake-death), skip"
    return 1
  fi
  # Re-read workspace/list right before stopping: never stop a non-running sn.
  list_running_info "$token" "$repo"
  local list_rc=$?
  info="$LIST_INFO"
  if [ "$list_rc" -ne 0 ] || [ -z "$info" ]; then
    log "FAKEDEATH: no running workspace visible right now (list_rc=$list_rc), abort without stop"
    return 1
  fi
  read -r fresh_sn fresh_bid <<< "$info"
  if [ -z "${fresh_sn:-}" ]; then
    log "FAKEDEATH: workspace/list returned an empty sn, abort without stop"
    return 1
  fi
  if [ "$fresh_sn" != "$sn" ]; then
    log "FAKEDEATH: running sn changed ($sn -> $fresh_sn), abort; fresh workspace gets its own recovery window"
    echo 0 > "$FAIL_FILE"
    return 1
  fi
  log "FAKEDEATH: stop sn=$sn business_id=$fresh_bid (direct health already failed twice)"
  api_call "$token" POST "$API/workspace/stop" "{\"sn\":\"$sn\"}" 30
  log "FAKEDEATH: stop sn=$sn http=$API_CODE resp=$(oneline "$API_BODY" 300)"
  case "$API_CODE" in
    2*) ;;
    *)
      log "WARN: FAKEDEATH stop failed (http=$API_CODE), abort without start"
      return 1
      ;;
  esac
  # Cooldown starts as soon as the stop is accepted.
  printf '%s\n' "$now" > "$LAST_FAKEDEATH_FILE"
  sleep "$FAKEDEATH_STOP_WAIT"
  api_call "$token" POST "$API/$repo/-/workspace/start" '{"branch":"main"}' 60
  log "FAKEDEATH: start http=$API_CODE resp=$(oneline "$API_BODY" 300)"
  case "$API_BODY" in
    *'"sn"'*)
      printf '%s\n' "$now" > "$LAST_START_FILE"
      return 0
      ;;
  esac
  log "WARN: FAKEDEATH start response unexpected; next run falls back to list/start"
  return 1
}

# poll_recover <token> <repo> <reg_url> <port> <budget_seconds>: wait for the
# registered upstream, re-registering the current workspace whenever it appears.
poll_recover() {
  local token="$1" repo="$2" url="$3" port="$4" budget="$5" deadline info
  deadline=$(( $(date +%s) + budget ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    sleep "$POLL_INTERVAL"
    list_running_info "$token" "$repo" || true
    info="$LIST_INFO"
    if [ -n "$info" ]; then
      local _sn _bid
      read -r _sn _bid <<< "$info"
      if [ -n "${_bid:-}" ]; then register_upstream "$REG_TOKEN" "$_bid" "$url" "$port" || true; fi
      sleep 3
      if probe_url "https://${_bid}-${port}.cnb.run/health"; then return 0; fi
    fi
  done
  return 1
}

mark_ok() {
  printf 'last_ok=%s %s\n' "$(date -Is)" "$1" > "$STATE_FILE"
  echo 0 > "$FAIL_FILE"
}

recover_account() {
  local account_id="$1" repo="$2" token="$3" reg_token="$4" port="$5" upstream="$6"
  local fails run_sn run_bid info rc deadline previous_sn
  FAIL_FILE="$STATE_DIR/fail_count.$account_id"
  FAIL_TARGET_FILE="$STATE_DIR/failure_target.$account_id"
  LAST_START_FILE="$STATE_DIR/last_start.$account_id"
  LAST_FAKEDEATH_FILE="$STATE_DIR/last_fakedeath.$account_id"
  STATE_FILE="$STATE_DIR/state.$account_id"
  REG_TOKEN="$reg_token"
  local reg_url="$EXTERNAL_URL/ops/register"

  # A registered upstream is probed directly: that is the exact target the relay
  # uses, so it detects a recycled workspace even while another account is fine.
  if [ -n "$upstream" ] && probe_url "https://$upstream/health"; then
    fails=$(cat "$FAIL_FILE" 2>/dev/null || echo 0)
    case "$fails" in ''|*[!0-9]*) fails=0 ;; esac
    if [ "$fails" -gt 0 ]; then
      log "OK: account=$account_id upstream healthy again (cleared $fails failed probe(s))"
      mark_ok "state=healthy account=$account_id"
    fi
    return 0
  fi

  fails=$(cat "$FAIL_FILE" 2>/dev/null || echo 0)
  case "$fails" in ''|*[!0-9]*) fails=0 ;; esac
  fails=$((fails + 1))
  echo "$fails" > "$FAIL_FILE"
  log "UNHEALTHY: account=$account_id upstream=${upstream:-none} probe http=$PROBE_CODE body=$(oneline "$PROBE_BODY" 160) fails=$fails"

  list_running_info "$token" "$repo"
  rc=$?
  info="$LIST_INFO"
  run_sn=""
  run_bid=""
  case "$rc" in
    0)
      read -r run_sn run_bid <<< "$info"
      log "LIST: account=$account_id newest running sn=$run_sn business_id=$run_bid"
      previous_sn=$(cat "$FAIL_TARGET_FILE" 2>/dev/null || true)
      if [ "$previous_sn" != "$run_sn" ]; then
        # Failure history belongs to one generation. A newly running workspace
        # must receive a full grace period even when the old generation failed.
        fails=1
        echo "$fails" > "$FAIL_FILE"
        printf '%s\n' "$run_sn" > "$FAIL_TARGET_FILE"
      fi
      ;;
    1)
      log "LIST: account=$account_id no running workspace"
      printf '\n' > "$FAIL_TARGET_FILE"
      ;;
    3)
      log "LIST: account=$account_id workspace transition in progress; do not duplicate start"
      return 0
      ;;
    *)
      log "ERROR: account=$account_id workspace/list failed (API auth/network? http=$API_CODE); will retry next minute"
      return 1
      ;;
  esac

  if [ -n "${run_sn:-}" ]; then
    register_upstream "$REG_TOKEN" "$run_bid" "$reg_url" "$port" || log "WARN: /ops/register did not report ok"
    deadline=$(( $(date +%s) + REGISTER_WAIT ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
      sleep 5
      if probe_url "https://${run_bid}-${port}.cnb.run/health"; then
        log "RECOVERED: account=$account_id healthy after re-register (business_id=$run_bid, http=$PROBE_CODE)"
        mark_ok "state=healthy account=$account_id business_id=$run_bid recovery=re-register"
        return 0
      fi
    done
    log "WARN: account=$account_id still unhealthy ${REGISTER_WAIT}s after re-register (business_id=$run_bid); workspace proxy may be down"

    if [ "$fails" -ge "$FAKEDEATH_THRESHOLD" ]; then
      log "FAKEDEATH: account=$account_id escalating (fail_count=$fails >= $FAKEDEATH_THRESHOLD, running sn=$run_sn)"
      if fake_death "$token" "$repo" "$run_sn"; then
        if poll_recover "$token" "$repo" "$reg_url" "$port" "$POLL_MAX"; then
          log "RECOVERED: account=$account_id healthy after fake-death restart (http=$PROBE_CODE)"
          mark_ok "state=healthy account=$account_id recovery=fake-death sn=$run_sn"
          return 0
        fi
        log "ERROR: account=$account_id not recovered within ${POLL_MAX}s after fake-death restart"
        return 1
      fi
      log "WARN: account=$account_id fake-death not executed (cooldown/abort, see FAKEDEATH lines above)"
    fi
    return 1
  fi

  log "ACTION: account=$account_id no running workspace -> dispatch workspace/start"
  if ! start_workspace "$token" "$repo"; then
    log "WARN: account=$account_id workspace/start not dispatched (cooldown or API error); retry next minute"
    return 1
  fi
  if poll_recover "$token" "$repo" "$reg_url" "$port" "$POLL_MAX"; then
    log "RECOVERED: account=$account_id healthy after workspace start (http=$PROBE_CODE)"
    mark_ok "state=healthy account=$account_id recovery=workspace-start"
    return 0
  fi
  log "ERROR: account=$account_id not recovered within ${POLL_MAX}s after workspace/start dispatch"
  return 1
}

# ---------------------------------------------------------------- main ----
# All state reads/writes, including healthy resets and failure increments, are
# serialized. Skipped cron invocations must not count against an active run.
exec 9>"$LOCK" || { log "ERROR: cannot open lock $LOCK"; exit 1; }
if ! flock -n 9; then
  log "SKIP: another watchdog run holds the lock; leaving it alone"
  exit 0
fi

if ! probe_relay "$FIXED"; then
  log "UNHEALTHY: relay http=$PROBE_CODE at $FIXED (per-account recovery still runs)"
fi

# The fixed domain is the public entry point; its host also gives /ops/register.
EXTERNAL_URL="${EXTERNAL_URL:-$(printf '%s' "$FIXED" | sed -e 's#^\(https\?://[^/]*\).*#\1#' -e 's#/health$##')}"

lines=$(account_lines) || { log "ERROR: cannot read account registry $ACCOUNTS"; exit 1; }
if [ -z "$lines" ]; then
  log "CONFIG: no account in $ACCOUNTS is both pushable and registered; nothing to watch"
  exit 0
fi

failed=0
while IFS=$'\t' read -r account_id repo token reg_token port upstream; do
  [ -n "${account_id:-}" ] || continue
  recover_account "$account_id" "$repo" "$token" "${reg_token:-}" "${port:-9001}" "${upstream:-}" || failed=$((failed + 1))
done <<< "$lines"

exit $([ "$failed" -eq 0 ] && echo 0 || echo 1)
