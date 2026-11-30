#!/bin/bash
# Bootstrap the relay's account registry and credit pool on a running install.
#
# Idempotent and safe to re-run: each step rewrites only what it owns, and the
# relay hot-reloads the registry on its next request (no restart, no downtime).
#
#   sudo ./bootstrap-accounts.sh [--domain ai.example.com]
#
# Account secrets it expects (created once, out of band; never committed):
#   /root/.cnb/key.<id>   client key  (also that workspace's PROXY_KEY)
#   /root/.cnb/reg.<id>   REG_TOKEN   (must match that workspace's secrets repo)
#   /root/.cnb/cnb.<id>   CNB personal access token (watchdog only)
#
# The pool is written only when the system key file exists, so a two-account
# install keeps working unchanged until you opt in.
# ---------------------------------------------------------------------------
set -euo pipefail

DOMAIN=ai.example.com
REG_DIR=/etc/cnb-ai/config
ACCOUNTS="$REG_DIR/accounts.json"
STATE="$REG_DIR/pool-state.json"
CLI=/usr/local/bin/cnb_accounts.py
# Highest priority first. Edit this list to re-order; the whole chain is
# rewritten each run, and the cursor is left alone (a re-prioritisation must not
# silently move live traffic).
CHAIN="primary beta gamma"
# Which CNB repository serves each account's workspace proxy, by account id.
# A id with no entry here keeps whatever repository the registry already holds.
REPO_OF_primary="<org-alpha>/cnb2dsh"
REPO_OF_beta="<org-beta>/cnb2dsh"
REPO_OF_gamma="<org-gamma>/cnb2dsh"
# Optional: the system key every pool request carries.
SYSTEM_KEY_FILE=/root/.cnb/pool.key

while [ $# -gt 0 ]; do
  case "$1" in
    --domain) DOMAIN="${2:?}"; shift 2 ;;
    --chain)  CHAIN="${2:?}"; shift 2 ;;
    --system-key-file) SYSTEM_KEY_FILE="${2:?}"; shift 2 ;;
    -h|--help) sed -n '2,/^# ---/p' "$0" | sed '$d'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "must run as root" >&2
  exit 1
fi
for bin in python3 openssl; do
  command -v "$bin" >/dev/null || { echo "missing: $bin" >&2; exit 1; }
done
[ -f "$CLI" ] || { echo "missing $CLI; run install.sh first" >&2; exit 1; }
install -d -m 700 "$REG_DIR"

say() { printf '\n== %s\n' "$*"; }
say "registry: $ACCOUNTS"
python3 "$CLI" --path "$ACCOUNTS" list || true

# Every enabled account must have a client key and a registration token: the
# relay routes by client key and the workspace registers with its reg token, so a
# missing file is a deployment bug worth stopping for rather than guessing past.
for id in $CHAIN; do
  [ -f "/root/.cnb/key.$id" ] || { echo "missing /root/.cnb/key.$id" >&2; exit 1; }
  [ -f "/root/.cnb/reg.$id" ] || { echo "missing /root/.cnb/reg.$id" >&2; exit 1; }
  # The repository name is deployment data, not a secret: read it from the
  # per-account variable above so no real organization name is committed here.
  repo_var="REPO_OF_$id"
  repo="${!repo_var:-}"
  args=(--id "$id" --key-file "/root/.cnb/key.$id" \
        --reg-token "$(cat "/root/.cnb/reg.$id")" --port 9001)
  [ -n "$repo" ] && args+=(--repo "$repo")
  [ -f "/root/.cnb/cnb.$id" ] && args+=(--cnb-token-file "/root/.cnb/cnb.$id")
  python3 "$CLI" --path "$ACCOUNTS" put-account "${args[@]}"
done

if [ -f "$SYSTEM_KEY_FILE" ]; then
  say "pool chain: $CHAIN"
  chain_csv="$(echo "$CHAIN" | tr ' ' ',')"
  python3 "$CLI" --path "$ACCOUNTS" put-pool --chain "$chain_csv" --key-file "$SYSTEM_KEY_FILE"
  python3 "$CLI" --path "$ACCOUNTS" show-pool --state "$STATE"
else
  echo "no $SYSTEM_KEY_FILE: keeping the pool as configured (if any)"
fi

say "final registry"
python3 "$CLI" --path "$ACCOUNTS" list
python3 - <<'PY'
import json, sys
path = '/etc/cnb-ai/config/accounts.json'
doc = json.load(open(path, encoding='utf-8'))
missing = [aid for aid, entry in doc['accounts'].items() if not entry.get('upstream')]
if missing:
    print('note: no workspace registered yet for: %s (cron/watchdog will fill this in)'
          % ','.join(sorted(missing)))
PY
