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

Writers replace the file atomically, so readers never observe a partial document
and the relay reloads by mtime without a lock. One writer at a time is still
required (`put_account` is read-modify-write); the registration service is
single-threaded and installation is offline.
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile

DEFAULT_PATH = '/etc/cnb-ai/config/accounts.json'
VERSION = 1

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


def validate(doc):
    """Validate a whole document and return it unchanged.

    An empty ``accounts`` map is valid: it is the bootstrap state, and every
    component fails closed on it (the relay rejects all keys, the watchdog
    reports that there is nothing to watch). That is preferable to refusing to
    write the first account into a freshly installed registry.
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
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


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
    doc = load(args.path) if os.path.exists(args.path) else {'version': VERSION, 'accounts': {}}
    current = doc['accounts'].get(args.id) or {}
    key = _read_secret(args.key_file, '--key-file') if args.key_file else None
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
        cnb_token=(_read_secret(args.cnb_token_file, '--cnb-token-file')
                   if args.cnb_token_file else current.get('cnb_token', '')))
    dump(args.path, add_account(doc, args.id, entry))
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

    hashing = sub.add_parser('hash', help='print the digest of a client key (diagnostics)')
    hashing.add_argument('--key-file', required=True)
    hashing.set_defaults(func=_hash)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except RegistryError as exc:
        print('error: %s' % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
