#!/usr/bin/env python3
"""The credit pool: one system key over several accounts, ordered by priority.

A pool is a *chain* of account ids in priority order (stored in the registry as
``pool.chain``) plus a *cursor* naming the account currently in use (a separate
runtime-state file, because it changes on its own and must never race the
registry writers).

The relay uses it as follows:

* a request carrying the system key is sent to the account the cursor names;
* only when that account answers "AI credits exhausted" does the relay step to
  the next account in the chain and resend -- and the cursor moves with it, so
  every later request keeps using the account that answered. A month boundary
  therefore recovers by itself: the next request retries, finds credits, and
  stays there.
* any other refusal is returned as-is and never switches accounts;
* a transport failure (no response at all) may fail over to the next account
  without moving the cursor: the account is unreachable, not spent, and calling
  it "out of credits" would strand the pool on a working account forever.

The cursor is a preference, not a lock: two concurrent requests that both find
the pool spent may both advance it, which lands on the same next account.

Quota detection is deliberately conservative. A false negative costs one
returned error (the client retries); a false positive would strand the pool on
another account and misreport a working account as spent. So an explicit
``402``, a documented error code, or wording that pairs a credit/balance/quota
noun with an exhaustion adjective is required -- a bare ``insufficient`` or a
shared ``429`` is not enough.
"""
import json
import os
import re
import tempfile

STATE_VERSION = 1
DEFAULT_STATE_PATH = '/etc/cnb-ai/config/pool-state.json'

# CNB AI gateway error codes that mean "no credits left" rather than "bad
# request". 402 is the documented payment-required status; the deployment can
# extend the set through CNB_QUOTA_ERRCODES when the platform adds its own code.
_DEFAULT_ERRCODES = frozenset({'402'})

# Nucleus + exhaustion wording, in both languages the gateway uses. Each branch
# pairs the noun with a predicate so that "insufficient tool output" or a plain
# rate limit never selects a different account.
_QUOTA_TEXT = re.compile(
    r'insufficient\W+(?:available\W+)?(?:ai\W+)?(?:credits?|balance|quota|budget|funds)'
    r'|(?:ai\W+)?credits?\W+(?:are\W+|is\W+|have\W+|has\W+)?'
    r'(?:exhausted|depleted|used\W+up|insufficient|not\W+enough|run\W+out)'
    r'|(?:credit|balance|quota|budget)\W+(?:is\W+|are\W+)?'
    r'(?:exhausted|depleted|exceeded|insufficient|not\W+enough|run\W+out)'
    r'|no\W+(?:remaining\W+)?(?:credits?|balance|quota)'
    r'|out\W+of\W+(?:ai\W+)?credits?'
    r'|额度\s*(?:不足|已用尽|用尽|耗尽|已耗尽|已用完|超出)'
    r'|积分\s*(?:不足|已用尽|用尽|耗尽|已耗尽|已用完)'
    r'|余额\s*(?:不足|已用尽|用尽|耗尽)'
    r'|(?:ai\s*)?credits?\s*(?:不足|已用尽|用尽|耗尽)'
    r'|可用额度\s*(?:不足|已用尽|用尽)'
    r'|免费额度\s*(?:已)?(?:用尽|耗尽|不足)',
    re.IGNORECASE,
)

# An errcode/code field is only trusted when it carries one of the configured
# values; the body's own wording is checked independently.
_CODE_RE = re.compile(rb'"(?:errcode|code)"\s*:\s*"?([A-Za-z0-9_.-]{1,24})"?')


class PoolError(ValueError):
    """The pool configuration or its state file is unusable."""


def _errcodes():
    raw = os.environ.get('CNB_QUOTA_ERRCODES', '')
    values = set(_DEFAULT_ERRCODES)
    for part in raw.split(','):
        part = part.strip().strip('"\'')
        if part:
            values.add(part)
    return values


def quota_exhausted(status, payload):
    """Does this upstream refusal mean the account has no AI credits left?

    `payload` is the (bounded) response body; `status` is the HTTP status. Only a
    4xx can be a quota refusal: a 5xx is the platform failing, and switching
    accounts on it would silently move a user's traffic for no reason.
    """
    if not isinstance(status, int) or not 400 <= status < 500:
        return False
    if status == 402:
        return True
    if not payload:
        return False
    if not isinstance(payload, (bytes, bytearray)):
        payload = str(payload).encode('utf-8', 'replace')
    codes = _errcodes()
    if codes:
        for match in _CODE_RE.finditer(payload[:8192]):
            if match.group(1).decode('ascii', 'replace') in codes:
                return True
    return bool(_QUOTA_TEXT.search(payload.decode('utf-8', 'replace')))


def chain_of(doc):
    """The configured chain as a list of account ids (empty when unconfigured)."""
    pool = (doc or {}).get('pool') or {}
    chain = pool.get('chain')
    return list(chain) if isinstance(chain, list) else []


def pool_digest(doc):
    """The system-key digest, or '' when no pool is configured."""
    pool = (doc or {}).get('pool') or {}
    digest = pool.get('key_sha256')
    return digest if isinstance(digest, str) else ''


def rotation(chain, start):
    """`chain` rotated so it begins at `start`, capped at one full pass.

    A single pass is the whole point: once every account has answered "out of
    credits", trying a second round would only repeat the same refusals.
    """
    if not chain:
        return []
    if start not in chain:
        return list(chain)
    index = chain.index(start)
    return chain[index:] + chain[:index]


def next_member(chain, active):
    """The member after `active`, wrapping to the head.

    This is the operator's "step one on" action -- used after a manual priority
    change or a month boundary where the head was not tried again yet.
    """
    if not chain:
        return ''
    if active not in chain:
        return chain[0]
    return chain[(chain.index(active) + 1) % len(chain)]


def load_state(path=DEFAULT_STATE_PATH):
    """The remembered active account id, or '' when absent/unreadable.

    State is a preference: a missing, stale or malformed file simply means "start
    at the head of the chain", never an error the request path has to handle.
    """
    try:
        with open(path, encoding='utf-8') as handle:
            doc = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return ''
    if not isinstance(doc, dict) or doc.get('version') != STATE_VERSION:
        return ''
    active = doc.get('active')
    return active if isinstance(active, str) else ''


def state_stamp(path=DEFAULT_STATE_PATH):
    """(mtime_ns, size) fingerprint, so a hot path can skip re-reading."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def save_state(active, path=DEFAULT_STATE_PATH):
    """Atomically remember `active`; a failure is reported, never raised.

    The cursor is an optimization over "start at the head of the chain", so a
    read-only or missing directory must not fail the request that discovered the
    switch.
    """
    if not isinstance(active, str) or not active:
        return False
    payload = json.dumps({'version': STATE_VERSION, 'active': active},
                         ensure_ascii=False, sort_keys=True) + '\n'
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.pool-state-', dir=directory)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError:
        return False
    return True
