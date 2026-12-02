#!/bin/bash
# install.sh - install / refresh the multi-account CBN relay on the relay VPS.
#
# Idempotent: safe to re-run after a `git pull`. It installs files, renders the
# nginx vhost for your domain, seeds the account registry, and restarts the
# services. It never touches other vhosts on the box.
#
#   sudo ./install.sh --domain ai.example.com [--email you@example.com] [--yes]
#
# Options:
#   --domain DOMAIN      your fixed domain (A/AAAA record must already point here)
#   --email  EMAIL       if given, obtain/renew the certificate with certbot
#   --port   PORT        workspace proxy port (default 9001)
#   --skip-tls           do not touch certificates (use an existing pair)
#   --yes                non-interactive; also implied when stdin is not a terminal
#
# After a successful run:
#   1. create one account per CNB account you want to serve (see the summary)
#   2. fill /etc/cnb-ai-watchdog.env from deploy/env/cnb-ai-watchdog.env.example
#   3. add each account's REG_TOKEN to its CNB secrets repo and set REGISTER_URL
# ---------------------------------------------------------------------------
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOMAIN=""
EMAIL=""
PORT="9001"
SKIP_TLS=0
ASSUME_YES=0

while [ $# -gt 0 ]; do
  case "$1" in
    --domain)
      if [ $# -lt 2 ]; then echo "--domain requires a value" >&2; exit 2; fi
      DOMAIN="$2"; shift 2 ;;
    --email)
      if [ $# -lt 2 ]; then echo "--email requires a value" >&2; exit 2; fi
      EMAIL="$2"; shift 2 ;;
    --port)
      if [ $# -lt 2 ]; then echo "--port requires a value" >&2; exit 2; fi
      PORT="$2"; shift 2 ;;
    --skip-tls) SKIP_TLS=1; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    -h|--help) sed -n '2,/^# ---/p' "$0" | sed '$d'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

# A non-interactive run (cron, `ssh host '...'`, CI) must never block on a prompt
# and must never abort the install because `read` hit EOF under `set -e`.
if [ ! -t 0 ]; then
  ASSUME_YES=1
fi

if [ -z "$DOMAIN" ]; then
  echo "--domain is required, e.g. --domain ai.example.com" >&2
  exit 2
fi
# The domain is interpolated into nginx, filesystem and certificate paths. Reject
# path separators, whitespace and nginx/sed metacharacters before any file write.
if [ "${#DOMAIN}" -gt 253 ] || [[ ! "$DOMAIN" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$ ]]; then
  echo "--domain must be a DNS hostname (letters, digits, dots and inner hyphens)" >&2
  exit 2
fi
# This port is rendered into the put-account summary and the workspace URI shown
# to the operator. Validate it once so an invalid value cannot reach either place.
if [[ ! "$PORT" =~ ^[0-9]+$ ]] || [ "${#PORT}" -gt 5 ] || [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "--port must be an integer in 1..65535" >&2
  exit 2
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "must run as root (it installs systemd units and rewrites nginx config)" >&2
  exit 1
fi

say() { printf '\n== %s\n' "$*"; }
REG_DIR=/etc/cnb-ai/config
ACCOUNTS="$REG_DIR/accounts.json"

say "1/8 checking prerequisites"
for bin in nginx python3 curl openssl; do
  command -v "$bin" >/dev/null || { echo "missing: $bin" >&2; exit 1; }
done
# Pillow is required for image reduction; orjson is an optional accelerator.
# cnb_accounts.py reads the registry for both the relay and the register service.
python3 - <<'PY' || { echo "Pillow missing: pip3 install pillow (or apt install python3-pil)" >&2; exit 1; }
import PIL  # noqa: F401
PY
python3 -c 'import orjson' 2>/dev/null || echo "note: orjson not installed (optional, falls back to json)"

say "2/8 installing relay code to /opt/cnb-imgre"
install -d -m 755 /opt/cnb-imgre
install -m 755 "$SRC_DIR/deploy/imgsanitize.py"    /opt/cnb-imgre/imgsanitize.py
install -m 755 "$SRC_DIR/deploy/cnb-register.py"   /opt/cnb-imgre/cnb-register.py
install -m 644 "$SRC_DIR/deploy/image_budget.py"   /opt/cnb-imgre/image_budget.py
install -m 644 "$SRC_DIR/deploy/cnb_accounts.py"   /opt/cnb-imgre/cnb_accounts.py
# The pool's quota detection and cursor live in their own module; both the relay
# and the CLI import it by path, so it must sit beside them.
install -m 644 "$SRC_DIR/deploy/cnb_pool.py"       /opt/cnb-imgre/cnb_pool.py

say "3/8 installing register service"
install -d -m 700 /etc/cnb-ai /etc/cnb-ai/config
# The registry holds per-account client-key digests and CNB tokens: root only.
if [ ! -f "$ACCOUNTS" ]; then
  printf '{\n  "version": 1,\n  "accounts": {}\n}\n' > "$ACCOUNTS"
  chmod 600 "$ACCOUNTS"
  echo "seeded empty account registry at $ACCOUNTS"
else
  chmod 600 "$ACCOUNTS"
  echo "kept existing account registry at $ACCOUNTS"
fi
# The CLI must be executable on its own; the services import the same module
# from /opt/cnb-imgre through the unit's PYTHONPATH. Do not copy cnb_pool.py
# beside it: Python puts the running script's directory first on sys.path, so a
# second copy would shadow the installed module and an upgrade that forgot to
# refresh it would turn `show-pool` into an AttributeError.
install -m 755 "$SRC_DIR/deploy/cnb_accounts.py" /usr/local/bin/cnb_accounts.py
rm -f /usr/local/bin/cnb_pool.py
# Upgrading from the single-account layout: that copy is no longer the one the
# unit runs, and a stale second copy only invites editing the wrong file.
rm -f /usr/local/bin/cnb-register.py
install -m 644 "$SRC_DIR/deploy/systemd/cnb-register.service" /etc/systemd/system/
# Adopt a pre-multi-account install: the old shared REG_TOKEN plus the client key
# the workspace was started with become the `primary` account.
REG_ENV=/root/.cnb/register.env
if [ ! -f "$REG_ENV" ]; then
  install -d -m 700 /root/.cnb
  NEW_TOKEN="$(openssl rand -hex 24)"
  umask 077
  printf 'REG_TOKEN=%s\n' "$NEW_TOKEN" > "$REG_ENV"
  chmod 600 "$REG_ENV"
  echo "generated REG_TOKEN for the first account: $NEW_TOKEN"
else
  chmod 600 "$REG_ENV"
  echo "kept existing $REG_ENV"
fi

say "4/8 installing request relay service"
install -m 644 "$SRC_DIR/deploy/systemd/cnb-imgsanitize.service" /etc/systemd/system/

say "5/8 installing nginx pieces"
# The multi-account design needs no nginx upstream map: the relay picks the
# upstream per request from accounts.json. Remove the old single-upstream map so
# a stale file cannot mislead an operator.
if [ -f /etc/nginx/conf.d/cnb-ai-upstream.conf ]; then
  mv -f /etc/nginx/conf.d/cnb-ai-upstream.conf /etc/nginx/conf.d/cnb-ai-upstream.conf.removed
  echo "retired /etc/nginx/conf.d/cnb-ai-upstream.conf (upgrades keep it as .removed)"
fi
install -m 644 "$SRC_DIR/deploy/nginx/conf.d/cnb-imgsanitize.conf" /etc/nginx/conf.d/
install -m 644 "$SRC_DIR/deploy/nginx/conf.d/cnb-register-ratelimit.conf" /etc/nginx/conf.d/

VHOST=/etc/nginx/sites-available/"$DOMAIN"
if [ -f "$VHOST" ] && [ "$ASSUME_YES" -ne 1 ]; then
  echo "$VHOST already exists; overwrite it? [y/N]"
  # `read` returns non-zero on EOF, which would abort the whole install under -e.
  answer=""
  read -r answer || true
  case "$answer" in y|Y) ;; *) echo "kept existing vhost"; VHOST_KEEP=1 ;; esac
fi
if [ "${VHOST_KEEP:-0}" -ne 1 ]; then
  install -d -m 755 /etc/nginx/sites-available /etc/nginx/sites-enabled
  sed -e "s#ai\.example\.com#${DOMAIN}#g" "$SRC_DIR/deploy/nginx/sites-available/ai.example.com" > "$VHOST"
  chmod 644 "$VHOST"
  echo "rendered $VHOST"
fi
ln -sfn "$VHOST" /etc/nginx/sites-enabled/"$DOMAIN"

say "6/8 checking TLS"
CERT=/etc/letsencrypt/live/"$DOMAIN"/fullchain.pem
if [ "$SKIP_TLS" -eq 1 ]; then
  echo "skipped (--skip-tls): make sure $CERT exists or edit ssl_certificate in $VHOST"
elif [ -f "$CERT" ]; then
  echo "certificate present: $CERT"
elif [ -n "$EMAIL" ]; then
  echo "obtaining Let's Encrypt certificate for $DOMAIN"
  # Serve the http-01 challenge from the port-80 vhost we already installed.
  certbot certonly --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "$EMAIL" || {
    echo "certbot failed; the vhost points at a certificate that does not exist yet." >&2
    echo "Fix DNS/TLS, then re-run: certbot certonly --nginx -d $DOMAIN" >&2
  }
else
  echo "no certificate and no --email; nginx -t will fail until $CERT exists" >&2
fi

say "7/8 enabling services"
systemctl daemon-reload
systemctl enable cnb-register cnb-imgsanitize >/dev/null 2>&1 || true
systemctl restart cnb-register cnb-imgsanitize
if nginx -t; then
  systemctl reload nginx 2>/dev/null || systemctl restart nginx
else
  echo "nginx -t FAILED; fix the reported error before traffic reaches the relay" >&2
  exit 1
fi

say "8/8 local health check"
sleep 1
curl -sf --max-time 5 http://127.0.0.1:9004/healthz >/dev/null && echo "relay :9004 responding" || echo "warning: relay :9004 not responding yet"
systemctl is-active cnb-register cnb-imgsanitize nginx
echo
python3 /usr/local/bin/cnb_accounts.py --path "$ACCOUNTS" list || true
cat <<EOF

----------------------------------------------------------------
Installed. Remaining manual steps:

  * Add one account per CNB account. The client key is what callers send and
    also what that account's workspace was started with (PROXY_KEY):

      install -d -m 700 $REG_DIR
      printf '%s' '<client key>'  > /root/.cnb/key.<id>; chmod 600 /root/.cnb/key.<id>
      printf '%s' '<CNB personal token>' > /root/.cnb/cnb.<id>; chmod 600 /root/.cnb/cnb.<id>
      python3 /usr/local/bin/cnb_accounts.py --path $ACCOUNTS put-account \\
        --id <id> --key-file /root/.cnb/key.<id> --repo <org>/<repo> \\
        --port $PORT --reg-token \$(openssl rand -hex 24) \\
        --cnb-token-file /root/.cnb/cnb.<id>
      python3 /usr/local/bin/cnb_accounts.py --path $ACCOUNTS list

    Keep each printed reg_token: it goes into that account's private secrets
    repo, where the workspace reads REG_TOKEN for self-registration.

  * Watchdog config (recommended):
      cp $SRC_DIR/deploy/env/cnb-ai-watchdog.env.example /etc/cnb-ai-watchdog.env
      edit it (FIXED_URL), chmod 600
      install -m 755 $SRC_DIR/deploy/cnb-ai-watchdog.sh /usr/local/bin/cnb-ai-watchdog.sh
      echo '* * * * * /usr/local/bin/cnb-ai-watchdog.sh >/dev/null 2>&1' | crontab -

  * CNB side, per account: put that account's REG_TOKEN and the shared
      REGISTER_URL=https://$DOMAIN/ops/register
    in its private secrets repo (see README, "部署" step 2-3).

  * Verify from a client network:
      curl https://$DOMAIN/healthz
      ./smoke-test.sh    # BASE_URL=https://$DOMAIN PROXY_KEY=... ./smoke-test.sh

  * After a certbot renewal, re-check that the vhost still contains the
    resolver-free relay location and no upstream map, then:
      nginx -t && systemctl reload nginx
----------------------------------------------------------------
EOF
