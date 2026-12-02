#!/usr/bin/env python3
"""CNB multi-account relay with shared request-memory admission and a gateway wire budget.

One fixed domain serves several CNB accounts. The client's Bearer key selects the
account (see cnb_accounts.py); that account's workspace is the upstream, and the
key is forwarded unchanged so each workspace stays the authority on its own key.
An unknown key is refused here, before any upstream is contacted.

The registry may also publish one **system key** over a *pool*: an ordered chain
of accounts whose AI credits are spent in priority order. A request carrying the
system key goes to the account currently in use; only an "AI credits exhausted"
refusal moves it to the next chain member, and the move is remembered so later
requests keep using the account that answered. Other refusals, and transport
failures, never switch accounts. Both key kinds share this one address.

Reuse upload admission for bounded JSON/image processing. Image targets are
planned before decoding; a single codec pass precedes oldest-first omission.
Healthy bodies pass through unchanged. Request buffers are released before
streaming replies, so a long reply does not hold upload quota.

A 400/code 11128 is caused by two exact client-prompt fingerprints in
system/developer/assistant text. Those words are replaced with readable
equivalents before forwarding; user and tool turns stay untouched. Bodies
without a fingerprint remain byte-exact.

A 400/code 11133 permits one changed attempt only when local tool-history repair
actually changes pairing. This cold JSON parse is serialized and reserves extra
memory; if it cannot be admitted, the original error is returned. No transport or
5xx replay. Workspace redirects/recycle-style auth errors become retryable 503.
"""
import http.client
import hmac
import io
from http.client import HTTPException, IncompleteRead
import json
import os
import re
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cnb_accounts
import cnb_pool
from image_budget import (GATEWAY_BODY_BYTES, WIRE_MARGIN_BYTES, RequestImageLimit,
                          dump as _dump, reduce_images, wire_size)


def _positive_int_env(name, default, maximum=None):
    value = os.environ.get(name)
    if value is None:
        return default
    if not re.fullmatch(r'[0-9]+', value) or int(value) <= 0:
        raise ValueError('%s must be a positive integer' % name)
    parsed = int(value)
    if maximum is not None and parsed > maximum:
        raise ValueError('%s must not exceed %d' % (name, maximum))
    return parsed


CONF = {
    'accounts': os.environ.get('CNB_ACCOUNTS_FILE', cnb_accounts.DEFAULT_PATH),
    'pool_state': os.environ.get('CNB_POOL_STATE_FILE', cnb_pool.DEFAULT_STATE_PATH),
    'listen_host': '127.0.0.1',
    # A separate port lets a replacement relay start before nginx switches new
    # requests to it; the default keeps existing single-instance deployments.
    'listen_port': _positive_int_env('CNB_RELAY_LISTEN_PORT', 9004, 65535),
    'body_buffer_bytes': _positive_int_env('CNB_RELAY_BODY_BUFFER_BYTES', 512 * 1024 * 1024),
    'upstream_timeout': 3600,
    'request_timeout': 60,
    'live_timeout': 2.0,
    'live_ttl': 2.0,
}
_REDUCE = 'compact the conversation or reduce/compress large images before retrying'
_live_lock = threading.Lock()
_live = {'base': None, 'at': 0.0, 'ok': False}
_cap_lock = threading.Lock()
_capability = {'base': None, 'limit': CONF['body_buffer_bytes'], 'retry_at': 0.0}
_repair_gate = threading.Lock()
_prepare_gate = threading.BoundedSemaphore(2)

# Exact client-prompt fingerprints refused by the CNB AI gateway with
# HTTP 400/code 11128. Replacements keep the instruction readable; only
# system/developer/assistant text is scanned. User and tool turns are untouched.
_FINGERPRINTS = (
    ('DeepSeek Harness', 'DeepSeek'),
    ('Tokens prefixed with @ are paths', 'Tokens prefixed with (at) are paths'),
)
_SCANNED_ROLES = frozenset(('system', 'developer', 'assistant'))
_FINGERPRINT_MAX_BYTES = 32 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)



class BodyBufferBusy(Exception):
    pass


class BodyBufferLimit(ValueError):
    def __init__(self, limit):
        super().__init__('request exceeds server request-buffer capacity; ' + _REDUCE)
        self.limit = limit


class _BodyBuffers:
    """Bytes held for uploads; extra JSON repair reservation is an estimate.

    This is a shared admission budget, not a process RSS guarantee. Python object
    overhead, threads/socket buffers and allocator reuse are separate. JSON and
    image scratch estimates share this budget; there is no image cache.
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._used = 0

    @property
    def used(self):
        with self._lock:
            return self._used

    def reserve(self, size):
        self._grow(size)
        return _BodyReservation(self, size)

    def _grow(self, size):
        if size > CONF['body_buffer_bytes']:
            raise BodyBufferLimit(CONF['body_buffer_bytes'])
        with self._lock:
            if self._used + size > CONF['body_buffer_bytes']:
                raise BodyBufferBusy()
            self._used += size

    def release(self, size):
        with self._lock:
            self._used -= size


class _BodyReservation:
    def __init__(self, buffers, size, capacity=None):
        self._buffers = buffers
        self.size = size
        self._capacity = capacity

    @property
    def capacity(self):
        return CONF['body_buffer_bytes'] if self._capacity is None else self._capacity

    def fork(self):
        # A codec worker owns its reservation; never races the parent's size.
        return _BodyReservation(self._buffers, 0, max(0, self.capacity - self.size))

    def grow(self, target):
        if target > self.capacity:
            raise BodyBufferLimit(self.capacity)
        extra = max(0, target - self.size)
        if extra:
            self._buffers._grow(extra)
            self.size += extra

    def for_repair(self, source_size):
        if source_size * 4 > CONF['body_buffer_bytes']:
            raise BodyBufferLimit(CONF['body_buffer_bytes'] // 4)
        self.grow(source_size * 4)

    def release(self):
        self._buffers.release(self.size)
        self.size = 0


_body_buffers = _BodyBuffers()


def note(message):
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Account routing
#
# The registry is read once per request only when its (mtime, size) changed, so a
# steady workload pays a stat() rather than a JSON parse. A corrupt or missing
# registry is retried on the next request instead of being cached, and it fails
# closed: no account means no upstream, never a fallback to another account.
# ---------------------------------------------------------------------------
_registry_lock = threading.Lock()
_registry = {'stamp': False, 'doc': None, 'by_key': {}, 'pool_digest': '', 'pool': ()}


def registry_snapshot():
    """One immutable routing snapshot: document, indexes and pool together.

    The caller keeps this snapshot for its whole routing decision. Re-reading the
    mutable module cache after releasing the lock could otherwise combine an old
    document with a newer key index (or route to an account already removed).
    """
    stamp = cnb_accounts.load_stamp(CONF['accounts'])
    with _registry_lock:
        if stamp != _registry['stamp']:
            try:
                doc = cnb_accounts.load(CONF['accounts'])
            except cnb_accounts.RegistryError as exc:
                note('accounts unusable: %s' % exc)
                _registry.update(stamp=stamp, doc=None, by_key={}, pool_digest='', pool=())
            else:
                _registry.update(stamp=stamp, doc=doc, by_key=cnb_accounts.index_by_key(doc),
                                 pool_digest=cnb_accounts.pool_digest(doc),
                                 pool=tuple(cnb_accounts.chain_of(doc)))
                note('accounts loaded: %d account(s): %s%s'
                     % (len(doc['accounts']), ','.join(sorted(doc['accounts'])),
                        ' pool=%s' % '>'.join(_registry['pool']) if _registry['pool'] else ''))
        # The document is treated as immutable; only the cache entry is replaced.
        return dict(_registry)


def registry():
    """Current validated registry document, or None when it cannot be used."""
    return registry_snapshot()['doc']


def bearer_token(header):
    """The credential part of an Authorization header (or an Anthropic x-api-key)."""
    if not header:
        return ''
    parts = header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == 'bearer':
        return parts[1].strip()
    return header.strip() if len(parts) == 1 else ''


def resolve_route(key):
    """Route a client key: a one-account route, a pool route, or None.

    Returns ``('account', account_id, entry)`` for an account key and
    ``('pool', '', pool)`` for the system key, where `pool` is a ``_PoolRoute``.
    The digest lookup leaks only "is this key known".
    """
    if not key:
        return None
    snapshot = registry_snapshot()
    doc = snapshot['doc']
    if doc is None:
        return None
    digest = cnb_accounts.key_digest(key)
    account_id = snapshot['by_key'].get(digest)
    if account_id:
        return 'account', account_id, doc['accounts'][account_id]
    if snapshot['pool_digest'] and digest == snapshot['pool_digest']:
        return 'pool', '', _PoolRoute(snapshot['pool'], doc['accounts'])
    return None


class _Targets(list):
    """The ordered accounts one request may use, head first.

    A plain list would do, except two facts have to travel with it:

    * ``head`` is the chain's highest-priority member. After a full pass of
      exhausted accounts the cursor resets to it, so a monthly allowance reset
      recovers the top account instead of the last one tried.
    * ``pooled`` says the caller presented the *system* key rather than an
      account key. Only then must the relay substitute each member's own key:
      an account-key caller's credential is forwarded unchanged, which is the
      single-account invariant the whole relay depends on.
    """

    __slots__ = ('head', 'pooled')

    def __init__(self, pairs, head, pooled=False):
        super().__init__(pairs)
        self.head = head
        self.pooled = pooled


class _PoolRoute:
    """The pool's per-request view: the chain, and the accounts it names.

    Built from the already-validated registry snapshot, so every member has an
    entry. The chain is snapshotted as a tuple: the registry can be reloaded by a
    later request while this one is still failing over, and a route that changed
    length mid-request would either skip or repeat a member.
    """

    __slots__ = ('chain', 'entries')

    def __init__(self, chain, accounts):
        self.chain = chain
        self.entries = {account_id: accounts[account_id] for account_id in chain}

    def __bool__(self):
        return bool(self.chain)


# ---------------------------------------------------------------------------
# Pool cursor
#
# Which chain member is in use is runtime state, not configuration: it changes on
# its own when an account runs out, and writing it into accounts.json would be a
# registry write on the request path (racing the registration service, and
# invalidating every other account's routing snapshot). It lives in its own small
# file, re-read by mtime, and defaults to the head of the chain when absent.
#
# The whole point of remembering it is that after a switch, *every* later request
# must keep using the account that answered -- including one from a different
# client carrying the same system key.
# ---------------------------------------------------------------------------
_cursor_lock = threading.Lock()
_cursor = {'stamp': False, 'month': '', 'active': ''}


def active_account(chain):
    """The chain member currently in use, starting at the head when unset.

    The cached value is keyed by the state file's fingerprint *and* by the
    billing month: the file does not change at a month boundary, but its meaning
    does. CNB refills every account's AI credits when the month ends, so a
    pointer left on a lower-priority account must stop applying -- otherwise the
    pool would keep spending the account last month happened to end on while the
    higher-priority ones were full again. Both keys are cheap: a stat and one
    string format per request, against a request that takes milliseconds.
    """
    if not chain:
        return ''
    path = CONF['pool_state']
    stamp = cnb_pool.state_stamp(path)
    month = cnb_pool.current_month()
    with _cursor_lock:
        if stamp != _cursor['stamp'] or month != _cursor['month']:
            _cursor.update(stamp=stamp, month=month, active=cnb_pool.load_state(path))
        remembered = _cursor['active']
    return remembered if remembered in chain else chain[0]


def remember_active(account_id):
    """Persist the pool cursor; failures are logged, never raised.

    The cursor only optimizes "which member to try first"; the chain is still
    authoritative, and the next request starts at the head if this write failed.
    """
    if not account_id:
        return
    path = CONF['pool_state']
    if not cnb_pool.save_state(account_id, path):
        note('pool cursor not written to %s (read-only?); next request uses the head'
             % path)
    with _cursor_lock:
        _cursor.update(stamp=cnb_pool.state_stamp(path),
                       month=cnb_pool.current_month(), active=account_id)


# ---------------------------------------------------------------------------
# Pool operator interface
#
# The settings page needs to show which organization is being spent right now and
# to change both that choice and the priority order. Those are the only two
# writable facts, and both are authorized by *the system key itself*: whoever may
# spend the pool may also steer it, and nobody else can reach the endpoint.
#
# The org name is derived from the account's repo slug (`<org>/<repo>`), because
# that is already the account's identity everywhere else in this deployment. No
# extra registry field is introduced just for a label.
# ---------------------------------------------------------------------------
_ADMIN_BODY_BYTES = 8 * 1024
_registry_write_lock = threading.Lock()


def account_org(entry):
    """The CNB organization that meters one account, or '' when unknown."""
    repo = (entry or {}).get('repo') or ''
    return repo.split('/', 1)[0] if '/' in repo else ''


def pool_view(doc=None):
    """The pool as the settings page sees it, or None when no pool exists."""
    snapshot = registry_snapshot()
    doc = snapshot['doc'] if doc is None else doc
    if doc is None:
        return None
    chain = cnb_accounts.chain_of(doc)
    if not chain:
        return None
    active = active_account(chain)
    accounts = []
    for position, account_id in enumerate(chain, 1):
        entry = doc['accounts'].get(account_id) or {}
        accounts.append({
            'account': account_id,
            'org': account_org(entry),
            'priority': position,
            'active': account_id == active,
            'registered': bool(entry.get('upstream')),
        })
    return {'ok': True, 'active': active, 'accounts': accounts}


def apply_pool_change(payload):
    """Apply one operator edit and return ``(status, body)``.

    Both fields are optional; whatever is supplied is validated against the
    registry before anything is written, so a bad request can never leave the pool
    pointing at an account that does not exist.
    """
    doc = registry()
    if doc is None:
        return 503, {'ok': False, 'error': 'registry-unavailable'}
    chain = cnb_accounts.chain_of(doc)
    if not chain:
        return 503, {'ok': False, 'error': 'pool-not-configured'}

    wanted = payload.get('chain')
    if wanted is not None:
        if not isinstance(wanted, list) or not wanted:
            return 400, {'ok': False, 'error': 'bad-chain'}
        if not all(isinstance(item, str) for item in wanted):
            return 400, {'ok': False, 'error': 'bad-chain'}
        if len(set(wanted)) != len(wanted):
            return 400, {'ok': False, 'error': 'duplicate-account'}
        unknown = [item for item in wanted if item not in doc['accounts']]
        if unknown:
            return 400, {'ok': False, 'error': 'unknown-account'}
        chain = list(wanted)

    active = payload.get('active')
    if active is not None:
        if not isinstance(active, str) or active not in chain:
            return 400, {'ok': False, 'error': 'unknown-account'}
    else:
        active = active_account(chain)

    if chain != cnb_accounts.chain_of(doc):
        # Merge under the cross-process registry lock. Registration/CLI writers
        # use the same lock, so a landing registration can no longer be lost.
        with _registry_write_lock:
            try:
                def mutate(current):
                    if any(item not in current['accounts'] for item in chain):
                        raise ValueError('chain names an unknown account')
                    if active not in chain:
                        raise ValueError('active account is not in the chain')
                    updated = cnb_accounts.set_pool(current, chain)
                    note('pool chain updated: %s' % '>'.join(chain))
                    return updated

                cnb_accounts.update_registry(CONF['accounts'], mutate)
            except (OSError, ValueError, cnb_accounts.RegistryError) as exc:
                note('pool chain not written: %s' % exc)
                return 503, {'ok': False, 'error': 'write-failed'}
        # Force the next request to re-read the registry it just replaced.
        with _registry_lock:
            _registry.update(stamp=False)
    remember_active(active)
    return 200, pool_view()


def upstream_base(entry):
    """https://<workspace subdomain> for one account, or None when unregistered."""
    host = (entry or {}).get('upstream')
    return 'https://' + host if host else None


def _valid_limit(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _probe(base):
    try:
        with _opener.open(base + '/health', timeout=CONF['live_timeout']) as response:
            if response.status != 200:
                return False, None
            doc = json.loads(response.read(4096))
        if not isinstance(doc, dict) or doc.get('status') != 'ok':
            return False, None
        limit = doc.get('max_body_bytes')
        return True, limit if _valid_limit(limit) else None
    # HTTPException covers a malformed status line / bad chunk framing, which
    # urllib surfaces uncaught and would otherwise abort the request handler.
    except (OSError, ValueError, urllib.error.URLError, HTTPException):
        return False, None


def body_limit(base):
    with _cap_lock:
        now = time.monotonic()
        retry_at = _capability['retry_at']
        if _capability['base'] != base or (retry_at and now >= retry_at):
            alive, limit = _probe(base)
            _capability.update(base=base, limit=limit or CONF['body_buffer_bytes'],
                               retry_at=0.0 if alive else now + CONF['live_ttl'])
            with _live_lock:
                _live.update(base=base, at=time.monotonic(), ok=alive)
        return _capability['limit']


# A 413 payload can carry any max_body_bytes value, including one that is absurdly
# small or was rewritten by an intermediate hop. Remembering it forever would make
# every later request 413 until the workspace generation changes, so keep a floor
# and let the cached value expire back to a fresh probe.
_REMEMBERED_LIMIT_FLOOR = 1 * 1024 * 1024
_REMEMBERED_LIMIT_TTL = 60.0

# Statuses this relay buffers instead of streaming: 3xx is a recycle signal and
# 401 may be one too; 400/402/403/413 can carry "out of AI credits", and 400/413
# already had to be read for the tool-pair retry and the remembered body cap.
# Everything else streams untouched.
_BUFFERED_STATUS = frozenset((301, 302, 303, 307, 308, 400, 401, 402, 403, 413))


def remember_limit(base, payload):
    try:
        doc = json.loads(payload)
        limit = (doc.get('error') or {}).get('max_body_bytes')
    except (ValueError, AttributeError, TypeError):
        return
    if _valid_limit(limit):
        with _cap_lock:
            _capability.update(base=base, limit=max(limit, _REMEMBERED_LIMIT_FLOOR),
                               retry_at=time.monotonic() + _REMEMBERED_LIMIT_TTL)


def upstream_alive(base):
    with _live_lock:
        now = time.monotonic()
        if _live['base'] == base and now - _live['at'] < CONF['live_ttl']:
            return _live['ok']
        alive, _ = _probe(base)
        _live.update(base=base, at=time.monotonic(), ok=alive)
        return alive


def _neutralize_text(text):
    total = 0
    for old, new in _FINGERPRINTS:
        count = text.count(old)
        if count:
            text = text.replace(old, new)
            total += count
    return text, total


def _scan_text_fields(value):
    """Rewrite every string stored under a `text` key, at any depth."""
    total = 0
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if key == 'text' and isinstance(child, str):
                    text, count = _neutralize_text(child)
                    if count:
                        item[key] = text
                        total += count
                elif isinstance(child, (dict, list)):
                    pending.append(child)
        elif isinstance(item, list):
            pending.extend(item for item in item if isinstance(item, (dict, list)))
    return total


def message_text_fields(message):
    """Neutralize the `text` strings a gateway content check can see in one message.

    Covers string content, every `text` field of array content (including
    thinking blocks and nested parts), and the Android `content[].parts[]`
    spelling. Tool names, arguments, ids and user/tool turns are not touched.
    """
    content = message.get('content')
    if isinstance(content, str):
        text, count = _neutralize_text(content)
        if count:
            message['content'] = text
        return count
    if isinstance(content, (list, dict)):
        return _scan_text_fields(content)
    return 0


def body_has_fingerprint(body):
    return any(old.encode('utf-8') in body for old, _ in _FINGERPRINTS)


def neutralize_client_fingerprints(doc):
    """Break exact gateway prompt fingerprints; leave user/tool turns alone."""
    messages = doc.get('messages') if isinstance(doc, dict) else None
    if not isinstance(messages, list):
        return 0
    total = 0
    for message in messages:
        if not isinstance(message, dict) or message.get('role') not in _SCANNED_ROLES:
            continue
        total += message_text_fields(message)
    return total


# A body at or below this size is forwarded without any JSON parsing at all, and
# the bound is derived from what the workspace hop can actually do to it, not
# guessed. The hop does JSON.parse then JSON.stringify on the body, so the
# outbound size differs from the inbound one as follows (all measured, not
# assumed):
#
#   * re-minified, duplicate keys dropped, \uXXXX escapes written as raw UTF-8
#     -> strictly shrinks;
#   * `,"stream":true` appended when the client omitted the key -> +14 bytes;
#   * numbers respelled by ECMAScript Number->String. Plain decimal literals
#     never grow (checked exhaustively: 0 of 477 forms expand), but exponent
#     literals do -- 1E20 becomes 100000000000000000000, a 4.4x growth counting
#     the separator;
#   * invalid UTF-8 replaced with U+FFFD -> up to 3 bytes out per input byte.
#
# The worst case over those is 4.4x, so `outbound <= 4.4 * inbound + 14`. A body
# under a fifth of the cap cannot reach it, which leaves comfortable headroom.
_NO_PARSE_BYTES = (GATEWAY_BODY_BYTES - WIRE_MARGIN_BYTES) // 5


def prepare_client_body(body, reservation, limit):
    """Prepare one completion body: fingerprints neutralized, images budgeted.

    Returns ``(body, neutralized, stats)``. A body with no refused prompt
    fingerprint and provably under the gateway budget is forwarded byte-exact,
    which is not merely an optimization but the correct behaviour: re-encoding an
    image that is not the reason for the request's size costs latency, discards
    the client's encoding, and changes bytes the model has already seen -- which
    defeats prompt-cache reuse for the rest of the conversation.

    Only a body that must be rewritten (a refused fingerprint, or one near enough
    the cap that image reduction could be required) is parsed, and it is parsed
    exactly once.
    """
    fingerprint = body_has_fingerprint(body)
    if not fingerprint and len(body) <= _NO_PARSE_BYTES:
        return body, 0, None
    # Fingerprint neutralization walks the whole document, so an absurdly large
    # body is forwarded without it: the gateway's own answer is better than an
    # out-of-memory in the relay.
    neutralize = fingerprint and len(body) <= _FINGERPRINT_MAX_BYTES
    # Codec work inside one request is already serial (reduce_images encodes one
    # image at a time); this gate only bounds how many requests may prepare at
    # once, because each holds a JSON copy plus codec scratch.
    if not _prepare_gate.acquire(blocking=False):
        raise BodyBufferBusy()
    try:
        reservation.for_repair(len(body))
        try:
            doc = json.loads(body)
            neutralized = neutralize_client_fingerprints(doc) if neutralize else 0
            out, stats = reduce_images(doc, body, reservation, limit, mutated=bool(neutralized))
            return out, neutralized, stats
        except RequestImageLimit:
            raise
        except (ValueError, UnicodeError, RecursionError):
            # Not JSON, or nested too deeply to walk. A body near the cap cannot
            # be sent to the gateway unmeasured, so say what has to change.
            if len(body) > _NO_PARSE_BYTES:
                raise RequestImageLimit('oversized request must be valid JSON before images can be reduced', limit)
            return body, 0, None
    finally:
        _prepare_gate.release()


def repair_tool_messages(doc):
    """Only contiguous call/result groups validate IDs; preserve valid groups."""
    messages = doc.get('messages')
    if not isinstance(messages, list):
        return False
    kept = []
    changed = False
    index = 0
    while index < len(messages):
        msg = messages[index]
        if not isinstance(msg, dict):
            kept.append(msg)
            index += 1
            continue
        calls = msg.get('tool_calls') if msg.get('role') == 'assistant' else None
        if isinstance(calls, list) and calls:
            end = index + 1
            while (end < len(messages) and isinstance(messages[end], dict)
                   and messages[end].get('role') == 'tool'):
                end += 1
            ids = {c['id'] for c in calls if isinstance(c, dict)
                   and isinstance(c.get('id'), str) and c['id']}
            results = []
            answered = set()
            for result in messages[index + 1:end]:
                tid = result.get('tool_call_id')
                if isinstance(tid, str) and tid in ids and tid not in answered:
                    results.append(result)
                    answered.add(tid)
                else:
                    changed = True
            seen = set()
            valid_calls = []
            for call in calls:
                tid = call.get('id') if isinstance(call, dict) else None
                if isinstance(tid, str) and tid in answered and tid not in seen:
                    valid_calls.append(call)
                    seen.add(tid)
            if len(valid_calls) != len(calls):
                msg = dict(msg)
                if valid_calls:
                    msg['tool_calls'] = valid_calls
                else:
                    msg.pop('tool_calls', None)
                changed = True
            kept.append(msg)
            kept.extend(results)
            index = end
        elif msg.get('role') == 'tool':
            changed = True
            index += 1
        else:
            kept.append(msg)
            index += 1
    if changed:
        doc['messages'] = kept
    return changed


def repaired_body(body, limit, reservation):
    if not _repair_gate.acquire(blocking=False):
        return body
    try:
        try:
            reservation.for_repair(len(body))
            doc = json.loads(body)
            if not isinstance(doc, dict) or not repair_tool_messages(doc):
                return body
            out = _dump(doc)
            return out if len(out) <= limit and wire_size(doc, out) < GATEWAY_BODY_BYTES - WIRE_MARGIN_BYTES else body
        except (BodyBufferBusy, BodyBufferLimit, ValueError, UnicodeError, RecursionError):
            return body
    finally:
        _repair_gate.release()


def is_parameter_refusal(status, payload):
    if status != 400:
        return False
    try:
        doc = json.loads(payload)
    except (ValueError, UnicodeError):
        return False
    return isinstance(doc, dict) and str(doc.get('code')) == '11133'


def is_stale_auth(payload):
    return b'invalid api key' in payload[:1000] and b'auth_error' in payload[:1000]


# ---------------------------------------------------------------------------
# Upstream connection reuse
#
# The workspace lives on another machine behind the CNB port proxy, so a new
# connection costs a TCP plus a full TLS handshake on the request's critical
# path. urllib opens and closes one connection per request, which paid that cost
# on every completion. Keeping a small pool of idle connections means only the
# first request after an idle gap pays the handshake.
#
# A connection returns to the pool only after its response was read to EOF on a
# connection neither side asked to close, so the socket is positioned exactly at
# the next response. Every other path closes it.
# ---------------------------------------------------------------------------
_POOL_MAX_IDLE = 4
_POOL_MAX_IDLE_ORIGINS = 8
_POOL_IDLE_TTL = 30.0


def _close_quietly(conn):
    try:
        conn.close()
    except OSError:
        pass


class _UpstreamPool:
    """Idle HTTP(S) connections, kept per (scheme, host, port).

    One global list would evict every other account's socket as soon as requests
    alternate between accounts, so a multi-account relay would pay a fresh TCP
    plus TLS handshake on essentially every request. Entries are therefore pooled
    per origin, with a small per-origin budget and a cap on how many origins are
    remembered so the pool stays bounded.
    """

    def __init__(self, max_idle=_POOL_MAX_IDLE, ttl=_POOL_IDLE_TTL,
                 max_origins=_POOL_MAX_IDLE_ORIGINS):
        self._lock = threading.Lock()
        self._idle = {}  # origin key -> list of {'conn', 'at'}, oldest first
        self._max_idle = max_idle
        self._ttl = ttl
        self._max_origins = max_origins

    def take(self, key):
        """Remove and return an idle connection for key (oldest first), else None.

        Oldest-first keeps the newest sockets in the pool, which are the ones
        least likely to have been closed by the peer; a stale pick is retried on
        a fresh connection by open_upstream().
        """
        cutoff = time.monotonic() - self._ttl
        expired = []
        chosen = None
        with self._lock:
            bucket = self._idle.get(key)
            if bucket:
                kept = []
                for entry in bucket:
                    if entry['at'] < cutoff:
                        expired.append(entry)
                    elif chosen is None:
                        chosen = entry
                    else:
                        kept.append(entry)
                if kept:
                    self._idle[key] = kept
                else:
                    self._idle.pop(key, None)
        for entry in expired:
            _close_quietly(entry['conn'])
        return chosen['conn'] if chosen else None

    def give(self, key, conn):
        dropped = []
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self._max_idle:
                # Full for this origin: drop the oldest instead of the newcomer,
                # then trim the number of remembered origins (least recently used).
                dropped.append(bucket.pop(0))
            bucket.append({'key': key, 'conn': conn, 'at': time.monotonic()})
            while len(self._idle) > self._max_origins:
                oldest = min(self._idle, key=lambda k: self._idle[k][-1]['at'])
                if oldest == key:
                    break
                dropped.extend(self._idle.pop(oldest))
        for entry in dropped:
            _close_quietly(entry['conn'])
        return

    def clear(self):
        with self._lock:
            idle, self._idle = self._idle, {}
        for bucket in idle.values():
            for entry in bucket:
                _close_quietly(entry['conn'])

    def idle_count(self):
        with self._lock:
            return sum(len(bucket) for bucket in self._idle.values())


_pool = _UpstreamPool()


def _origin(url):
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    port = parsed.port or (443 if scheme == 'https' else 80)
    target = parsed.path or '/'
    if parsed.query:
        target += '?' + parsed.query
    return (scheme, parsed.hostname, port), target


def _new_connection(scheme, host, port):
    if scheme == 'https':
        # Reuse the opener's TLS policy so certificate verification matches the
        # rest of the module rather than silently relaxing it.
        handler = next((h for h in _opener.handlers
                        if isinstance(h, urllib.request.HTTPSHandler)), None)
        context = getattr(handler, '_context', None) or ssl.create_default_context()
        return http.client.HTTPSConnection(host, port, timeout=CONF['upstream_timeout'], context=context)
    return http.client.HTTPConnection(host, port, timeout=CONF['upstream_timeout'])


class _PooledResponse:
    """Response wrapper that returns its connection to the pool at EOF."""

    def __init__(self, conn, raw, on_done):
        self._conn = conn
        self._raw = raw
        self._on_done = on_done
        self._done = False
        self.status = raw.status
        self.headers = raw.headers

    @property
    def length(self):
        # http.client exposes the unread Content-Length remainder here; _relay
        # uses it to detect a truncated upstream (read1 does not raise).
        return self._raw.length

    def _finish(self, complete):
        if self._done:
            return
        self._done = True
        self._on_done(self._conn, complete and not self._raw.will_close)

    def read(self, amt=None):
        try:
            data = self._raw.read(amt)
        except (OSError, HTTPException):
            self._finish(False)
            raise
        if amt is None or self._raw.isclosed():
            self._finish(True)
        return data

    def read1(self, amt):
        try:
            data = self._raw.read1(amt)
        except (OSError, HTTPException):
            self._finish(False)
            raise
        if not data:
            self._finish(True)
        return data

    def close(self):
        self._finish(False)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def open_upstream(url, body, headers, method='POST'):
    """Send one request over a pooled upstream connection.

    Returns a response-like object (status/headers/read/read1/close), or None on
    a transport failure. A reused socket the peer already closed fails before
    any response byte is read, so that one case retries on a fresh connection
    instead of surfacing a spurious failure.
    """
    key, target = _origin(url)
    for reused in (True, False):
        conn = _pool.take(key) if reused else None
        is_reused = conn is not None
        if conn is None:
            conn = _new_connection(*key)
        try:
            conn.request(method, target, body=body, headers=headers)
            raw = conn.getresponse()
        except (OSError, HTTPException):
            _close_quietly(conn)
            if is_reused:
                continue  # stale idle socket: one fresh attempt below
            return None

        return _PooledResponse(conn, raw, lambda c, reusable, k=key: (
            _pool.give(k, c) if reusable else _close_quietly(c)))
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'cnb-relay/7'

    def setup(self):
        super().setup()
        self.connection.settimeout(CONF['request_timeout'])

    def log_message(self, fmt, *args):
        pass

    def _route(self):
        """The route this request's credential selects, or None on an unknown key.

        The key picks the account; an unknown key is refused here so no request
        ever reaches a workspace that does not own it.
        """
        return resolve_route(bearer_token(self.headers.get('Authorization', ''))
                             or bearer_token(self.headers.get('x-api-key', '')))

    def _pool_targets(self, route):
        """The ordered candidates for this request, the active account first.

        A member with no registered workspace cannot be called at all: that is a
        configuration state, not a refusal from an account, so it is skipped
        rather than counted as a failover. At most one pass is returned --
        retrying a round of known-spent accounts would only repeat the refusals.
        """
        active = active_account(route.chain)
        order = cnb_pool.rotation(route.chain, active)
        targets = []
        for account_id in order:
            base = upstream_base(route.entries[account_id])
            if base:
                targets.append((account_id, base))
            else:
                note('pool member %r has no registered workspace; skipped' % account_id)
        # `route.chain[0]` is the highest-priority member, which is where the
        # cursor belongs whenever no account is usable.
        return _Targets(targets, route.chain[0], pooled=True)

    def _require_route(self):
        """(account_id, [(account_id, base), ...]) or None after answering the error.

        The first candidate is the account to send to now; the rest are the
        failover order. An account route has exactly one candidate.
        """
        routed = self._route()
        if routed is None:
            self._invalid_key()
            return None
        if routed[0] == 'account':
            _, account_id, entry = routed
            base = upstream_base(entry)
            if not base:
                note('account %r has no registered workspace' % account_id)
                self._unavailable('account %r has no registered workspace; retry shortly' % account_id)
                return None
            return account_id, _Targets([(account_id, base)], account_id)
        targets = self._pool_targets(routed[2])
        if not targets:
            note('pool has no account with a registered workspace')
            self._unavailable('no pool account has a registered workspace; retry shortly')
            return None
        return targets[0][0], targets

    def _quota_failover(self, account_id, next_account):
        """Record a switch: the pool now uses `next_account` for every request.

        Writing the cursor before the retry means a client that gives up mid-
        failover still leaves the pool on the account that answered next time.
        """
        note('pool switch %s -> %s (AI credits exhausted)' % (account_id, next_account))
        remember_active(next_account)

    @staticmethod
    def _credential_headers(headers, account_id, pooled):
        """The headers to send for one attempt.

        An account-key caller's own credential is forwarded unchanged: each
        workspace remains the last authority on its own key, and the relay never
        substitutes one. A pool caller sent the system key, which no workspace
        accepts, so each attempt must present that member's own key instead.

        A member whose key file is missing or unreadable cannot be called; that
        is reported as an unavailable account rather than silently sending a
        credential that is certain to be refused.
        """
        if not pooled:
            return headers
        key = cnb_accounts.client_key(account_id)
        if not key:
            note('pool member %r has no readable client key; skipped' % account_id)
            return None
        substituted = dict(headers)
        if 'Authorization' in substituted:
            substituted['Authorization'] = 'Bearer ' + key
        if 'x-api-key' in substituted:
            substituted['x-api-key'] = key
        return substituted

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/healthz':
            return self._send(200, b'ok', 'text/plain')
        if path == '/pool/state':
            return self._pool_state()
        return self._forward('GET')

    def do_HEAD(self):
        # Health checkers and load balancers probe with HEAD; answer it instead
        # of letting BaseHTTPRequestHandler return 501 to every one of them.
        if self.path.split('?')[0] == '/healthz':
            return self._send(200, b'', 'text/plain')
        return self._forward('HEAD')

    def do_POST(self):
        path = self.path.split('?')[0]
        if path == '/pool/state':
            return self._pool_update()
        if path == '/v1/chat/completions':
            return self._post_completions()
        # Anthropic /v1/messages and /v1/messages/count_tokens are forwarded to
        # the account's workspace like any other path: the workspace proxy owns
        # that protocol, and the relay only selects the account.
        return self._forward('POST')

    # -- pool operator interface -------------------------------------------

    def _pool_authorized(self):
        """Whether this request carries the system key of a configured pool.

        The comparison is a digest compare, exactly like account key routing, so
        a request learns only "is this key the pool key".
        """
        doc = registry()
        if doc is None:
            return False
        digest = cnb_accounts.pool_digest(doc)
        if not digest:
            return False
        key = (bearer_token(self.headers.get('Authorization', ''))
               or bearer_token(self.headers.get('x-api-key', '')))
        if not key:
            return False
        return hmac.compare_digest(cnb_accounts.key_digest(key), digest)

    def _pool_refuse(self):
        return self._send(401, _dump({'ok': False, 'error': 'invalid api key'}),
                          'application/json', {'Cache-Control': 'no-store'})

    def _pool_state(self):
        """Report the priority order and which member is spending credits now."""
        self.close_connection = True
        if not self._pool_authorized():
            return self._pool_refuse()
        view = pool_view()
        if view is None:
            return self._send(503, _dump({'ok': False, 'error': 'pool-not-configured'}),
                              'application/json', {'Cache-Control': 'no-store'})
        return self._send(200, _dump(view), 'application/json', {'Cache-Control': 'no-store'})

    def _pool_update(self):
        """Change the priority order and/or the member in use."""
        self.close_connection = True
        if not self._pool_authorized():
            return self._pool_refuse()
        try:
            length = int(self.headers.get('Content-Length', '0') or 0)
        except ValueError:
            return self._json_error(400, 'invalid Content-Length')
        if length <= 0 or length > _ADMIN_BODY_BYTES:
            return self._json_error(400, 'invalid pool request body')
        try:
            payload = json.loads(self.rfile.read(length))
        except (OSError, socket.timeout):
            return self._json_error(408, 'request body read timed out')
        except (ValueError, UnicodeError):
            return self._json_error(400, 'invalid pool request body')
        if not isinstance(payload, dict):
            return self._json_error(400, 'invalid pool request body')
        status, body = apply_pool_change(payload)
        return self._send(status, _dump(body), 'application/json',
                          {'Cache-Control': 'no-store'})

    def _forward(self, method):
        """Pass a non-completion request to the account's workspace unchanged.

        `/v1/models`, `/v1/messages`, `/v1/messages/count_tokens` and `/usage` are
        cheap and carry the same credential as completions, so they route by the
        same key rather than through one shared upstream. Completion bodies get
        the admission, fingerprint and image treatment in `_post_completions`;
        everything here is forwarded byte-exact.

        On the pool route a quota refusal moves to the next chain member exactly
        as it does for completions: the refusal produced no answer, so resending
        is safe even for POST /v1/messages.
        """
        routed = self._require_route()
        if routed is None:
            return
        targets = routed[1]
        headers = {key: self.headers[key] for key in
                   ('Authorization', 'Content-Type', 'Accept', 'User-Agent',
                    'x-api-key', 'anthropic-version', 'anthropic-beta')
                   if self.headers.get(key)}
        body = b''
        if method == 'POST':
            # The forwarding path keeps bodies byte-exact, so it must reject
            # framing it cannot preserve rather than silently forwarding an empty
            # body: a chunked Anthropic request would otherwise reach the
            # workspace as `{}` and be answered with a misleading success.
            if self.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                return self._json_error(415, 'compressed request bodies are not supported')
            transfer = self.headers.get('Transfer-Encoding', '').lower()
            if transfer not in ('', 'chunked') or (transfer and self.headers.get('Content-Length') is not None):
                return self._json_error(400, 'unsupported request framing')
            try:
                length = int(self.headers.get('Content-Length', '0') or 0)
            except ValueError:
                return self._json_error(400, 'invalid Content-Length')
            if not transfer and (length < 0 or length > CONF['body_buffer_bytes']):
                return self._json_error(413, 'request exceeds current server capacity; ' + _REDUCE,
                                        CONF['body_buffer_bytes'])
            reservation = None
            try:
                # Fixed-length and chunked bodies share the same upload budget.
                # The workspace capability bounds this route too; completions
                # apply the separate fixed gateway/image budget after admission.
                limit = min(body_limit(targets[0][1]), CONF['body_buffer_bytes'])
                if not transfer and length > limit:
                    return self._json_error(413, 'request exceeds current server capacity; ' + _REDUCE,
                                            limit)
                try:
                    reservation = _body_buffers.reserve(length if not transfer else 1)
                except BodyBufferLimit as exc:
                    return self._json_error(413, str(exc), exc.limit)
                except BodyBufferBusy:
                    return self._busy()
                if transfer:
                    body = self._read_chunked(limit, reservation)
                elif length:
                    body = self.rfile.read(length)
                    if len(body) != length:
                        return self._json_error(400, 'incomplete request body')
            except BodyBufferLimit as exc:
                return self._json_error(413, str(exc), exc.limit)
            except BodyBufferBusy:
                return self._busy()
            except (OSError, socket.timeout):
                return self._json_error(408, 'request body read timed out')
            except ValueError as exc:
                return self._json_error(400, str(exc))
            finally:
                # Release before streaming: a long reply holds no upload quota.
                if reservation is not None:
                    reservation.release()
        pooled = getattr(targets, 'pooled', False)
        for index, (account_id, base) in enumerate(targets):
            attempt_headers = self._credential_headers(headers, account_id, pooled)
            if attempt_headers is None:
                continue
            response = open_upstream(base + self.path, body, attempt_headers, method=method)
            if response is None:
                note('upstream unavailable account=%s path=%s' % (account_id, self.path))
                return self._unavailable()
            if response.status not in _BUFFERED_STATUS:
                return self._handle_response(response, base, account_id)
            # Buffer the refusal: a pool needs to read "out of credits" before it
            # can decide to switch, and the recycle/cap answers below need the
            # body anyway. Refusal bodies are small.
            try:
                buffered = (response.status, response.read(65536))
            finally:
                response.close()
            if not self._quota_switch(account_id, buffered, targets, index):
                return self._handle_response(response, base, account_id, buffered)
        # Every candidate was skipped for want of a readable key, so nothing was
        # sent and nothing was answered; say so instead of dropping the request.
        return self._unavailable()

    def _handle_response(self, resp, base, account_id='', buffered=None):
        """Answer one upstream outcome, streaming a live 2xx/5xx as it arrives.

        `resp` is either a live response or a `(status, payload)` pair the caller
        already read (a pool may also have inspected it). `buffered` carries that
        pair when `resp` is a live response whose body was already consumed. All
        three spellings answer identically, which is what keeps the single-account
        route's behaviour byte-for-byte what it was before the pool existed.
        """
        if buffered is None and isinstance(resp, tuple):
            buffered = resp
        if buffered is None and resp.status not in _BUFFERED_STATUS:
            return self._relay(resp)
        if buffered is None:
            try:
                buffered = (resp.status, resp.read(65536))
            finally:
                resp.close()
        status, payload = buffered
        if 300 <= status < 400:
            note('workspace redirect -> 503 account=%s' % (account_id or '-'))
            return self._unavailable()
        if status == 401 and is_stale_auth(payload) and not upstream_alive(base):
            note('recycle auth error -> 503 account=%s' % (account_id or '-'))
            return self._unavailable()
        return self._send(status, payload, 'application/json')

    def _quota_switch(self, account_id, buffered, targets, index):
        """Move the pool on when this refusal is 'no AI credits left'.

        Returns True when the caller should try the next chain member. A refusal
        that is not about credits -- or one that arrives after every member has
        been tried -- is answered as-is: the pool never retries a spent round.

        An account-key caller is not on the pool at all: its own account running
        out of credits must neither move the pool's cursor nor be logged as the
        pool running dry.
        """
        if not getattr(targets, 'pooled', False):
            return False
        status, payload = buffered
        if not cnb_pool.quota_exhausted(status, payload):
            return False
        if index + 1 >= len(targets):
            # Every member refused. No account is "in use" now, so leave the
            # cursor back at the member this pass started from: when a monthly
            # allowance resets, the next request must retry the highest-priority
            # account rather than begin with whichever one happened to be last.
            note('pool exhausted: all %d chain member(s) answered out of AI credits'
                 % len(targets))
            remember_active(targets.head)
            return False
        self._quota_failover(account_id, targets[index + 1][0])
        return True

    def _read_chunked(self, limit, reservation):
        # BytesIO.getvalue() shares its immutable storage on supported CPython;
        # reserve twice the received bytes to cover a possible final copy and
        # growth. Fixed-length requests need only one raw body reservation.
        with io.BytesIO() as buffer:
            size = 0
            while True:
                line = self.rfile.readline(4097)
                if len(line) > 4096 or not line.endswith(b'\r\n'):
                    raise ValueError('invalid chunk header')
                token = line[:-2].split(b';', 1)[0]
                if not token or not re.fullmatch(b'[0-9a-fA-F]+', token):
                    raise ValueError('invalid chunk size')
                length = int(token, 16)
                if not length:
                    trailer_size = 0
                    while True:
                        trailer = self.rfile.readline(4097)
                        trailer_size += len(trailer)
                        if len(trailer) > 4096 or trailer_size > 16384 or not trailer.endswith(b'\r\n'):
                            raise ValueError('invalid chunk trailers')
                        if trailer == b'\r\n':
                            return buffer.getvalue()
                capacity = min(limit, CONF['body_buffer_bytes'] // 2)
                if size + length > capacity:
                    raise BodyBufferLimit(capacity)
                reservation.grow((size + length) * 2)
                remain = length
                while remain:
                    data = self.rfile.read(min(remain, 65536))
                    if not data:
                        raise ValueError('incomplete chunked body')
                    buffer.write(data)
                    remain -= len(data)
                if self.rfile.read(2) != b'\r\n':
                    raise ValueError('invalid chunk terminator')
                size += length

    def _post_completions(self):
        self.close_connection = True
        if self.headers.get('Content-Encoding', 'identity').lower() != 'identity':
            return self._json_error(415, 'compressed request bodies are not supported')
        transfer = self.headers.get('Transfer-Encoding', '').lower()
        if transfer not in ('', 'chunked') or (transfer and self.headers.get('Content-Length') is not None):
            return self._json_error(400, 'unsupported request framing')
        try:
            raw_length = self.headers.get('Content-Length', '0')
            if not re.fullmatch(r'[0-9]+', raw_length):
                raise ValueError()
            length = int(raw_length)
        except ValueError:
            return self._json_error(400, 'invalid Content-Length')
        if not transfer and length <= 0:
            return self._json_error(400, 'empty body')
        # Route before reading the body: an unknown key costs no upload admission
        # and no JSON work, and it can never reach another account's workspace.
        routed = self._require_route()
        if routed is None:
            return
        targets = routed[1]
        base = targets[0][1]
        limit = min(body_limit(base), CONF['body_buffer_bytes'])

        if not transfer and length > limit:
            return self._json_error(413, 'request exceeds current server capacity; ' + _REDUCE, limit)
        reserve_size = length if not transfer else 1
        try:
            reservation = _body_buffers.reserve(reserve_size)
        except BodyBufferLimit as exc:
            return self._json_error(413, str(exc), exc.limit)
        except BodyBufferBusy:
            return self._busy()
        body = None
        try:
            try:
                if transfer:
                    body = self._read_chunked(limit, reservation)
                else:
                    body = self.rfile.read(length)
            except BodyBufferLimit as exc:
                return self._json_error(413, str(exc), exc.limit)
            except BodyBufferBusy:
                return self._busy()
            except (OSError, socket.timeout):
                return self._json_error(408, 'request body read timed out')
            except ValueError as exc:
                return self._json_error(400, str(exc))
            if not transfer and len(body) != length:
                return self._json_error(400, 'incomplete request body')
            headers = {key: self.headers[key] for key in
                       ('Authorization', 'Content-Type', 'Accept', 'User-Agent') if self.headers.get(key)}
            # Always hand over the whole target list: a pool caller needs each
            # member's own key substituted even when only one member is callable,
            # since no workspace accepts the system key.
            settled = self._prepare_response(body, reservation, targets[0][1], limit, headers,
                                             targets=targets)
            body = None
            reservation.release()
            reservation = None
            if settled is None:
                return self._unavailable()
            return self._handle_response(*settled)
        finally:
            body = None
            if reservation is not None:
                reservation.release()

    def _prepare_response(self, body, reservation, base, limit, headers, targets=None):
        """Prepare one admitted body, then send it to the account(s) it may use.

        `base` is the account to use first; `targets` is the whole failover order
        and is None on the single-account route, where there is nowhere to fail
        over to. The body is prepared **once** for the entire pass: preparation
        is a pure function of the client's bytes and is the expensive half of the
        request, so redoing it per account would make a switch cost milliseconds
        and could hand an already-rewritten body to `prepare_client_body` twice.

        Returns `(outcome, base, account_id)` for the account that produced the
        final answer -- after a failover that is the new account, not the first
        one, so the caller's recycle/log attribution names the account that
        actually refused. None means every candidate was skipped.

        `limit` is the workspace's advertised upload capacity; it only bounds the
        later tool-pairing repair. The JSON rewrite pass is bounded by the fixed
        gateway wire budget instead, so the two limits stay independent.
        """
        order = targets or [(None, base)]
        account_id = order[0][0]
        input_bytes = len(body)
        started = time.monotonic()
        try:
            body, neutralized, stats = prepare_client_body(body, reservation, GATEWAY_BODY_BYTES)
        except BodyBufferBusy:
            return (503, _dump({'error': {'message': 'relay request buffers or image processor are busy; retry shortly',
                                          'type': 'relay_busy'}})), base, account_id
        except (BodyBufferLimit, RequestImageLimit) as exc:
            return (413, _dump({'error': {'message': str(exc), 'type': 'invalid_request_error',
                                          'max_body_bytes': exc.limit}})), base, account_id
        if neutralized:
            note('neutralized client fingerprint tokens=%d input_bytes=%d output_bytes=%d'
                 % (neutralized, input_bytes, len(body)))
        if stats and (stats['compressed'] or stats['removed']):
            note('image budget input_bytes=%d output_bytes=%d images=%d compressed=%d omitted=%d ms=%d'
                 % (input_bytes, len(body), stats['images'], stats['compressed'], stats['removed'],
                    (time.monotonic() - started) * 1000))
        order = targets or [(None, base)]
        pooled = getattr(targets, 'pooled', False)
        for index, (account_id, target_base) in enumerate(order):
            attempt_headers = headers if account_id is None else self._credential_headers(
                headers, account_id, pooled)
            if attempt_headers is None:
                continue
            outcome = self._send_completion(body, reservation, target_base, limit, attempt_headers)
            if outcome is None:
                return None
            if not pooled or not isinstance(outcome, tuple):
                return outcome, target_base, account_id or ''
            if not self._quota_switch(account_id, outcome, order, index):
                return outcome, target_base, account_id
        return None

    def _send_completion(self, body, reservation, base, limit, headers):
        """One attempt at one account: send, and settle buffered statuses locally.

        Returns a response to relay, or a `(status, payload)` tuple for an error
        this layer answers itself. A buffered status is read here because the
        pool has to inspect it, and because both the 413 cap memory and the 11133
        tool-pairing retry already needed its body.

        The repaired retry is settled the same way: it is the *final* answer of
        this attempt, so a pool must judge the retry's outcome, not the refusal
        that provoked it.
        """
        attempt_body = body
        for repaired in (False, True):
            response = open_upstream(base + self.path, attempt_body, headers)
            if response is None or response.status not in _BUFFERED_STATUS:
                return response
            try:
                payload = response.read(65536)
                status = response.status
            finally:
                response.close()
            if not repaired and status == 413:
                remember_limit(base, payload)
            elif not repaired and is_parameter_refusal(status, payload):
                attempt_body = repaired_body(body, limit, reservation)
                if attempt_body != body:
                    note('retry once after verified tool pairing repair input_bytes=%d output_bytes=%d'
                         % (len(body), len(attempt_body)))
                    continue
            return status, payload
        return None

    def _relay(self, resp):
        started = time.monotonic()
        sent = 0
        phase = 'downstream_write'
        try:
            self.send_response(resp.status)
            for key, value in resp.headers.items():
                if key.lower() not in ('content-length', 'transfer-encoding', 'connection', 'keep-alive', 'server', 'date'):
                    self.send_header(key, value)
            self.send_header('Transfer-Encoding', 'chunked')
            # This handler always closes the connection afterwards, so it must
            # say so. Without the header a keep-alive client treats the finished
            # response as reusable and sends its next request into a socket the
            # relay is closing, which surfaces as a spurious connection reset.
            self.send_header('Connection', 'close')
            self.end_headers()
            while True:
                phase = 'upstream_read'
                chunk = resp.read1(65536)
                if not chunk:
                    # read1() permits an early Content-Length EOF without raising.
                    # A truncated upstream must not become a complete chunked reply.
                    remaining = getattr(resp, 'length', None)
                    if isinstance(remaining, int) and remaining > 0:
                        raise IncompleteRead(b'', remaining)
                    break
                phase = 'downstream_write'
                self.wfile.write(b'%x\r\n' % len(chunk) + chunk + b'\r\n')
                self.wfile.flush()
                sent += len(chunk)
            phase = 'downstream_write'
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()
        except (OSError, HTTPException) as exc:
            # Headers may already be committed. Close without a zero chunk so the
            # client observes failure; never replay a partially consumed response.
            note('relay response interrupted phase=%s error=%s status=%d bytes=%d ms=%d' % (
                phase, type(exc).__name__, resp.status, sent,
                (time.monotonic() - started) * 1000))
        finally:
            resp.close()
            self.close_connection = True

    def _json_error(self, status, message, limit=None):
        error = {'message': message, 'type': 'invalid_request_error'}
        if limit is not None:
            error['max_body_bytes'] = limit
        return self._send(status, _dump({'error': error}), 'application/json')

    def _busy(self):
        return self._send(503, _dump({'error': {
            'message': 'relay request buffers are busy; retry shortly',
            'type': 'relay_busy'}}), 'application/json', {'Retry-After': '2'})

    def _invalid_key(self):
        # Same shape and wording as the workspace proxy's own refusal, so a client
        # cannot tell which layer rejected an unknown key.
        return self._send(401, _dump({'error': {
            'message': 'invalid api key', 'type': 'auth_error'}}), 'application/json',
            {'Cache-Control': 'no-store'})

    def _unavailable(self, message='upstream workspace unavailable; retry shortly'):
        return self._send(503, _dump({'error': {
            'message': message,
            'type': 'upstream_unavailable'}}), 'application/json',
            {'Retry-After': '10', 'Cache-Control': 'no-store'})

    def _send(self, status, payload, content_type, headers=None):
        # HEAD answers advertise the length a GET would return but must not write
        # a body, so drop HEAD to a zero-length reply instead of a mismatched pair.
        if self.command == 'HEAD':
            payload = b''
        try:
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Connection', 'close')
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True


class Server(ThreadingHTTPServer):
    # server_close() waits for admitted requests after SIGTERM stops acceptance.
    daemon_threads = False
    allow_reuse_address = True
    request_queue_size = 64


def serve():
    doc = registry()
    if doc is None:
        # Not fatal: a workspace can register while the relay runs, and the
        # registry is re-read as soon as its file appears or changes.
        note('cnb relay starting without a usable account registry (%s)' % CONF['accounts'])
    elif not any(entry['upstream'] for entry in doc['accounts'].values()):
        note('cnb relay starting; no account has a registered workspace yet')
    server = Server((CONF['listen_host'], CONF['listen_port']), Handler)
    stopping = threading.Event()

    def stop(signum, frame):
        if stopping.is_set():
            return
        stopping.set()
        note('cnb relay draining active requests')
        # shutdown() must run outside the serve_forever() thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    note('cnb relay listening on %s:%d' % server.server_address)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    note('cnb relay stopped after draining')


if __name__ == '__main__':
    serve()
