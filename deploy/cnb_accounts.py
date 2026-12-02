#!/usr/bin/env python3
"""Per-account registry shared by the relay, the registration service and the watchdog.

`/etc/cnb-ai/config/accounts.json` (root, mode 0600) is the single source of truth for
multi-account routing:

    {"version": 1,
     "accounts": {
        "primary": {"key_sha256": "<sha256 of the client key>",
                    "reg_token": "<relay registration secret>",
                    "upstream": "<workspace subdomain>" | "",
                    "port": 9001,
                    "repo": "<org>/<repo>" | "",
                    "cnb_token": "<personal access token>" | ""}}}

A client key is stored only as a digest, so the relay can decide which account a
request belongs to without ever holding a usable key. An account's client key is
also that account's workspace `PROXY_KEY`, so the relay forwards the credential
unchanged and the account's own workspace stays the last authority on it.

An optional top-level ``pool`` adds one **system key** that spends several
accounts' AI credits in a configured priority order:

    {"version": 1,
     "accounts": {...},
     "pool": {"key_sha256": "<digest of the system key>",
              "chain": ["primary", "ghw", "whale"]}}

Both forms coexist on one address: an account key still selects exactly its own
account, and the system key selects the chain. The chain is configuration (this
file); which chain member is currently in use is runtime state and lives in
``pool-state.json``, so a failover never rewrites the registry.

Writers replace the file atomically, so readers never observe a partial document
and the relay reloads by mtime without a lock. Read-modify-write operations use a
sidecar ``.lock`` file and ``update_registry``, which re-reads the current document
while holding a cross-process lock. The lock file must be separate from the
registry inode because atomic replacement changes that inode on every write.
"""
import argparse
import hashlib
import hmac
import importlib.util
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # Windows test hosts; production services run on Linux.
    fcntl = None


def _allow_unlocked_test_registry():
    """Permit only an explicitly marked Windows test; Linux always flocks."""
    return os.name == 'nt' and os.environ.get('CNB_TEST_ALLOW_UNLOCKED_REGISTRY') == '1'

DEFAULT_PATH = '/etc/cnb-ai/config/accounts.json'
VERSION = 1
# Upper bound on the chain. Every member is one more possible retry inside a
# single request, so this is a latency budget rather than a storage limit.
MAX_CHAIN = 24

# Per-account client keys live in root-only files named after the account id, the
# same convention the install helper uses (`/root/.cnb/key.<id>`).
_KEY_DIR = '/root/.cnb'

# A registered upstream is the workspace's CNB port-proxy host: <business_id>-<port>.cnb.run
_UPSTREAM_RE = re.compile(r'^[a-z0-9]+-[0-9]+\.cnb\.run$')
# The digest is opaque, but a corrupt file must fail loudly here rather than as a
# mystery 401 on every request.
_DIGEST_RE = re.compile(r'^[0-9a-f]{64}$')
_TOKEN_RE = re.compile(r'^[A-Za-z0-9_\-]{16,128}$')
_ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')


class RegistryError(ValueError):
    """The registry file is missing, unreadable or does not satisfy the schema."""


def key_digest(key):
    """Digest under which a client key is stored. Accepts text or raw header bytes."""
    if isinstance(key, bytes):
        if not key:
            raise RegistryError('client key must be non-empty')
        return hashlib.sha256(key).hexdigest()
    if not isinstance(key, str) or not key:
        raise RegistryError('client key must be a non-empty string')
    return hashlib.sha256(key.encode('utf-8')).hexdigest()


def _account_id(value, where):
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise RegistryError('%s: account id must match %s' % (where, _ID_RE.pattern))
    return value


def _optional_str(value, where):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise RegistryError('%s: must be a string' % where)
    return value


def account_doc(account_id, key=None, key_sha256=None, reg_token='', upstream='',
                port=9001, repo='', cnb_token=''):
    """Build one validated account entry.

    Pass `key` for a plaintext client key or `key_sha256` for an already hashed
    one. Either way only the digest is stored.
    """
    where = 'account %r' % account_id
    _account_id(account_id, 'registry')
    digest = key_sha256 if key is None else key_digest(key)
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise RegistryError('%s: key digest must be 64 lowercase hex characters' % where)
    if reg_token and not (isinstance(reg_token, str) and _TOKEN_RE.fullmatch(reg_token)):
        raise RegistryError('%s: reg_token must be 16..128 of [A-Za-z0-9_-]' % where)
    upstream = _optional_str(upstream, where + ' upstream')
    if upstream and not _UPSTREAM_RE.fullmatch(upstream):
        raise RegistryError('%s: upstream must look like "<id>-<port>.cnb.run", got %r'
                            % (where, upstream))
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise RegistryError('%s: port must be an integer in 1..65535' % where)
    repo = _optional_str(repo, where + ' repo')
    if repo and not re.fullmatch(r'[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+', repo):
        raise RegistryError('%s: repo must look like "<org>/<repo>"' % where)
    cnb_token = _optional_str(cnb_token, where + ' cnb_token')
    entry = {'key_sha256': digest, 'reg_token': reg_token, 'upstream': upstream,
             'port': port, 'repo': repo, 'cnb_token': cnb_token}
    return entry


def pool_doc(key=None, key_sha256=None, chain=()):
    """Build the validated ``pool`` block, or None when the pool is unused.

    An empty block is normalized to None so a registry that never configured a
    system key carries no pool at all, rather than a half-configured one.
    """
    digest = key_sha256 if key is None else (key_digest(key) if key else '')
    digest = digest or ''
    if not chain:
        # No members means no pool: keeping the key would publish a credential
        # whose only possible answer is 503.
        return None
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise RegistryError('pool: key digest must be 64 lowercase hex characters')
    if not isinstance(chain, (list, tuple)):
        raise RegistryError('pool: chain must be a list of account ids')
    if len(chain) > MAX_CHAIN:
        raise RegistryError('pool: chain holds at most %d accounts' % MAX_CHAIN)
    seen = set()
    ordered = []
    for entry in chain:
        _account_id(entry, 'pool chain')
        if entry in seen:
            raise RegistryError('pool: chain names %r twice' % entry)
        seen.add(entry)
        ordered.append(entry)
    return {'key_sha256': digest, 'chain': ordered}


def validate(doc):
    """Validate a whole document and return it unchanged.

    An empty ``accounts`` map is valid: it is the bootstrap state, and every
    component fails closed on it (the relay rejects all keys, the watchdog
    reports that there is nothing to watch). That is preferable to refusing to
    write the first account into a freshly installed registry.

    A pool chain may only name accounts the document holds: a typo would
    otherwise be a permanently unreachable chain member whose failure only shows
    up as missing quota at the worst possible moment.
    """
    if not isinstance(doc, dict):
        raise RegistryError('registry root must be an object')
    if doc.get('version') != VERSION:
        raise RegistryError('registry version must be %d, got %r' % (VERSION, doc.get('version')))
    accounts = doc.get('accounts')
    if not isinstance(accounts, dict):
        raise RegistryError('registry must carry an "accounts" object')
    seen_token = {}
    seen_key = {}
    for account_id, entry in accounts.items():
        _account_id(account_id, 'registry')
        _account = account_doc(account_id,
                               key_sha256=(entry or {}).get('key_sha256'),
                               reg_token=(entry or {}).get('reg_token', ''),
                               upstream=(entry or {}).get('upstream', ''),
                               port=(entry or {}).get('port', 9001),
                               repo=(entry or {}).get('repo', ''),
                               cnb_token=(entry or {}).get('cnb_token', ''))
        token = _account['reg_token']
        if token:
            if token in seen_token:
                raise RegistryError('accounts %r and %r share one reg_token'
                                    % (seen_token[token], account_id))
            seen_token[token] = account_id
        # A client key selects exactly one account. Two accounts sharing a digest
        # would make one of them unreachable through the relay's key index while
        # still passing validation, so refuse it here where an operator sees it.
        digest = _account['key_sha256']
        if digest:
            if digest in seen_key:
                raise RegistryError('accounts %r and %r share one client key'
                                    % (seen_key[digest], account_id))
            seen_key[digest] = account_id
    pool = doc.get('pool')
    if pool is not None:
        checked = pool_doc(key_sha256=(pool or {}).get('key_sha256', ''),
                           chain=(pool or {}).get('chain') or ())
        if checked is not None:
            if checked['chain'] and not accounts:
                raise RegistryError('pool: chain cannot be non-empty while there are no accounts')
            missing = [member for member in checked['chain'] if member not in accounts]
            if missing:
                raise RegistryError('pool: chain names unknown account(s) %s'
                                    % ','.join(missing))
            # One key, one route: the system key must not be an account key, or
            # the same credential would mean two different things.
            if checked['key_sha256'] in seen_key:
                raise RegistryError('pool: the system key is also the key of account %r'
                                    % seen_key[checked['key_sha256']])
    return doc


def load(path=DEFAULT_PATH):
    """Read and validate the registry. Raises RegistryError on any problem."""
    try:
        with open(path, encoding='utf-8') as handle:
            doc = json.load(handle)
    except OSError as exc:
        raise RegistryError('cannot read %s: %s' % (path, exc.strerror or exc))
    except (ValueError, UnicodeError) as exc:
        raise RegistryError('%s is not valid JSON: %s' % (path, exc))
    return validate(doc)


def load_stamp(path=DEFAULT_PATH):
    """(mtime_ns, size) fingerprint used to skip re-parsing an unchanged file."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def dump(path, doc):
    """Validate then replace `path` atomically with mode 0600."""
    validate(doc)
    payload = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.accounts-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        try:
            directory_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # Some filesystems do not support directory fsync; the atomic
            # replacement still prevents readers from observing a partial file.
            pass
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def _registry_lock(path):
    """Serialize read-modify-write across processes on a stable sidecar inode."""
    if fcntl is None and not _allow_unlocked_test_registry():
        raise RegistryError('cross-process registry updates require POSIX flock')
    lock_path = os.fspath(path) + '.lock'
    directory = os.path.dirname(os.path.abspath(lock_path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise RegistryError('cannot open registry lock %s: %s' % (lock_path, exc)) from exc
    try:
        os.chmod(lock_path, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
        except OSError as exc:
            raise RegistryError('cannot lock %s: %s' % (lock_path, exc)) from exc
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def update_registry(path, mutate, missing_empty=True):
    """Run ``mutate(current_doc)`` under a cross-process read-modify-write lock.

    The callback returns the replacement document (or None to leave the file
    unchanged). It must not perform network I/O or call registry writers
    recursively. Validation and atomic replacement happen before the lock is
    released, so another writer always merges into the latest committed state.
    """
    with _registry_lock(path):
        if os.path.exists(path):
            current = load(path)
        elif missing_empty:
            current = {'version': VERSION, 'accounts': {}}
        else:
            raise RegistryError('cannot read %s: file does not exist' % path)
        updated = mutate(current)
        if updated is not None:
            dump(path, updated)
        return updated


def chain_of(doc):
    """The pool chain as a list of account ids (empty when no pool is set)."""
    pool = (doc or {}).get('pool') or {}
    chain = pool.get('chain')
    return list(chain) if isinstance(chain, list) else []


def pool_digest(doc):
    """The system-key digest, or '' when no pool is configured."""
    pool = (doc or {}).get('pool') or {}
    digest = pool.get('key_sha256')
    return digest if isinstance(digest, str) else ''


def index_by_key(doc):
    """{key digest: account id} — the relay's routing table."""
    return {entry['key_sha256']: account_id for account_id, entry in doc['accounts'].items()}


def index_by_token(doc):
    """{reg token: account id} — the registration service's routing table."""
    return {entry['reg_token']: account_id for account_id, entry in doc['accounts'].items()
            if entry['reg_token']}


def account_for_key(doc, key):
    """Account id owning `key`, or None. A digest lookup leaks only "is this key known"."""
    if not key:
        return None
    return index_by_key(doc).get(key_digest(key))


def client_key_path(account_id, directory=None):
    """Where an account's client key is expected to live.

    Only an account id that already passed `_ID_RE` can produce a path, so the
    result can never escape the key directory.
    """
    _account_id(account_id, 'key path')
    return os.path.join(directory or _KEY_DIR, 'key.' + account_id)


def client_key(account_id, directory=None):
    """The account's plaintext client key, or None when unavailable.

    Read on every pool call rather than cached: key rotation is a file rewrite,
    and a cached copy would keep presenting a retired credential until a restart.
    The file is small and the OS page cache makes the read cheap; a missing or
    unreadable file degrades to "this member cannot be called" rather than raising
    on the request path.
    """
    try:
        with open(client_key_path(account_id, directory), encoding='utf-8') as handle:
            value = handle.read().strip()
    except (OSError, UnicodeError):
        return None
    return value or None


def account_for_token(doc, token):
    """Account id owning a registration token, or None. Compared in constant time."""
    if not token:
        return None
    found = None
    for candidate, account_id in index_by_token(doc).items():
        # hmac.compare_digest needs equal byte lengths; a digest of both sides keeps
        # the comparison length-independent and constant-time.
        if hmac.compare_digest(key_digest(candidate), key_digest(token)):
            found = account_id
    return found


def add_account(doc, account_id, entry):
    """Return `doc` with one account replaced or added (input is not mutated)."""
    accounts = dict(doc.get('accounts') or {})
    accounts[account_id] = entry
    result = {'version': VERSION, 'accounts': accounts}
    if doc.get('pool') is not None:
        result['pool'] = doc['pool']
    return result


def set_pool(doc, chain, key=None, keep_key=True):
    """Return `doc` with the pool chain (and optionally its key) replaced.

    `chain` is the full, ordered list of account ids. Passing an empty chain
    removes the pool entirely, which is the only way to un-publish the system
    key: a key with no members could only ever answer 503.
    """
    result = {'version': VERSION, 'accounts': dict(doc.get('accounts') or {})}
    current = doc.get('pool') or {}
    digest = key_digest(key) if key else (current.get('key_sha256', '') if keep_key else '')
    pool = pool_doc(key_sha256=digest, chain=chain)
    if pool is not None:
        result['pool'] = pool
    return result


def _read_secret(path, flag):
    try:
        with open(path, encoding='utf-8') as handle:
            value = handle.read().strip()
    except OSError as exc:
        raise RegistryError('cannot read %s %s: %s' % (flag, path, exc.strerror or exc))
    if not value:
        raise RegistryError('%s %s is empty' % (flag, path))
    return value


def _put_account(args):
    key = _read_secret(args.key_file, '--key-file') if args.key_file else None
    cnb_token = (_read_secret(args.cnb_token_file, '--cnb-token-file')
                 if args.cnb_token_file else None)

    def mutate(doc):
        current = doc['accounts'].get(args.id) or {}
        upstream = current.get('upstream', '')
        if args.clear_upstream:
            upstream = ''
        elif args.upstream is not None:
            upstream = args.upstream
        entry = account_doc(
            args.id,
            key=key,
            key_sha256=current.get('key_sha256') if key is None else None,
            reg_token=(args.reg_token if args.reg_token is not None
                       else current.get('reg_token', '')),
            upstream=upstream,
            port=args.port if args.port is not None else current.get('port', 9001),
            repo=args.repo if args.repo is not None else current.get('repo', ''),
            cnb_token=(cnb_token if cnb_token is not None else current.get('cnb_token', '')))
        return add_account(doc, args.id, entry)

    entry = update_registry(args.path, mutate)['accounts'][args.id]
    print('stored account %r (upstream=%s key=%s cnb_token=%s)' % (
        args.id, entry['upstream'] or '-',
        'set' if entry['key_sha256'] else 'unset',
        'set' if entry['cnb_token'] else 'unset'))


def _list(args):
    doc = load(args.path)
    for account_id, entry in sorted(doc['accounts'].items()):
        print('%-12s upstream=%-32s port=%-5d repo=%-24s key=%s cnb_token=%s%s' % (
            account_id, entry['upstream'] or '-', entry['port'], entry['repo'] or '-',
            'set' if entry['key_sha256'] else 'unset',
            'set' if entry['cnb_token'] else 'unset',
            ' reg_token=set' if entry['reg_token'] else ' reg_token=unset'))
    chain = chain_of(doc)
    if chain:
        print('pool         key=%s chain=%s'
              % ('set' if pool_digest(doc) else 'unset', '>'.join(chain)))
    else:
        print('pool         unset')


def _pool_state_path(args):
    """The state file a CLI verb should use (None means the module default)."""
    return args.state or _pool_mod().DEFAULT_STATE_PATH


# Where the installer puts the service modules. The systemd units put it on
# PYTHONPATH; the CLI is also installed to /usr/local/bin and runs with no
# PYTHONPATH, so it is named explicitly here. CNB_POOL_HOME overrides it for a
# non-standard layout.
POOL_HOME = os.environ.get('CNB_POOL_HOME', '/opt/cnb-imgre')

# The cursor API the CLI verbs rely on, checked once per process when the module
# is resolved, so a half-upgraded install names what is missing.
POOL_API = ('current_month', 'load_state', 'save_state', 'state_epoch')
_POOL_MODULE = None


def _load_pool_from(directory):
    """Import cnb_pool from one directory by path, or return None."""
    path = os.path.join(directory, 'cnb_pool.py')
    if not os.path.isfile(path):
        return None
    # Reuse an already-imported module only when it is this exact file, so a
    # patched attribute stays visible here without letting a copy from somewhere
    # else on sys.path stand in for the installed one.
    loaded = sys.modules.get('cnb_pool')
    if loaded is not None and getattr(loaded, '__file__', None) and \
            os.path.abspath(loaded.__file__) == os.path.abspath(path):
        return loaded
    spec = importlib.util.spec_from_file_location('_cnb_pool_by_path', path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _check_pool(module, source):
    """Refuse a module that predates the cursor API, naming what is missing."""
    missing = [name for name in POOL_API if not hasattr(module, name)]
    if missing:
        raise RegistryError('cnb_pool from %s is missing %s(); the CLI and the '
                            'installed module are different versions (run install.sh)'
                            % (source, ', '.join(missing)))
    return module


def _pool_mod():
    """The `cnb_pool` module that matches this file's version.

    This module is installed twice: into /opt/cnb-imgre beside `cnb_pool.py`, and
    as /usr/local/bin/cnb_accounts.py, which has no siblings. A copy of
    `cnb_pool.py` beside the second one is a separate file that an upgrade can
    forget to refresh, and because Python puts the running script's directory
    first on `sys.path`, that stale copy silently wins a plain `import cnb_pool`.
    A module without the cursor API then makes `show-pool` fail with
    `module 'cnb_pool' has no attribute 'state_epoch'` -- exactly when someone is
    asking it why the pointer went back to the head at the month boundary.
    So the installed directory is resolved explicitly, and a module missing the
    cursor API is reported as a broken install instead of surfacing mid-report.
    """
    global _POOL_MODULE
    if _POOL_MODULE is not None:
        return _POOL_MODULE
    here = os.path.dirname(os.path.abspath(__file__))
    # The installed directory is authoritative. If it holds cnb_pool.py at all,
    # that file must be the right one: falling back to a copy beside this script
    # after finding a stale module in the install directory would hide a
    # half-finished upgrade instead of reporting it.
    for directory in (POOL_HOME, here):
        module = _load_pool_from(directory)
        if module is not None:
            _POOL_MODULE = _check_pool(module, directory)
            return _POOL_MODULE
    try:
        import cnb_pool
    except ImportError:
        raise RegistryError('cannot import cnb_pool; expected %s (or CNB_POOL_HOME) to '
                            'hold it (run install.sh)' % POOL_HOME)
    _POOL_MODULE = _check_pool(cnb_pool, 'sys.path')
    return _POOL_MODULE


def _put_pool(args):
    """Set the system key and/or the ordered chain (one writer, atomic)."""
    # An omitted --chain inherits the current one; an explicitly empty --chain
    # is how an operator removes the pool, so it must not read as "not given".
    if args.chain is None and args.key_file is None:
        raise RegistryError('nothing to do: pass --chain and/or --key-file')
    chain_arg = ([part.strip() for part in args.chain.split(',') if part.strip()]
                 if args.chain is not None else None)
    key = _read_secret(args.key_file, '--key-file') if args.key_file else None

    def mutate(doc):
        chain = chain_arg if chain_arg is not None else chain_of(doc)
        return set_pool(doc, chain, key=key, keep_key=key is None)

    updated = update_registry(args.path, mutate)
    chain = chain_of(updated)
    if not chain:
        # Removing every member removes the pool; say so instead of leaving the
        # caller to infer it from the printed line.
        print('pool removed (empty chain)')
    else:
        print('stored pool (chain=%s key=%s)'
              % ('>'.join(chain), 'set' if pool_digest(updated) else 'unset'))


def _rotate_pool(args):
    """Set which chain member is in use now, without touching priority."""
    pool = _pool_mod()
    doc = load(args.path)
    chain = chain_of(doc)
    if not chain:
        raise RegistryError('pool is not configured; run put-pool first')
    state = _pool_state_path(args)
    if args.id is not None:
        if args.id not in chain:
            raise RegistryError('account %r is not in the pool chain (%s)'
                                % (args.id, '>'.join(chain)))
        active = args.id
    else:
        active = pool.next_member(chain, pool.load_state(state))
    if not pool.save_state(active, state):
        raise RegistryError('cannot write pool state %s' % state)
    print('pool active account: %s (chain=%s)' % (active, '>'.join(chain)))


def _show_pool(args):
    """Print the pool configuration plus the account currently in use."""
    pool = _pool_mod()
    doc = load(args.path)
    chain = chain_of(doc)
    if not chain:
        print('pool: not configured')
        return
    state = _pool_state_path(args)
    active = pool.load_state(state)
    print('chain:  %s' % ' > '.join(chain))
    print('key:    %s' % ('set' if pool_digest(doc) else 'unset'))
    if not active:
        # An empty cursor means the head is used. Say why, because "it went back
        # to the first account on its own" is the month boundary at work rather
        # than a lost setting.
        stamp = pool.state_epoch(state)
        if stamp and stamp != pool.current_month():
            print('active: %s (chain head; the recorded pointer is from %s and the '
                  'month has since changed)' % (chain[0], stamp))
        else:
            print('active: %s (chain head; nothing has failed over yet)' % chain[0])
    elif active not in chain:
        print('active: %s (no longer a member; the head is used)' % active)
    else:
        print('active: %s' % active)


def _hash(args):
    key = _read_secret(args.key_file, '--key-file')
    print(key_digest(key))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--path', default=DEFAULT_PATH, help='registry file (default %(default)s)')
    sub = parser.add_subparsers(dest='command', required=True)

    put = sub.add_parser('put-account', help='create or update one account')
    put.add_argument('--id', required=True, help='account id, e.g. primary')
    put.add_argument('--key-file', help='file holding the client key (plaintext is never stored)')
    put.add_argument('--reg-token', help='relay registration secret; keep the current one if omitted')
    put.add_argument('--upstream', help='workspace subdomain to point at')
    put.add_argument('--clear-upstream', action='store_true', help='forget the current upstream')
    put.add_argument('--port', type=int, help='workspace proxy port (default 9001)')
    put.add_argument('--repo', help='CNB repo whose workspace serves this account')
    put.add_argument('--cnb-token-file', help='file holding the CNB personal access token')
    put.set_defaults(func=_put_account)

    listing = sub.add_parser('list', help='show accounts without secrets')
    listing.set_defaults(func=_list)

    put_pool = sub.add_parser('put-pool', help='set the system key and/or the priority chain')
    put_pool.add_argument('--key-file', help='file holding the system key (plaintext is never stored)')
    put_pool.add_argument('--chain', help='comma-separated account ids, highest priority first '
                                        '(empty string removes the pool)')
    put_pool.set_defaults(func=_put_pool)

    show_pool = sub.add_parser('show-pool', help='print the chain and the account in use')
    show_pool.add_argument('--state', default=None, help='pool state file')
    show_pool.set_defaults(func=_show_pool)

    rotate = sub.add_parser('rotate-pool', help='change which chain member is in use')
    rotate.add_argument('--id', help='account id to use from now on')
    rotate.add_argument('--next', action='store_true', help='step to the next member (default)')
    rotate.add_argument('--state', default=None, help='pool state file')
    rotate.set_defaults(func=_rotate_pool)

    hashing = sub.add_parser('hash', help='print the digest of a client key (diagnostics)')
    hashing.add_argument('--key-file', required=True)
    hashing.set_defaults(func=_hash)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (RegistryError, OSError) as exc:
        print('error: %s' % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
