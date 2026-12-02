#!/usr/bin/env python3
"""Receive workspace registrations for every account and publish them atomically.

Each account owns one registration token. A POST /register with X-Reg-Token is
attributed to the account whose token matches; the reported workspace is
health-checked directly, and only then written into the account registry
(``/etc/cnb-ai/config/accounts.json``). The relay watches that file, so switching an
account's upstream needs no nginx reload and no relay restart.

The service is passive: deploy/start.sh and the watchdog POST /register. It
listens on loopback and nginx exposes /ops/register. Handlers are threaded so a
slow client or health probe cannot block other accounts; registry writes are
serialized and merged under a cross-process flock. See docs/DEPLOYMENT.md.
"""
import json
import os
import re
import socket
import sys
import threading
import urllib.error
import urllib.request
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cnb_accounts

CONF = {
    'accounts': os.environ.get('CNB_ACCOUNTS_FILE', cnb_accounts.DEFAULT_PATH),
    'env_file': os.environ.get('REGISTER_ENV_FILE', '/root/.cnb/register.env'),
    'seed_key_file': os.environ.get('REGISTER_SEED_KEY_FILE', '/root/.cnb/client-key'),
    'listen_port': int(os.environ.get('REGISTER_PORT', '9003')),
    'default_port': int(os.environ.get('UPSTREAM_PORT', '9001')),
    'health_timeout': float(os.environ.get('REGISTER_HEALTH_TIMEOUT', '5')),
    'read_timeout': float(os.environ.get('REGISTER_READ_TIMEOUT', '10')),
}
# <business_id>-<port>.cnb.run; the workspace may report {{port}} unrendered.
URI_RE = re.compile(r'^https://([a-z0-9]+)-(?:\{\{port\}\}|([0-9]{1,5}))\.cnb\.run$')

# Only one in-flight registration may read-modify-write the registry. Candidate
# health probes stay outside this gate (and outside the cross-process flock), so
# a slow workspace cannot block registration for every other account.
_registry_write_gate = threading.Lock()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_health_opener = urllib.request.build_opener(
    urllib.request.ProxyHandler({}), _NoRedirect)


def read_registry():
    """Current registry, or an empty one when the file does not exist yet.

    A registry that exists but cannot be read or validated is never reported as
    empty: treat "missing" and "unusable" as different conditions, because
    `seed_primary()` writes what it reads back, and collapsing a corrupt file to
    `{}` would make that write erase every account. Callers answer `None` with a
    503 instead of guessing.
    """
    if os.path.exists(CONF['accounts']):
        try:
            return cnb_accounts.load(CONF['accounts'])
        except cnb_accounts.RegistryError as exc:
            print('register: registry unusable (%s); refusing to treat it as empty' % exc,
                  file=sys.stderr)
            return None
    return {'version': cnb_accounts.VERSION, 'accounts': {}}


def candidate_healthy(host):
    """Does https://<host>/health answer 200 with the workspace proxy's JSON?"""
    try:
        with _health_opener.open('https://%s/health' % host,
                                 timeout=CONF['health_timeout']) as response:
            if response.status != 200:
                return False
            body = response.read(65537)
            if len(body) > 65536:
                return False
            doc = json.loads(body)
            return isinstance(doc, dict) and doc.get('status') == 'ok'
    except (OSError, ValueError, urllib.error.URLError, HTTPException):
        return False


def register(token, business_id, port):
    """Point one account at a workspace, after proving that workspace is healthy.

    `business_id` is the CNB workspace's id (the `-<port>.cnb.run` host prefix),
    never a full host. Returns (http_status, result) or None when the token
    belongs to no account. The registry write is atomic, so the relay sees either
    the previous or the new upstream, never a partial document.
    """
    doc = read_registry()
    if doc is None:
        return 503, {'ok': False, 'error': 'account registry is unusable'}
    account_id = cnb_accounts.account_for_token(doc, token)
    if account_id is None:
        return None
    upstream = '%s-%d.cnb.run' % (business_id, port)
    if not candidate_healthy(upstream):
        return 503, {'ok': False, 'error': 'candidate health check failed',
                     'account': account_id, 'upstream': upstream}

    try:
        with _registry_write_gate:
            def mutate(current):
                # Re-resolve while locked: token/account ownership may have changed
                # during the health probe, and the latest pool/accounts must survive.
                owner = cnb_accounts.account_for_token(current, token)
                if owner is None:
                    return None
                entry = current['accounts'][owner]
                if entry['upstream'] == upstream and entry['port'] == port:
                    return None
                return cnb_accounts.add_account(
                    current, owner, dict(entry, upstream=upstream, port=port))

            changed = cnb_accounts.update_registry(CONF['accounts'], mutate)
    except (OSError, cnb_accounts.RegistryError) as exc:
        # Lock/permission/validation failures are deployment faults, not bad
        # client input. Keep the previous registry intact and let the caller retry.
        print('register: registry write failed: %s' % exc, file=sys.stderr)
        return 503, {'ok': False, 'error': 'account registry write failed'}
    # Re-read for a consistent response, but never write the earlier snapshot.
    current = read_registry()
    if current is None:
        return 503, {'ok': False, 'error': 'account registry is unusable'}
    account_id = cnb_accounts.account_for_token(current, token)
    if account_id is None:
        return 403, {'ok': False, 'error': 'bad token'}
    entry = current['accounts'][account_id]
    switched = changed is not None and entry['upstream'] == upstream and entry['port'] == port
    return 200, {'ok': True, 'switched': switched, 'account': account_id,
                 'upstream': entry['upstream']}


def seed_primary():
    """Fold a pre-multi-account deployment into the primary account, once.

    Upgraded installations only have /root/.cnb/register.env (the shared token)
    and /root/.cnb/client-key (the client key the workspace expects). Importing
    both keeps the existing client working across the upgrade without asking it
    to re-register.
    """
    try:
        with open(CONF['env_file'], encoding='utf-8') as f:
            token = next((line.split('=', 1)[1].strip().strip('"').strip("'")
                          for line in f if line.startswith('REG_TOKEN=')), '')
    except OSError:
        return
    if not token:
        return
    # Fail closed before taking the write gate or reading the seed key. A
    # malformed registry must never be treated as an empty document.
    if read_registry() is None:
        print('register: registry is present but unusable; not seeding primary',
              file=sys.stderr)
        return
    try:
        with open(CONF['seed_key_file'], encoding='utf-8') as f:
            key = f.read().strip()
    except OSError:
        print('register: %s missing; cannot adopt the existing client key'
              % CONF['seed_key_file'], file=sys.stderr)
        return

    with _registry_write_gate:
        def mutate(doc):
            if any(entry['reg_token'] == token for entry in doc['accounts'].values()):
                return None
            entry = cnb_accounts.account_doc('primary', key=key, reg_token=token,
                                             port=CONF['default_port'])
            return cnb_accounts.add_account(doc, 'primary', entry)

        adopted = cnb_accounts.update_registry(CONF['accounts'], mutate)
    if adopted is not None:
        print('register: adopted primary account from %s' % CONF['env_file'], file=sys.stderr)


class H(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(CONF['read_timeout'])

    def reply(self, status, result):
        payload = json.dumps(result).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            # The caller hung up mid-answer (timeout, aborted connection). There is
            # nobody left to tell, and letting it escape would only log a traceback.
            pass

    def token(self):
        """Header value as bytes, so a non-ASCII header can never raise here."""
        return self.headers.get('X-Reg-Token', '').encode('utf-8', 'replace')

    def do_GET(self):
        if self.path.split('?', 1)[0] not in ('/healthz', '/'):
            return self.reply(404, {'ok': False, 'error': 'not found'})
        doc = read_registry()
        if doc is None:
            return self.reply(503, {'ok': False, 'error': 'account registry is unusable'})
        account_id = cnb_accounts.account_for_token(doc, self.token())
        if account_id is None:
            return self.reply(403, {'ok': False, 'error': 'bad token'})
        entry = doc['accounts'][account_id]
        self.reply(200, {'service': 'cnb-register', 'ok': True, 'account': account_id,
                         'upstream': entry['upstream'], 'port': entry['port']})

    def do_POST(self):
        if self.path != '/register':
            return self.reply(404, {'ok': False, 'error': 'not found'})
        if not self.token():
            return self.reply(403, {'ok': False, 'error': 'bad token'})
        try:
            length = int(self.headers.get('Content-Length', '0') or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 4096:
            return self.reply(400, {'ok': False, 'error': 'bad length'})
        try:
            doc = json.loads(self.rfile.read(length))
            uri = doc.get('uri', '') if isinstance(doc, dict) else ''
        except socket.timeout:
            return self.reply(408, {'ok': False, 'error': 'request body timeout'})
        except (OSError, ValueError):
            return self.reply(400, {'ok': False, 'error': 'bad json'})
        match = URI_RE.fullmatch(uri) if isinstance(uri, str) else None
        if not match:
            return self.reply(400, {'ok': False, 'error': 'uri not match PROXY_URI pattern'})
        port = int(match.group(2)) if match.group(2) else CONF['default_port']
        if not 1 <= port <= 65535:
            return self.reply(400, {'ok': False, 'error': 'uri port out of range'})
        self.close_connection = True
        outcome = register(self.token(), match.group(1), port)
        if outcome is None:
            print('register: unknown token', flush=True)
            return self.reply(403, {'ok': False, 'error': 'bad token'})
        status, result = outcome
        print('register:', json.dumps(result, ensure_ascii=False), flush=True)
        self.reply(status, result)

    def log_message(self, fmt, *args):
        pass


if __name__ == '__main__':
    seed_primary()
    ThreadingHTTPServer(('127.0.0.1', CONF['listen_port']), H).serve_forever()
