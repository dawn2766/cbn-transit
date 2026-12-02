"""Multi-account behaviour of the relay and the shared account registry.

These are the properties that make "one fixed domain, several accounts" safe:

* a key selects exactly one account, and an unknown key is refused before any
  upstream is touched;
* the forwarded credential is the client's own key, unchanged, so each workspace
  stays the last authority on its own key;
* neither account's registration can move the other account's upstream;
* a broken registry fails closed instead of falling back to some other account.

No network, no credentials: bodies are synthetic and the transport is patched.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy'
sys.path.insert(0, str(DEPLOY))

import cnb_accounts  # noqa: E402  (path insert above)

# The production updater uses POSIX flock. On Windows the offline suite opts in
# explicitly to the same write/merge path without the unavailable syscall; the
# lock protocol itself is asserted with a fake fcntl below.
if os.name == 'nt':
    os.environ['CNB_TEST_ALLOW_UNLOCKED_REGISTRY'] = '1'

RELAY_SPEC = importlib.util.spec_from_file_location('relay_accounts_under_test',
                                                   DEPLOY / 'imgsanitize.py')
relay = importlib.util.module_from_spec(RELAY_SPEC)
RELAY_SPEC.loader.exec_module(relay)

KEY_A = 'sk-account-alpha-client-key'
KEY_B = 'sk-account-beta-client-key'
TOKEN_A = 'a' * 48
TOKEN_B = 'b' * 48
HOST_A = 'alphawork-9001.cnb.run'
HOST_B = 'betawork-9001.cnb.run'


def doc(upstream_a=HOST_A, upstream_b=HOST_B):
    return {'version': 1, 'accounts': {
        'alpha': cnb_accounts.account_doc('alpha', key=KEY_A, reg_token=TOKEN_A,
                                          upstream=upstream_a, repo='org/alpha'),
        'beta': cnb_accounts.account_doc('beta', key=KEY_B, reg_token=TOKEN_B,
                                         upstream=upstream_b, repo='org/beta'),
    }}


class RegistryFileMixin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'accounts.json'

    def write(self, document):
        self.path.write_text(json.dumps(document), encoding='utf-8')
        relay._registry.update(stamp=False, doc=None, by_key={})
        self.addCleanup(lambda: relay._registry.update(stamp=False, doc=None, by_key={}))

    def relay_conf(self):
        patcher = mock.patch.dict(relay.CONF, {'accounts': str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)


class AccountRegistryTests(unittest.TestCase):
    """cnb_accounts: the file format every other component reads."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / 'accounts.json')

    def test_round_trip_keeps_only_the_key_digest(self):
        document = doc()
        cnb_accounts.dump(self.path, document)
        loaded = cnb_accounts.load(self.path)
        self.assertEqual(loaded, document)
        # A client key must never be recoverable from the registry file.
        on_disk = Path(self.path).read_text(encoding='utf-8')
        self.assertNotIn(KEY_A, on_disk)
        self.assertNotIn(KEY_B, on_disk)
        self.assertEqual(cnb_accounts.account_for_key(loaded, KEY_A), 'alpha')
        self.assertEqual(cnb_accounts.account_for_key(loaded, KEY_B), 'beta')
        self.assertIsNone(cnb_accounts.account_for_key(loaded, 'sk-not-a-key'))

    def test_file_is_written_with_owner_only_permissions(self):
        cnb_accounts.dump(self.path, doc())
        mode = Path(self.path).stat().st_mode & 0o777
        if os.name == 'nt':
            # Windows has no POSIX mode bits; real deployments are Linux. The
            # install-time chmod is the POSIX guarantee, asserted below.
            self.skipTest('POSIX permission bits are not enforced on Windows')
        self.assertEqual(mode, 0o600, oct(mode))

    def test_tokens_are_matched_constant_time_and_never_shared(self):
        loaded = doc()
        self.assertEqual(cnb_accounts.account_for_token(loaded, TOKEN_A), 'alpha')
        self.assertEqual(cnb_accounts.account_for_token(loaded, TOKEN_B), 'beta')
        self.assertIsNone(cnb_accounts.account_for_token(loaded, 'c' * 48))
        self.assertIsNone(cnb_accounts.account_for_token(loaded, ''))
        # A non-ASCII header must not raise out of the handler.
        self.assertIsNone(cnb_accounts.account_for_token(loaded, '中文'.encode('utf-8')))

    def test_two_accounts_may_not_share_a_registration_token(self):
        document = doc()
        document['accounts']['beta']['reg_token'] = TOKEN_A
        with self.assertRaises(cnb_accounts.RegistryError):
            cnb_accounts.validate(document)

    def test_an_empty_registry_is_the_valid_bootstrap_state(self):
        # install.sh seeds {"version":1,"accounts":{}}; the first put-account must
        # be able to add an account to it, and every reader fails closed meanwhile.
        cnb_accounts.validate({'version': 1, 'accounts': {}})
        cnb_accounts.dump(self.path, {'version': 1, 'accounts': {}})
        key_file = Path(self.tmp.name) / 'key'
        key_file.write_text(KEY_A, encoding='utf-8')
        cnb_accounts.main(['--path', self.path, 'put-account', '--id', 'alpha',
                           '--key-file', str(key_file), '--repo', 'org/alpha'])
        self.assertEqual(sorted(cnb_accounts.load(self.path)['accounts']), ['alpha'])

    def test_malformed_documents_are_rejected(self):
        shared_key = {'version': 1, 'accounts': {
            'alpha': cnb_accounts.account_doc('alpha', key=KEY_A, reg_token=TOKEN_A,
                                              upstream=HOST_A, repo='org/alpha'),
            'beta': cnb_accounts.account_doc('beta', key=KEY_A, reg_token=TOKEN_B,
                                             upstream=HOST_B, repo='org/beta')}}
        shared_token = {'version': 1, 'accounts': {
            'alpha': cnb_accounts.account_doc('alpha', key=KEY_A, reg_token=TOKEN_A,
                                              upstream=HOST_A, repo='org/alpha'),
            'beta': cnb_accounts.account_doc('beta', key=KEY_B, reg_token=TOKEN_A,
                                             upstream=HOST_B, repo='org/beta')}}
        cases = {
            'missing accounts': {'version': 1},
            'accounts not a dict': {'version': 1, 'accounts': []},
            'wrong version': {'version': 2, 'accounts': doc()['accounts']},
            'bad key digest': {'version': 1, 'accounts': {
                'a': dict(doc()['accounts']['alpha'], key_sha256='not-a-digest')}},
            'bad upstream': {'version': 1, 'accounts': {
                'a': dict(doc()['accounts']['alpha'], upstream='http://evil.example/x')}},
            'bad port': {'version': 1, 'accounts': {
                'a': dict(doc()['accounts']['alpha'], port=70000)}},
            'bad repo': {'version': 1, 'accounts': {
                'a': dict(doc()['accounts']['alpha'], repo='no-slash')}},
            'bad id': {'version': 1, 'accounts': {
                'Bad Id': doc()['accounts']['alpha']}},
            # One client key must select exactly one account; two accounts sharing
            # a digest left one of them unreachable through the relay's key index.
            'shared client key': shared_key,
            'shared reg token': shared_token,
        }
        for name, document in cases.items():
            with self.subTest(name=name), self.assertRaises(cnb_accounts.RegistryError):
                cnb_accounts.validate(document)

    def test_missing_or_corrupt_file_raises_instead_of_returning_empty(self):
        with self.assertRaises(cnb_accounts.RegistryError):
            cnb_accounts.load(self.path)
        Path(self.path).write_text('{not json', encoding='utf-8')
        with self.assertRaises(cnb_accounts.RegistryError):
            cnb_accounts.load(self.path)

    def test_update_registry_calls_ex_and_un_under_the_lock(self):
        calls = []
        fake = mock.Mock(LOCK_EX=2, LOCK_UN=8)
        fake.flock.side_effect = lambda fd, operation: calls.append((operation, fd))
        with mock.patch.object(cnb_accounts, 'fcntl', fake), \
                mock.patch.object(cnb_accounts, '_allow_unlocked_test_registry',
                                  side_effect=AssertionError('POSIX test bypass attempted')):
            result = cnb_accounts.update_registry(
                self.path, lambda current: cnb_accounts.add_account(
                    current, 'alpha', cnb_accounts.account_doc('alpha', key=KEY_A)))
        self.assertEqual(result['accounts']['alpha']['key_sha256'],
                         cnb_accounts.key_digest(KEY_A))
        self.assertEqual([operation for operation, _ in calls],
                         [fake.LOCK_EX, fake.LOCK_UN])
        self.assertEqual(calls[0][1], calls[1][1])

    def test_windows_test_opt_in_cannot_bypass_posix_locking(self):
        with mock.patch.object(cnb_accounts, 'fcntl', None), \
                mock.patch.object(cnb_accounts.os, 'name', 'posix'), \
                mock.patch.dict(os.environ, {'CNB_TEST_ALLOW_UNLOCKED_REGISTRY': '1'}):
            with self.assertRaises(cnb_accounts.RegistryError):
                cnb_accounts.update_registry(self.path, lambda doc: doc)

    @unittest.skipUnless(cnb_accounts.fcntl is not None,
                         'cross-process flock requires POSIX')
    def test_two_processes_merge_instead_of_losing_an_update(self):
        # Each child pauses after loading the registry. Without flock both would
        # mutate the same empty snapshot and the last writer would erase the
        # other account. With flock only the first child can reach that pause
        # until it commits; the second then loads the updated document.
        script = r'''
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import cnb_accounts
path, gate, loaded, account_id = sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5]
gate.write_text('ready')
def wait_for(path):
    deadline = time.monotonic() + 5
    while not path.exists():
        if time.monotonic() > deadline:
            raise RuntimeError('release timeout')
        time.sleep(0.01)
wait_for(Path(str(gate) + '.go'))
original_load = cnb_accounts.load
def paused_load(path):
    document = original_load(path)
    loaded.write_text('loaded')
    wait_for(Path(str(loaded) + '.go'))
    return document
cnb_accounts.load = paused_load
# update_registry must take the lock itself. Taking it around this call would
# deadlock against a second flock on a separate descriptor, even in one process.
cnb_accounts.update_registry(path, lambda doc: cnb_accounts.add_account(
    doc, account_id, cnb_accounts.account_doc(account_id, key='key-' + account_id)))
'''
        gates = [Path(self.tmp.name) / ('gate.' + account_id)
                 for account_id in ('alpha', 'beta')]
        loaded = [Path(self.tmp.name) / ('loaded.' + account_id)
                  for account_id in ('alpha', 'beta')]
        children = []
        try:
            for gate, read, account_id in zip(gates, loaded, ('alpha', 'beta')):
                children.append(subprocess.Popen(
                    [sys.executable, '-B', '-c', script, str(DEPLOY), self.path,
                     str(gate), str(read), account_id],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            deadline = time.monotonic() + 5
            while not all(path.exists() and path.read_text() == 'ready' for path in gates):
                if time.monotonic() > deadline:
                    self.fail('children did not reach the registry lock')
                time.sleep(0.01)
            for gate in gates:
                Path(str(gate) + '.go').write_text('go', encoding='utf-8')
            # Give an unlocked implementation time to pause both children after
            # their reads. The locked implementation has at most one here.
            deadline = time.monotonic() + 0.25
            while not all(path.exists() for path in loaded) and time.monotonic() < deadline:
                time.sleep(0.01)
            for read in loaded:
                Path(str(read) + '.go').write_text('go', encoding='utf-8')
            for child in children:
                out, err = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, (out + err).decode('utf-8', 'replace'))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
        stored = cnb_accounts.load(self.path)['accounts']
        self.assertEqual(sorted(stored), ['alpha', 'beta'])

    def test_put_account_preserves_fields_not_being_changed(self):
        key_file = Path(self.tmp.name) / 'key'
        key_file.write_text(KEY_A, encoding='utf-8')
        cnb_accounts.main(['--path', self.path, 'put-account', '--id', 'alpha',
                           '--key-file', str(key_file), '--reg-token', 'r' * 32,
                           '--repo', 'org/alpha', '--port', '9001'])
        first = cnb_accounts.load(self.path)['accounts']['alpha']
        token_file = Path(self.tmp.name) / 'cnb'
        token_file.write_text('t' * 32, encoding='utf-8')
        # A second run that only sets the CNB token must not drop the key digest.
        cnb_accounts.main(['--path', self.path, 'put-account', '--id', 'alpha',
                           '--cnb-token-file', str(token_file)])
        second = cnb_accounts.load(self.path)['accounts']['alpha']
        self.assertEqual(second['key_sha256'], first['key_sha256'])
        self.assertEqual(second['repo'], 'org/alpha')
        self.assertEqual(second['cnb_token'], 't' * 32)


class RelayRoutingTests(RegistryFileMixin):
    """The relay decides the account from the key, before reading the body."""

    def setUp(self):
        super().setUp()
        self.relay_conf()

    def handler(self, key, path='/v1/chat/completions', body=b'{}', command='POST'):
        handler = relay.Handler.__new__(relay.Handler)
        handler.path = path
        handler.command = command
        headers = {'Content-Length': str(len(body)), 'Content-Type': 'application/json'}
        if key is not None:
            headers['Authorization'] = 'Bearer ' + key
        handler.headers = headers
        handler.rfile = mock.Mock()
        handler.rfile.read.return_value = body
        handler._send = mock.Mock()
        return handler

    def test_each_key_routes_to_its_own_account_workspace(self):
        self.write(doc())
        opened = []
        with mock.patch.object(relay, 'open_upstream',
                               side_effect=lambda url, *a, **kw: opened.append(url)
                               or mock.Mock(status=200)):
            for key, host in ((KEY_A, HOST_A), (KEY_B, HOST_B)):
                with self.subTest(key=key):
                    handler = self.handler(key)
                    with mock.patch.object(relay.Handler, '_handle_response') as handled:
                        handler._post_completions()
                    handled.assert_called_once()
                    self.assertEqual(handled.call_args.args[1], 'https://' + host)
        self.assertEqual(len(opened), 2)
        self.assertTrue(opened[0].startswith('https://' + HOST_A))
        self.assertTrue(opened[1].startswith('https://' + HOST_B))

    def test_unknown_key_is_refused_before_the_body_is_read(self):
        self.write(doc())
        handler = self.handler('sk-not-registered')
        with mock.patch.object(relay, 'open_upstream') as opening:
            handler._post_completions()
        self.assertEqual(handler._send.call_args.args[0], 401)
        self.assertEqual(handler.rfile.read.call_count, 0)
        opening.assert_not_called()
        # The refusal is indistinguishable from the workspace's own answer.
        payload = json.loads(handler._send.call_args.args[1])
        self.assertEqual(payload['error']['message'], 'invalid api key')

    def test_account_without_a_registered_workspace_is_retryable_not_unauthorized(self):
        self.write(doc(upstream_a=''))
        handler = self.handler(KEY_A)
        handler._post_completions()
        self.assertEqual(handler._send.call_args.args[0], 503)
        self.assertEqual(handler._send.call_args.args[3]['Retry-After'], '10')
        self.assertEqual(json.loads(handler._send.call_args.args[1])['error']['type'],
                         'upstream_unavailable')

    def test_forwarded_credential_is_the_clients_own_key(self):
        # Each workspace is the last authority on its own key, so the relay must
        # forward the caller's key unchanged rather than substituting one.
        self.write(doc())
        captured = {}

        def capture(url, body, headers, method='POST'):
            captured['headers'] = headers
            return mock.Mock(status=200)

        handler = self.handler(KEY_B, path='/v1/models', command='GET')
        with mock.patch.object(relay, 'open_upstream', side_effect=capture), \
                mock.patch.object(relay.Handler, '_handle_response', return_value=None):
            handler._forward('GET')
        self.assertEqual(captured['headers']['Authorization'], 'Bearer ' + KEY_B)

    def test_anthropic_x_api_key_selects_the_account_too(self):
        self.write(doc())
        handler = self.handler(None, path='/v1/models', command='GET')
        handler.headers['x-api-key'] = KEY_A
        with mock.patch.object(relay, 'open_upstream', return_value=mock.Mock(status=200)) as opening, \
                mock.patch.object(relay.Handler, '_handle_response', return_value=None):
            handler._forward('GET')
        self.assertEqual(opening.call_args.args[0], 'https://' + HOST_A + '/v1/models')

    def test_anthropic_messages_posts_are_forwarded_not_rejected(self):
        # The workspace proxy owns the Anthropic protocol; the relay's only job is
        # to pick the right workspace. A 404 here would break every Anthropic
        # client as soon as the relay started handling all paths.
        self.write(doc())
        body = json.dumps({'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}]}).encode()
        captured = {}

        def capture(url, payload, headers, method='POST'):
            captured.update(url=url, payload=payload, headers=headers, method=method)
            return mock.Mock(status=200)

        for path in ('/v1/messages', '/v1/messages/count_tokens'):
            with self.subTest(path=path):
                captured.clear()
                handler = self.handler(KEY_B, path=path, body=body)
                with mock.patch.object(relay, 'open_upstream', side_effect=capture), \
                        mock.patch.object(relay.Handler, '_handle_response', return_value=None):
                    handler.do_POST()
                self.assertEqual(captured['method'], 'POST')
                self.assertEqual(captured['url'], 'https://' + HOST_B + path)
                self.assertEqual(captured['payload'], body)
                self.assertEqual(captured['headers']['Authorization'], 'Bearer ' + KEY_B)

    def test_forwarding_still_requires_a_registered_key(self):
        self.write(doc())
        handler = self.handler('sk-not-registered', path='/v1/messages',
                               body=b'{"model":"m"}')
        with mock.patch.object(relay, 'open_upstream') as opening:
            handler.do_POST()
        self.assertEqual(handler._send.call_args.args[0], 401)
        opening.assert_not_called()

    def test_route_keeps_one_snapshot_during_hot_replacement(self):
        self.write(doc())
        old_doc = cnb_accounts.load(str(self.path))
        replaced = threading.Event()
        original_load = cnb_accounts.load

        def replacing_load(path):
            document = original_load(path)
            # A second writer commits after the first loader has read its file,
            # before the old resolve_route implementation re-entered its lock.
            self.path.write_text(json.dumps({'version': 1, 'accounts': {}}),
                                 encoding='utf-8')
            replaced.set()
            return document

        with mock.patch.object(cnb_accounts, 'load', side_effect=replacing_load):
            routed = relay.resolve_route(KEY_A)
        self.assertTrue(replaced.is_set())
        self.assertIs(routed[0], 'account')
        self.assertEqual(routed[1], 'alpha')
        self.assertEqual(routed[2], old_doc['accounts']['alpha'])
        # A fresh decision sees the replacement and fails closed.
        self.assertIsNone(relay.resolve_route(KEY_A))

    def test_broken_registry_fails_closed(self):
        # A corrupt file must never fall back to "some other account": with no
        # routing table, no key is known and nothing is forwarded.
        self.path.write_text('{"version": 1, "accounts": "broken"}', encoding='utf-8')
        relay._registry.update(stamp=False, doc=None, by_key={})
        handler = self.handler(KEY_A)
        with mock.patch.object(relay, 'open_upstream') as opening:
            handler._post_completions()
        self.assertEqual(handler._send.call_args.args[0], 401)
        opening.assert_not_called()

    def test_unregistered_key_cannot_reach_an_account_that_was_just_added(self):
        self.write(doc())
        # Simulate a hot reload: the new account is not in the cached snapshot.
        relay._registry.update(stamp=False, doc=None, by_key={})
        self.path.write_text(json.dumps({'version': 1, 'accounts': {
            'gamma': cnb_accounts.account_doc('gamma', key='sk-gamma-key-value',
                                              reg_token='g' * 32,
                                              upstream='gamma-9001.cnb.run')}}),
            encoding='utf-8')
        handler = self.handler('sk-gamma-key-value')
        with mock.patch.object(relay, 'open_upstream', return_value=mock.Mock(status=200)) as opening, \
                mock.patch.object(relay.Handler, '_handle_response', return_value=None):
            handler._post_completions()
        # The key is stored only as a digest, so the reload must have re-read it.
        self.assertEqual(opening.call_args.args[0], 'https://gamma-9001.cnb.run/v1/chat/completions')
        # ...and a key that was never registered still fails.
        handler = self.handler(KEY_A)
        handler._post_completions()
        self.assertEqual(handler._send.call_args.args[0], 401)


class RegistrationIsolationTests(RegistryFileMixin):
    """One account's registration may only ever move that account's upstream."""

    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location('register_accounts_under_test',
                                                     DEPLOY / 'cnb-register.py')
        self.reg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.reg)
        patcher = mock.patch.dict(self.reg.CONF, {'accounts': str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_registration_touches_only_the_owning_account(self):
        self.write(doc())
        before = json.loads(self.path.read_text(encoding='utf-8'))
        with mock.patch.object(self.reg, 'candidate_healthy', return_value=True):
            self.reg.register(TOKEN_A, 'newalpha', 9001)
        after = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(after['accounts']['alpha']['upstream'], 'newalpha-9001.cnb.run')
        self.assertEqual(after['accounts']['beta'], before['accounts']['beta'])

    def test_an_unknown_token_can_move_nothing(self):
        self.write(doc())
        before = self.path.read_text(encoding='utf-8')
        with mock.patch.object(self.reg, 'candidate_healthy', return_value=True):
            self.assertIsNone(self.reg.register('c' * 48, 'anything', 9001))
        self.assertEqual(self.path.read_text(encoding='utf-8'), before)


if __name__ == '__main__':
    unittest.main()
