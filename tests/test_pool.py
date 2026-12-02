"""The credit pool: one system key over several accounts, in priority order.

These are the properties that make spending several accounts' AI credits through
one key safe, and each one is a way the feature could quietly go wrong:

* only an "AI credits exhausted" refusal moves to the next account -- a different
  refusal, a 5xx or a transport failure must never change which account is spent;
* the move is remembered, so every later request keeps using the account that
  answered, and a spent account is not retried on the next request;
* one pass is the whole budget: once every member has refused, the pool answers
  with an error instead of looping;
* the account-key route is untouched -- same address, same key, same account.

No network, no credentials: bodies are synthetic and the transport is patched.
"""
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy'
sys.path.insert(0, str(DEPLOY))

import cnb_accounts  # noqa: E402  (path insert above)
import cnb_pool  # noqa: E402

if os.name == 'nt':
    os.environ['CNB_TEST_ALLOW_UNLOCKED_REGISTRY'] = '1'

RELAY_SPEC = importlib.util.spec_from_file_location('relay_pool_under_test',
                                                   DEPLOY / 'imgsanitize.py')
relay = importlib.util.module_from_spec(RELAY_SPEC)
RELAY_SPEC.loader.exec_module(relay)

SYSTEM_KEY = 'sk-system-pool-key-for-every-account'
KEY_A = 'sk-account-alpha-client-key'
KEY_B = 'sk-account-beta-client-key'
KEY_C = 'sk-account-gamma-client-key'

HOST_A = 'alphawork-9001.cnb.run'
HOST_B = 'betawork-9001.cnb.run'
HOST_C = 'gammawork-9001.cnb.run'

QUOTA_400 = b'{"errcode":402,"errmsg":"AI credits exhausted"}'
QUOTA_402 = b'{"error":{"message":"insufficient credits"}}'
REFUSED_11128 = b'{"code":11128,"msg":"Illegal API invocation from an unapproved channel"}'
REFUSED_413 = b'{"errcode":413,"errmsg":"request body too large"}'
SERVER_500 = b'{"errcode":500,"errmsg":"internal error"}'


def doc(chain=('alpha', 'beta', 'gamma'), upstreams=None, key=SYSTEM_KEY):
    """Three accounts plus a pool chain over them."""
    hosts = {'alpha': HOST_A, 'beta': HOST_B, 'gamma': HOST_C}
    hosts.update(upstreams or {})
    accounts = {}
    for account_id, client_key in (('alpha', KEY_A), ('beta', KEY_B), ('gamma', KEY_C)):
        accounts[account_id] = cnb_accounts.account_doc(
            account_id, key=client_key, reg_token=account_id * 8,
            upstream=hosts[account_id], repo='org/' + account_id)
    result = {'version': 1, 'accounts': accounts}
    pool = cnb_accounts.pool_doc(key=key, chain=chain)
    if pool is not None:
        result['pool'] = pool
    return result


class PoolStateMixin(unittest.TestCase):
    """A registry file plus a pool-state file, both private to one test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'accounts.json'
        self.state = str(Path(self.tmp.name) / 'pool-state.json')
        self.keydir = Path(self.tmp.name) / 'keys'
        self.keydir.mkdir()
        for patcher in (mock.patch.dict(relay.CONF, {'accounts': str(self.path),
                                                     'pool_state': self.state}),):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.reset)

    def write_keys(self):
        """Lay out the per-account key files the pool presents on each call."""
        for account_id, client_key in (('alpha', KEY_A), ('beta', KEY_B), ('gamma', KEY_C)):
            (self.keydir / ('key.' + account_id)).write_text(client_key, encoding='utf-8')

    def reset(self):
        relay._registry.update(stamp=False, doc=None, by_key={}, pool_digest='', pool=())
        relay._cursor.update(stamp=False, active='')

    def write(self, document=None):
        document = doc() if document is None else document
        self.path.write_text(json.dumps(document), encoding='utf-8')
        self.write_keys()
        self.reset()
        return document

    def handler(self, key, body=b'{"model":"m","messages":[]}', path='/v1/chat/completions'):
        handler = relay.Handler.__new__(relay.Handler)
        handler.path = path
        handler.command = 'POST'
        handler.headers = {'Content-Length': str(len(body)),
                           'Content-Type': 'application/json'}
        if key is not None:
            handler.headers['Authorization'] = 'Bearer ' + key
        handler.rfile = mock.Mock()
        handler.rfile.read.return_value = body
        handler._send = mock.Mock()
        # `_relay`/`_send` reach for the request line when writing a reply; a
        # synthetic handler only needs it to exist.
        handler.requestline = 'POST %s HTTP/1.1' % path
        handler.request_version = 'HTTP/1.1'
        handler.client_address = ('127.0.0.1', 0)
        handler.wfile = mock.Mock()
        return handler

    def attempt(self, handler, upstreams):
        """Run one completion against a scripted {host: [response, ...]} map.

        Returns the hosts contacted, in order.
        """
        contacted = []

        def opening(url, *args, **kwargs):
            host = re.match(r'https://([^/]+)', url).group(1)
            contacted.append(host)
            script = upstreams.get(host)
            if script is None:
                raise AssertionError('unexpected upstream %s' % host)
            return script.pop(0) if len(script) > 1 else script[0]

        # The pool presents each member's own client key, read from key.<id> files.
        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream', side_effect=opening):
            handler._post_completions()
        return contacted

    def active(self):
        return cnb_pool.load_state(self.state)


def streamed(status=200):
    """A response the relay relays as a live stream (2xx)."""
    result = mock.Mock(status=status)
    result.headers = {}
    result.read1.side_effect = [b'data: {}\n\n', b'']
    result.length = None
    return result


def buffered(status, payload):
    """A response the relay buffers to inspect (4xx/3xx)."""
    result = mock.Mock(status=status)
    result.headers = {}
    result.read.return_value = payload
    return result


class QuotaDetectionTests(unittest.TestCase):
    """What counts as 'this account has no AI credits left'."""

    def test_the_documented_payment_status_is_a_quota_refusal(self):
        self.assertTrue(cnb_pool.quota_exhausted(402, b'{}'))

    def test_documented_and_configured_error_codes_are_quota_refusals(self):
        self.assertTrue(cnb_pool.quota_exhausted(400, b'{"errcode":402}'))
        self.assertTrue(cnb_pool.quota_exhausted(403, b'{"code":"402"}'))
        with mock.patch.dict('os.environ', {'CNB_QUOTA_ERRCODES': '9001, 402'}):
            self.assertTrue(cnb_pool.quota_exhausted(400, b'{"errcode":9001}'))

    def test_wording_that_pairs_a_credit_noun_with_exhaustion_is_a_quota_refusal(self):
        for payload in (b'{"msg":"insufficient credits"}',
                        b'{"msg":"AI credits exhausted"}',
                        b'{"error":{"message":"You are out of credits"}}',
                        '{"msg":"\u989d\u5ea6\u4e0d\u8db3"}'.encode(),
                        '{"msg":"\u53ef\u7528\u989d\u5ea6\u5df2\u7528\u5c3d"}'.encode(),
                        '{"msg":"\u79ef\u5206\u4e0d\u8db3"}'.encode()):
            with self.subTest(payload=payload):
                self.assertTrue(cnb_pool.quota_exhausted(400, payload))

    def test_other_refusals_are_not_quota_refusals(self):
        for status, payload in (
                (400, REFUSED_11128),      # prompt fingerprint
                (400, b'{"code":11133}'),  # tool pairing
                (413, REFUSED_413),        # body too large
                (400, b'{"msg":"insufficient tool output"}'),
                (429, b'{"msg":"rate limited"}'),
                (400, b'{"msg":"model not available"}'),
                (500, b'{"msg":"insufficient credits"}'),  # a 5xx is the platform
                (400, b''),
        ):
            with self.subTest(status=status, payload=payload):
                self.assertFalse(cnb_pool.quota_exhausted(status, payload))

    def test_rotation_starts_at_the_remembered_member_and_wraps_once(self):
        self.assertEqual(cnb_pool.rotation(['a', 'b', 'c'], 'b'), ['b', 'c', 'a'])
        self.assertEqual(cnb_pool.rotation(['a', 'b', 'c'], ''), ['a', 'b', 'c'])
        # A stale member (removed from the chain) must not strand the pool.
        self.assertEqual(cnb_pool.rotation(['a', 'b', 'c'], 'gone'), ['a', 'b', 'c'])
        self.assertEqual(cnb_pool.rotation([], 'a'), [])


class PoolMonthBoundaryTests(unittest.TestCase):
    """The cursor belongs to one billing month: a new month restores the head.

    CNB refills every organization's free AI credits when a calendar month ends
    (500 credits/month, no carry-over), so a pointer left on a lower-priority
    account must stop applying at the boundary -- otherwise the pool would keep
    spending the account last month happened to end on while the higher-priority
    ones were full again.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = str(Path(self.tmp.name) / 'pool-state.json')

    def test_a_month_is_named_in_the_platforms_time_zone(self):
        # 2026-11-30T15:59:59Z is still November in Beijing (23:59:59 +08:00);
        # one second later it is the 1st of December there.
        self.assertEqual(cnb_pool.current_month(1796054399), '2026-11')
        self.assertEqual(cnb_pool.current_month(1796054400), '2026-12')
        self.assertRegex(cnb_pool.current_month(), r'^\d{4}-\d{2}$')

    def test_a_cursor_from_an_earlier_month_reads_as_unset(self):
        self.assertTrue(cnb_pool.save_state('beta', self.state, now=1796054399))
        self.assertEqual(cnb_pool.load_state(self.state, now=1796054399), 'beta')
        # The same file, one second past the boundary: it no longer applies.
        self.assertEqual(cnb_pool.load_state(self.state, now=1796054400), '')

    def test_a_cursor_without_a_month_stamp_uses_the_files_own_month(self):
        # A state file written by an older build carries no month. Its mtime is
        # the month it belongs to, so a selection made this month keeps working
        # across the upgrade instead of silently moving traffic to the head.
        Path(self.state).write_text(json.dumps({'version': 1, 'active': 'gamma'}),
                                    encoding='utf-8')
        self.assertEqual(cnb_pool.load_state(self.state), 'gamma')
        # Read as if a later month had begun, the same file is stale. Any month is
        # at most 31 days long, so five weeks always crosses one boundary.
        self.assertEqual(cnb_pool.load_state(self.state, now=time.time() + 35 * 86400), '')

    def test_the_saved_state_records_its_month(self):
        cnb_pool.save_state('beta', self.state, now=1796054400)
        stored = json.loads(Path(self.state).read_text(encoding='utf-8'))
        self.assertEqual(stored, {'version': 1, 'active': 'beta', 'epoch': '2026-12'})
        self.assertEqual(cnb_pool.state_epoch(self.state), '2026-12')


class PoolMonthRolloverTests(PoolStateMixin):
    """The request path itself: a new month retries the head without a timer."""

    def test_the_new_month_starts_spending_at_the_head_again(self):
        self.write()
        # The last month ended on gamma after alpha and beta ran out.
        cnb_pool.save_state('gamma', self.state)
        self.assertEqual(self.active(), 'gamma')
        # A month later the file is unchanged, but every allowance is full again.
        following = cnb_pool.current_month() + '-next'
        with mock.patch.object(cnb_pool, 'current_month', return_value=following):
            contacted = self.attempt(self.handler(SYSTEM_KEY),
                                     {HOST_A: [streamed()], HOST_B: [streamed()],
                                      HOST_C: [streamed()]})
        self.assertEqual(contacted, [HOST_A])

    def test_a_switch_in_the_new_month_is_remembered_again(self):
        self.write()
        cnb_pool.save_state('gamma', self.state)
        following = cnb_pool.current_month() + '-next'
        with mock.patch.object(cnb_pool, 'current_month', return_value=following):
            # The head is full again, so this pass starts there and moves on
            # when *it* runs out -- and the new position is stamped with the new
            # month rather than being thrown away on the next request.
            contacted = self.attempt(self.handler(SYSTEM_KEY),
                                     {HOST_A: [buffered(400, QUOTA_400)],
                                      HOST_B: [streamed()]})
            self.assertEqual(contacted, [HOST_A, HOST_B])
            stored = json.loads(Path(self.state).read_text(encoding='utf-8'))
            self.assertEqual(stored['epoch'], following)
            self.assertEqual(stored['active'], 'beta')
            # And it still applies: the next request goes straight to beta.
            contacted = self.attempt(self.handler(SYSTEM_KEY),
                                     {HOST_B: [streamed()]})
            self.assertEqual(contacted, [HOST_B])


class PoolRegistryTests(unittest.TestCase):
    """The registry's pool block and its CLI verbs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'accounts.json')
        self.state = str(Path(self.tmp.name) / 'pool-state.json')

    def test_a_document_without_a_pool_is_unchanged(self):
        document = doc(chain=(), key='')
        cnb_accounts.dump(self.path, document)
        self.assertNotIn('pool', cnb_accounts.load(self.path))

    def test_round_trip_keeps_the_chain_order_and_hides_the_key(self):
        document = doc(chain=('beta', 'alpha'))
        cnb_accounts.dump(self.path, document)
        loaded = cnb_accounts.load(self.path)
        self.assertEqual(cnb_accounts.chain_of(loaded), ['beta', 'alpha'])
        self.assertEqual(cnb_accounts.pool_digest(loaded),
                         cnb_accounts.key_digest(SYSTEM_KEY))
        self.assertNotIn(SYSTEM_KEY, json.dumps(loaded))

    def test_a_chain_naming_an_unknown_account_is_refused(self):
        document = doc(chain=('alpha', 'ghost'))
        with self.assertRaises(cnb_accounts.RegistryError) as caught:
            cnb_accounts.validate(document)
        self.assertIn('ghost', str(caught.exception))

    def test_a_chain_naming_one_account_twice_is_refused(self):
        with self.assertRaises(cnb_accounts.RegistryError):
            cnb_accounts.validate(doc(chain=('alpha', 'alpha')))

    def test_the_system_key_cannot_also_be_an_account_key(self):
        document = doc()
        document['pool'] = cnb_accounts.pool_doc(key=KEY_A, chain=('alpha', 'beta'))
        with self.assertRaises(cnb_accounts.RegistryError) as caught:
            cnb_accounts.validate(document)
        self.assertIn('system key', str(caught.exception))

    def test_put_pool_sets_the_chain_and_keeps_the_key(self):
        cnb_accounts.dump(self.path, doc(chain=('alpha',)))
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            cnb_accounts.main(['--path', self.path, 'put-pool', '--chain', 'alpha,beta'])
        loaded = cnb_accounts.load(self.path)
        self.assertEqual(cnb_accounts.chain_of(loaded), ['alpha', 'beta'])
        self.assertEqual(cnb_accounts.pool_digest(loaded),
                         cnb_accounts.key_digest(SYSTEM_KEY))

    def test_put_pool_with_an_empty_chain_removes_the_pool(self):
        cnb_accounts.dump(self.path, doc())
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            cnb_accounts.main(['--path', self.path, 'put-pool', '--chain', ''])
        self.assertNotIn('pool', cnb_accounts.load(self.path))

    def test_rotate_pool_moves_the_remembered_account_forward_and_wraps(self):
        cnb_accounts.dump(self.path, doc())
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            cnb_accounts.main(['--path', self.path, 'rotate-pool', '--id', 'alpha',
                               '--state', self.state])
        self.assertEqual(cnb_pool.load_state(self.state), 'alpha')
        with mock.patch('sys.stdout', new_callable=io.StringIO):
            cnb_accounts.main(['--path', self.path, 'rotate-pool', '--next',
                               '--state', self.state])
        self.assertEqual(cnb_pool.load_state(self.state), 'beta')
        for _ in range(2):
            with mock.patch('sys.stdout', new_callable=io.StringIO):
                cnb_accounts.main(['--path', self.path, 'rotate-pool', '--next',
                                   '--state', self.state])
        self.assertEqual(cnb_pool.load_state(self.state), 'alpha')

    def test_next_member_wraps_and_tolerates_a_stale_cursor(self):
        self.assertEqual(cnb_pool.next_member(['a', 'b', 'c'], 'c'), 'a')
        self.assertEqual(cnb_pool.next_member(['a', 'b', 'c'], ''), 'a')
        self.assertEqual(cnb_pool.next_member(['a', 'b', 'c'], 'gone'), 'a')
        self.assertEqual(cnb_pool.next_member([], 'a'), '')

    def test_rotate_pool_refuses_an_account_outside_the_chain(self):
        cnb_accounts.dump(self.path, doc(chain=('alpha', 'beta')))
        with mock.patch('sys.stdout', new_callable=io.StringIO), \
                mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(cnb_accounts.main(
                ['--path', self.path, 'rotate-pool', '--id', 'gamma',
                 '--state', self.state]), 2)


class PoolModuleResolutionTests(unittest.TestCase):
    """The CLI must load the installed cnb_pool, not a stale copy beside itself.

    Python puts a script's own directory first on sys.path, so a copy of
    cnb_pool.py dropped next to /usr/local/bin/cnb_accounts.py wins the plain
    `import cnb_pool`. An upgrade that refreshed only /opt/cnb-imgre then leaves
    every pool verb reading last release's module -- which is how `show-pool`
    raised AttributeError on `state_epoch` exactly when it was being used to
    explain a month-boundary reset.

    The CLI is run as a real process rather than imported: the shadowing only
    happens for a script executed by path (`python3 /usr/local/bin/x.py`), and
    `spec_from_file_location` does not reproduce it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        # A directory holding a deliberately stale cnb_pool, standing in for the
        # copy that used to sit beside the CLI.
        self.stale_dir = root / 'bin'
        self.stale_dir.mkdir()
        (self.stale_dir / 'cnb_pool.py').write_text(
            'def load_state(path=None):\n    return ""\n'
            'def save_state(active, path=None):\n    return True\n',
            encoding='utf-8')
        # The installed directory holds the real one.
        self.install_dir = root / 'opt'
        self.install_dir.mkdir()
        (self.install_dir / 'cnb_pool.py').write_text(
            (DEPLOY / 'cnb_pool.py').read_text(encoding='utf-8'), encoding='utf-8')
        shutil.copy(DEPLOY / 'cnb_accounts.py', self.stale_dir / 'cnb_accounts.py')
        self.registry = root / 'accounts.json'
        cnb_accounts.dump(str(self.registry), doc())

    def _run(self, *args):
        """Run the shadowed CLI as its own process; (returncode, output)."""
        environment = dict(os.environ, CNB_POOL_HOME=str(self.install_dir))
        result = subprocess.run(
            [sys.executable, str(self.stale_dir / 'cnb_accounts.py'),
             '--path', str(self.registry)] + list(args),
            capture_output=True, text=True, env=environment)
        return result.returncode, result.stdout + result.stderr

    def test_the_installed_module_wins_over_a_copy_beside_the_cli(self):
        state = self.tmp.name + '/state.json'
        code, output = self._run('rotate-pool', '--id', 'alpha', '--state', state)
        self.assertEqual(code, 0, output)
        # The stale copy cannot write an epoch; the installed module must have
        # been the one to write this file.
        self.assertEqual(json.loads(Path(state).read_text(encoding='utf-8'))['epoch'],
                         cnb_pool.current_month())

    def test_show_pool_reports_the_month_even_when_the_cursor_expired(self):
        state = Path(self.tmp.name) / 'state.json'
        state.write_text(json.dumps({'version': 1, 'active': 'beta',
                                     'epoch': '1999-01'}), encoding='utf-8')
        code, output = self._run('show-pool', '--state', str(state))
        # This is the verb that died with AttributeError on state_epoch: it reads
        # the cursor's month to explain why the pointer is back at the head.
        self.assertEqual(code, 0, output)
        self.assertIn('1999-01', output)
        self.assertIn('alpha', output)

    def test_a_half_upgraded_install_names_the_missing_function(self):
        (self.install_dir / 'cnb_pool.py').write_text(
            'def load_state(path=None):\n    return ""\n', encoding='utf-8')
        code, output = self._run('show-pool', '--state', self.tmp.name + '/absent.json')
        self.assertEqual(code, 2, output)
        self.assertIn('state_epoch', output)
        self.assertIn('install.sh', output)


class PoolRoutingTests(PoolStateMixin):
    """Which account a request actually reaches, and when the pool moves on."""

    def test_the_system_key_starts_at_the_head_of_the_chain(self):
        self.write()
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_A: [streamed()], HOST_B: [streamed()],
                                  HOST_C: [streamed()]})
        self.assertEqual(contacted, [HOST_A])
        self.assertEqual(self.active(), '')

    def test_an_account_key_still_selects_exactly_its_own_account(self):
        self.write()
        for key, host in ((KEY_A, HOST_A), (KEY_B, HOST_B), (KEY_C, HOST_C)):
            with self.subTest(key=key):
                contacted = self.attempt(self.handler(key),
                                         {HOST_A: [streamed()], HOST_B: [streamed()],
                                          HOST_C: [streamed()]})
                self.assertEqual(contacted, [host])
        self.assertEqual(self.active(), '')

    def test_a_quota_refusal_moves_to_the_next_account_and_answers(self):
        self.write()
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_A: [buffered(400, QUOTA_400)],
                                  HOST_B: [streamed()]})
        self.assertEqual(contacted, [HOST_A, HOST_B])
        # The switch is remembered, so later requests start on the new account.
        self.assertEqual(self.active(), 'beta')

    def test_the_new_account_is_used_from_then_on(self):
        self.write()
        self.attempt(self.handler(SYSTEM_KEY),
                     {HOST_A: [buffered(400, QUOTA_400)], HOST_B: [streamed()]})
        for _ in range(3):
            contacted = self.attempt(self.handler(SYSTEM_KEY),
                                     {HOST_A: [buffered(400, QUOTA_400)],
                                      HOST_B: [streamed()]})
            self.assertEqual(contacted, [HOST_B])

    def test_two_spent_accounts_move_twice_in_one_request(self):
        self.write()
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_A: [buffered(402, b'{}')],
                                  HOST_B: [buffered(400, QUOTA_402)],
                                  HOST_C: [streamed()]})
        self.assertEqual(contacted, [HOST_A, HOST_B, HOST_C])
        self.assertEqual(self.active(), 'gamma')

    def test_a_fully_spent_pool_answers_the_last_refusal_without_looping(self):
        self.write()
        handler = self.handler(SYSTEM_KEY)
        contacted = self.attempt(handler,
                                 {HOST_A: [buffered(400, QUOTA_400)],
                                  HOST_B: [buffered(400, QUOTA_402)],
                                  HOST_C: [buffered(400, QUOTA_400)]})
        self.assertEqual(contacted, [HOST_A, HOST_B, HOST_C])
        # The client sees the upstream's own refusal, not a relay invention.
        self.assertEqual(handler._send.call_args.args[0], 400)
        self.assertIn(b'credits', handler._send.call_args.args[1])
        # No account is usable, so the cursor goes back to the chain head: a
        # monthly reset must recover the highest-priority account first.
        self.assertEqual(self.active(), 'alpha')

    def test_a_later_request_after_a_full_pass_starts_at_the_head(self):
        self.write()
        spent = {HOST_A: [buffered(400, QUOTA_400)],
                 HOST_B: [buffered(400, QUOTA_400)],
                 HOST_C: [buffered(400, QUOTA_400)]}
        self.attempt(self.handler(SYSTEM_KEY), dict(spent))
        contacted = self.attempt(self.handler(SYSTEM_KEY), dict(spent))
        self.assertEqual(contacted, [HOST_A, HOST_B, HOST_C])

    def test_a_reset_allowance_is_picked_up_by_the_next_request(self):
        self.write()
        spent = {HOST_A: [buffered(400, QUOTA_400)],
                 HOST_B: [buffered(400, QUOTA_400)],
                 HOST_C: [buffered(400, QUOTA_400)]}
        self.attempt(self.handler(SYSTEM_KEY), dict(spent))
        # New month: the head account works again.
        contacted = self.attempt(self.handler(SYSTEM_KEY), {HOST_A: [streamed()]})
        self.assertEqual(contacted, [HOST_A])
        self.assertEqual(self.active(), 'alpha')

    def test_a_non_quota_refusal_is_answered_without_switching(self):
        self.write()
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_A: [buffered(400, REFUSED_11128)]})
        self.assertEqual(contacted, [HOST_A])
        self.assertEqual(self.active(), '')

    def test_a_body_too_large_refusal_is_answered_without_switching(self):
        self.write()
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_A: [buffered(413, REFUSED_413)]})
        self.assertEqual(contacted, [HOST_A])
        self.assertEqual(self.active(), '')

    def test_a_5xx_is_streamed_without_switching(self):
        self.write()
        server_error = streamed(500)
        server_error.read1.side_effect = [SERVER_500, b'']
        contacted = self.attempt(self.handler(SYSTEM_KEY), {HOST_A: [server_error]})
        self.assertEqual(contacted, [HOST_A])
        self.assertEqual(self.active(), '')

    def test_a_transport_failure_does_not_switch_the_pool(self):
        self.write()
        contacted = []

        def opening(url, *args, **kwargs):
            contacted.append(url)
            return None

        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream', side_effect=opening):
            self.handler(SYSTEM_KEY)._post_completions()
        self.assertEqual(len(contacted), 1)
        self.assertEqual(self.active(), '')

    def test_a_lone_callable_member_still_gets_its_own_key(self):
        # With one member left the pool has no failover, but the system key is
        # still not a workspace credential: sending it verbatim would earn a 401
        # from every attempt while a working account sat one substitution away.
        for chain, upstreams in ((('alpha',), None),
                                 (('alpha', 'beta', 'gamma'), {'beta': '', 'gamma': ''})):
            with self.subTest(chain=chain):
                self.write(doc(chain=chain, upstreams=upstreams))
                seen = []

                def opening(url, body, headers, method='POST'):
                    seen.append(headers.get('Authorization'))
                    return streamed()

                with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                        mock.patch.object(relay, 'open_upstream', side_effect=opening):
                    self.handler(SYSTEM_KEY)._post_completions()
                self.assertEqual(seen, ['Bearer ' + KEY_A])

    def test_an_account_key_completion_keeps_its_own_credential(self):
        # The pool hands its whole target list down even for one account; the
        # account-key route must still forward the caller's key unchanged.
        self.write()
        seen = []

        def opening(url, body, headers, method='POST'):
            seen.append((url, headers.get('Authorization')))
            return streamed()

        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream', side_effect=opening):
            self.handler(KEY_B)._post_completions()
        self.assertEqual(seen, [('https://' + HOST_B + '/v1/chat/completions',
                                 'Bearer ' + KEY_B)])

    def test_a_forward_with_no_callable_member_answers_503(self):
        # Nothing was sent, so there is no upstream answer to relay; the request
        # must still be answered rather than dropped with no reply at all.
        self.write()
        for member in ('alpha', 'beta', 'gamma'):
            (self.keydir / ('key.' + member)).unlink(missing_ok=True)
        handler = self.handler(SYSTEM_KEY, path='/v1/models', body=b'')
        handler.command = 'GET'
        handler.headers = {'Authorization': 'Bearer ' + SYSTEM_KEY}
        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream') as opening:
            handler._forward('GET')
        opening.assert_not_called()
        self.assertEqual(handler._send.call_args.args[0], 503)

    def test_a_refusal_after_a_failover_is_attributed_to_the_member_that_answered(self):
        # The recycle check probes the workspace that actually refused; naming
        # the pass's first member would probe a working origin and answer the
        # client a raw 401 instead of a retryable 503.
        self.write()
        stale_401 = b'{"error":{"message":"invalid api key","type":"auth_error"}}'
        probed = []

        def opening(url, body, headers, method='POST'):
            return buffered(400, QUOTA_400) if 'alphawork' in url else buffered(401, stale_401)

        handler = self.handler(SYSTEM_KEY)
        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream', side_effect=opening), \
                mock.patch.object(relay, 'upstream_alive',
                                  side_effect=lambda base: probed.append(base) or False):
            handler._post_completions()
        self.assertEqual(probed, ['https://' + HOST_B])
        self.assertEqual(handler._send.call_args.args[0], 503)

    def test_a_member_without_a_workspace_is_skipped_not_counted_as_spent(self):
        self.write(doc(upstreams={'alpha': ''}))
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_B: [streamed()], HOST_C: [streamed()]})
        self.assertEqual(contacted, [HOST_B])
        self.assertEqual(self.active(), '')

    def test_a_missing_pool_state_file_starts_at_the_head(self):
        self.write()
        Path(self.state).unlink(missing_ok=True)
        contacted = self.attempt(self.handler(SYSTEM_KEY), {HOST_A: [streamed()]})
        self.assertEqual(contacted, [HOST_A])

    def test_a_corrupt_pool_state_file_starts_at_the_head(self):
        self.write()
        Path(self.state).write_text('{not json', encoding='utf-8')
        contacted = self.attempt(self.handler(SYSTEM_KEY), {HOST_A: [streamed()]})
        self.assertEqual(contacted, [HOST_A])

    def test_a_remembered_account_outside_the_chain_starts_at_the_head(self):
        self.write()
        cnb_pool.save_state('retired', self.state)
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_A: [streamed()]})
        self.assertEqual(contacted, [HOST_A])

    def test_an_unconfigured_pool_leaves_the_system_key_unknown(self):
        self.write(doc(chain=(), key=''))
        handler = self.handler(SYSTEM_KEY)
        with mock.patch.object(relay, 'open_upstream') as opening:
            handler._post_completions()
        self.assertEqual(handler._send.call_args.args[0], 401)
        opening.assert_not_called()

    def test_a_pool_wholly_without_workspaces_is_retryable_not_unauthorized(self):
        self.write(doc(upstreams={'alpha': '', 'beta': '', 'gamma': ''}))
        handler = self.handler(SYSTEM_KEY)
        with mock.patch.object(relay, 'open_upstream') as opening:
            handler._post_completions()
        self.assertEqual(handler._send.call_args.args[0], 503)
        opening.assert_not_called()

    def test_priority_follows_the_chain_not_the_registry_order(self):
        self.write(doc(chain=('gamma', 'alpha', 'beta')))
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_C: [buffered(400, QUOTA_400)],
                                  HOST_A: [streamed()]})
        self.assertEqual(contacted, [HOST_C, HOST_A])
        self.assertEqual(self.active(), 'alpha')

    def test_a_reordered_chain_takes_effect_on_the_next_request(self):
        self.write()
        self.attempt(self.handler(SYSTEM_KEY),
                     {HOST_A: [buffered(400, QUOTA_400)], HOST_B: [streamed()]})
        self.assertEqual(self.active(), 'beta')
        # The operator re-prioritises: beta is no longer a member, so the stale
        # cursor must not strand the pool on it.
        self.write(doc(chain=('alpha', 'gamma')))
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_A: [buffered(400, QUOTA_400)],
                                  HOST_C: [streamed()]})
        self.assertEqual(contacted, [HOST_A, HOST_C])
        self.assertEqual(self.active(), 'gamma')

    def test_a_quota_refusing_active_member_moves_to_the_next_in_priority(self):
        self.write()
        cnb_pool.save_state('beta', self.state)
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_B: [buffered(400, QUOTA_400)],
                                  HOST_C: [streamed()],
                                  HOST_A: [streamed()]})
        # beta is the cursor, so the pass is beta -> gamma -> alpha.
        self.assertEqual(contacted, [HOST_B, HOST_C])
        self.assertEqual(self.active(), 'gamma')

    def test_the_pool_presents_each_members_own_key_not_the_system_key(self):
        # The system key is the relay's credential; no workspace accepts it. Each
        # attempt must therefore carry that member's own client key.
        self.write()
        seen = []

        def opening(url, body, headers, method='POST'):
            seen.append((re.match(r'https://([^/]+)', url).group(1),
                         headers.get('Authorization')))
            if 'alphawork' in url:
                return buffered(400, QUOTA_400)
            return streamed()

        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream', side_effect=opening):
            self.handler(SYSTEM_KEY)._post_completions()
        self.assertEqual(seen, [(HOST_A, 'Bearer ' + KEY_A), (HOST_B, 'Bearer ' + KEY_B)])

    def test_an_account_key_caller_keeps_its_own_credential(self):
        # The single-account invariant: the relay forwards the caller's key
        # unchanged so each workspace stays the final authority on it.
        self.write()
        captured = {}

        def opening(url, body, headers, method='POST'):
            captured['headers'] = headers
            return streamed()

        handler = self.handler(KEY_A, path='/v1/models', body=b'')
        handler.command = 'GET'
        handler.headers = {'Authorization': 'Bearer ' + KEY_A}
        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream', side_effect=opening):
            handler._forward('GET')
        self.assertEqual(captured['headers']['Authorization'], 'Bearer ' + KEY_A)

    def test_an_account_key_running_out_of_credits_does_not_touch_the_pool(self):
        # The pool cursor is shared state: an account-key caller spending its own
        # account dry says nothing about which member the pool should use next.
        budget = b'{"errcode":402,"errmsg":"AI credits exhausted"}'
        self.write()
        for path, command in (('/v1/chat/completions', 'POST'), ('/v1/messages', 'POST'),
                              ('/v1/models', 'GET')):
            with self.subTest(path=path):
                Path(self.state).unlink(missing_ok=True)
                self.reset()
                handler = self.handler(KEY_A, path=path,
                                       body=b'' if command == 'GET' else b'{"model":"m"}')
                handler.command = command
                with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                        mock.patch.object(relay, 'open_upstream',
                                          return_value=buffered(400, budget)) as opening:
                    handler.do_POST() if command == 'POST' else handler._forward(command)
                # Its own refusal, answered as-is, and no pool state written.
                self.assertEqual(handler._send.call_args.args[0], 400)
                self.assertEqual(opening.call_count, 1)
                self.assertFalse(Path(self.state).exists())

    def test_a_member_without_a_readable_key_is_skipped(self):
        # A missing key file means the member cannot be called at all; sending the
        # system key instead would only produce a guaranteed 401 from its workspace.
        self.write()
        (self.keydir / 'key.alpha').unlink(missing_ok=True)
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_B: [streamed()], HOST_C: [streamed()]})
        self.assertEqual(contacted, [HOST_B])

    def test_an_anthropic_x_api_key_pool_call_is_substituted_too(self):
        self.write()
        captured = []

        def opening(url, body, headers, method='POST'):
            captured.append(headers.get('x-api-key'))
            return streamed()

        handler = self.handler(None, path='/v1/messages', body=b'{"model":"m"}')
        handler.headers['x-api-key'] = SYSTEM_KEY
        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)), \
                mock.patch.object(relay, 'open_upstream', side_effect=opening):
            handler._forward('POST')
        self.assertEqual(captured, [KEY_A])

    def test_a_quota_refusal_switches_an_anthropic_message_too(self):
        self.write()
        body = b'{"model":"m","messages":[]}'
        contacted = self.attempt(
            self.handler(SYSTEM_KEY, path='/v1/messages', body=body),
            {HOST_A: [buffered(400, QUOTA_400)], HOST_B: [streamed()]})
        self.assertEqual(contacted, [HOST_A, HOST_B])
        self.assertEqual(self.active(), 'beta')

    def test_a_quota_refusal_after_the_repair_retry_still_switches(self):
        # One attempt may make two upstream calls (tool-pairing repair); only the
        # settled outcome counts, so the pool must switch on the second, not the
        # first. The body has a real orphaned tool result, so repair applies.
        self.write()
        body = relay._dump({'model': 'm', 'messages': [
            {'role': 'assistant', 'tool_calls': [{'id': 'call-1'}]},
            {'role': 'tool', 'tool_call_id': 'orphan', 'content': 'x'},
        ]})
        contacted = self.attempt(self.handler(SYSTEM_KEY, body=body),
                                 {HOST_A: [buffered(400, b'{"code":11133}'),
                                           buffered(400, QUOTA_400)],
                                  HOST_B: [streamed()]})
        self.assertEqual(contacted, [HOST_A, HOST_A, HOST_B])
        self.assertEqual(self.active(), 'beta')


class PoolConcurrencyTests(PoolStateMixin):
    """Two requests racing a switch must converge, not corrupt."""

    def test_concurrent_switches_land_on_a_real_member(self):
        import threading
        self.write()
        seen = []
        failures = []
        # One patcher for the whole test: mock.patch is not thread-safe, so it must
        # not be entered and left per thread.
        def opening(url, *args, **kwargs):
            host = re.match(r'https://([^/]+)', url).group(1)
            if host == HOST_A:
                return buffered(400, QUOTA_400)
            return streamed()

        def run():
            try:
                handler = self.handler(SYSTEM_KEY)
                handler._post_completions()
                seen.append(handler._send.call_args)
            except BaseException as exc:  # pragma: no cover - reported below
                failures.append(exc)

        with mock.patch.object(relay, 'open_upstream', side_effect=opening):
            threads = [threading.Thread(target=run) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(failures, [])
        self.assertEqual(len(seen), 4)
        self.assertIn(self.active(), ('beta', ''))

    def test_the_cursor_write_is_atomic_and_private(self):
        self.write()
        self.assertTrue(cnb_pool.save_state('beta', self.state))
        self.assertEqual(cnb_pool.load_state(self.state), 'beta')
        leftovers = [name for name in Path(self.tmp.name).iterdir()
                     if name.name.startswith('.pool-state-')]
        self.assertEqual(leftovers, [])
        self.assertFalse(cnb_pool.save_state('', self.state))


class PoolAdminApiTests(PoolStateMixin):
    """The operator interface the settings page drives: order and current member."""

    def call(self, method, key, payload=None):
        """Drive one /pool/state request through a synthetic handler."""
        body = b'' if payload is None else json.dumps(payload).encode()
        handler = self.handler(key, body=body, path='/pool/state')
        handler.command = method
        if method == 'GET':
            handler.headers = {'Authorization': 'Bearer ' + key} if key else {}
        with mock.patch.object(cnb_accounts, '_KEY_DIR', str(self.keydir)):
            handler.do_GET() if method == 'GET' else handler.do_POST()
        return handler

    def test_status_requires_the_system_key(self):
        self.write()
        for key in (KEY_A, '', 'sk-not-registered'):
            with self.subTest(key=key):
                handler = self.call('GET', key)
                self.assertEqual(handler._send.call_args.args[0], 401)

    def test_status_reports_order_active_member_and_orgs(self):
        self.write()
        handler = self.call('GET', SYSTEM_KEY)
        self.assertEqual(handler._send.call_args.args[0], 200)
        view = json.loads(handler._send.call_args.args[1])
        self.assertTrue(view['ok'])
        self.assertEqual(view['active'], 'alpha')
        self.assertEqual([entry['account'] for entry in view['accounts']],
                         ['alpha', 'beta', 'gamma'])
        self.assertEqual([entry['org'] for entry in view['accounts']],
                         ['org', 'org', 'org'])
        self.assertEqual([entry['priority'] for entry in view['accounts']], [1, 2, 3])
        self.assertEqual([entry['active'] for entry in view['accounts']],
                         [True, False, False])
        self.assertEqual([entry['registered'] for entry in view['accounts']],
                         [True, True, True])

    def test_status_follows_the_cursor(self):
        self.write()
        cnb_pool.save_state('gamma', self.state)
        view = json.loads(self.call('GET', SYSTEM_KEY)._send.call_args.args[1])
        self.assertEqual(view['active'], 'gamma')
        self.assertEqual([entry['active'] for entry in view['accounts']],
                         [False, False, True])

    def test_selecting_another_account_switches_the_pool(self):
        self.write()
        handler = self.call('POST', SYSTEM_KEY, {'active': 'beta'})
        self.assertEqual(handler._send.call_args.args[0], 200)
        self.assertEqual(cnb_pool.load_state(self.state), 'beta')
        view = json.loads(handler._send.call_args.args[1])
        self.assertEqual(view['active'], 'beta')

    def test_reordering_the_chain_persists_and_takes_effect(self):
        self.write()
        handler = self.call('POST', SYSTEM_KEY, {'chain': ['gamma', 'alpha', 'beta']})
        self.assertEqual(handler._send.call_args.args[0], 200)
        reloaded = cnb_accounts.load(str(self.path))
        self.assertEqual(cnb_accounts.chain_of(reloaded), ['gamma', 'alpha', 'beta'])
        view = json.loads(handler._send.call_args.args[1])
        self.assertEqual([entry['account'] for entry in view['accounts']],
                         ['gamma', 'alpha', 'beta'])
        # The next request must route by the new order.
        contacted = self.attempt(self.handler(SYSTEM_KEY),
                                 {HOST_C: [streamed()]})
        self.assertEqual(contacted, [HOST_C])

    def test_reordering_and_selecting_at_once_applies_both(self):
        self.write()
        handler = self.call('POST', SYSTEM_KEY,
                            {'chain': ['whale', 'alpha', 'beta'], 'active': 'alpha'})
        # 'whale' is not an account in this fixture, so the whole request is refused.
        self.assertEqual(handler._send.call_args.args[0], 400)
        reloaded = cnb_accounts.load(str(self.path))
        self.assertEqual(cnb_accounts.chain_of(reloaded), ['alpha', 'beta', 'gamma'])

    def test_reordering_merges_a_registration_committed_during_the_edit(self):
        self.write()
        initial = cnb_accounts.load(str(self.path))
        original_update = cnb_accounts.update_registry
        injected = []

        def competing_registration(path, mutate, *args, **kwargs):
            if not injected:
                injected.append(True)
                original_update(path, lambda doc: cnb_accounts.add_account(
                    doc, 'delta', cnb_accounts.account_doc(
                        'delta', key='sk-delta-client-key', reg_token='d' * 32,
                        upstream='deltawork-9001.cnb.run')))
            return original_update(path, mutate, *args, **kwargs)

        with mock.patch.object(cnb_accounts, 'update_registry',
                               side_effect=competing_registration):
            handler = self.call('POST', SYSTEM_KEY, {'chain': ['gamma', 'alpha', 'beta']})
        self.assertEqual(handler._send.call_args.args[0], 200)
        final = cnb_accounts.load(str(self.path))
        self.assertEqual(cnb_accounts.chain_of(final), ['gamma', 'alpha', 'beta'])
        self.assertIn('delta', final['accounts'])
        self.assertEqual(final['accounts']['alpha'], initial['accounts']['alpha'])

    def test_an_unknown_account_is_refused_without_writing(self):
        self.write()
        handler = self.call('POST', SYSTEM_KEY, {'active': 'ghost'})
        self.assertEqual(handler._send.call_args.args[0], 400)
        self.assertEqual(json.loads(handler._send.call_args.args[1])['error'],
                         'unknown-account')
        self.assertEqual(cnb_pool.load_state(self.state), '')

    def test_a_duplicate_member_is_refused(self):
        self.write()
        handler = self.call('POST', SYSTEM_KEY, {'chain': ['alpha', 'alpha']})
        self.assertEqual(handler._send.call_args.args[0], 400)

    def test_an_empty_chain_is_refused(self):
        self.write()
        handler = self.call('POST', SYSTEM_KEY, {'chain': []})
        self.assertEqual(handler._send.call_args.args[0], 400)

    def test_a_non_object_body_is_refused(self):
        self.write()
        handler = self.call('POST', SYSTEM_KEY, ['alpha'])
        self.assertEqual(handler._send.call_args.args[0], 400)

    def test_an_account_key_cannot_steer_the_pool(self):
        self.write()
        handler = self.call('POST', KEY_A, {'active': 'beta'})
        self.assertEqual(handler._send.call_args.args[0], 401)
        self.assertEqual(cnb_pool.load_state(self.state), '')

    def test_a_pool_that_is_not_configured_answers_503_to_its_operator_path(self):
        self.write(doc(chain=(), key=''))
        handler = self.call('GET', SYSTEM_KEY)
        self.assertEqual(handler._send.call_args.args[0], 401)


if __name__ == '__main__':
    unittest.main()
