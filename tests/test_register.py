"""Offline regressions for the multi-account registration service.

No env credentials and no real nginx are used: the health probe and the CNB API
are replaced by fakes, and the registry lives in a temporary directory.
"""
import importlib.util
import io
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from http.server import HTTPServer

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'deploy'
sys.path.insert(0, str(DEPLOY))

SPEC = importlib.util.spec_from_file_location('register_under_test', DEPLOY / 'cnb-register.py')
reg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reg)

import cnb_accounts  # noqa: E402  (path insert above)

KEY_ONE = 'sk-primary-client-key'
KEY_TWO = 'sk-second-client-key'
TOKEN_ONE = 'a' * 48
TOKEN_TWO = 'b' * 48


def registry_doc(upstream_one='', upstream_two=''):
    return {'version': 1, 'accounts': {
        'primary': cnb_accounts.account_doc('primary', key=KEY_ONE, reg_token=TOKEN_ONE,
                                            upstream=upstream_one, repo='org/one'),
        'second': cnb_accounts.account_doc('second', key=KEY_TWO, reg_token=TOKEN_TWO,
                                           upstream=upstream_two, repo='org/two'),
    }}


class RegistryMixin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'accounts.json'
        self.path.write_text(json.dumps(registry_doc()), encoding='utf-8')
        patcher = patch.dict(reg.CONF, {'accounts': str(self.path)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def healthy(self, value):
        patcher = patch.object(reg, 'candidate_healthy', return_value=value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stored(self, account_id):
        return json.loads(self.path.read_text(encoding='utf-8'))['accounts'][account_id]


class RegisterTests(RegistryMixin):
    def test_each_token_switches_only_its_own_account(self):
        self.healthy(True)
        status, result = reg.register(TOKEN_ONE, 'one', 9001)
        self.assertEqual(status, 200)
        self.assertEqual(result['account'], 'primary')
        self.assertTrue(result['switched'])
        # The other account is untouched: one workspace must never adopt another's key.
        self.assertEqual(self.stored('second')['upstream'], '')
        self.assertEqual(self.stored('primary')['upstream'], 'one-9001.cnb.run')

    def test_unknown_token_is_refused_without_writing(self):
        self.healthy(True)
        before = self.path.read_text(encoding='utf-8')
        self.assertIsNone(reg.register('c' * 48, 'one', 9001))
        self.assertEqual(self.path.read_text(encoding='utf-8'), before)

    def test_unhealthy_candidate_never_replaces_a_working_upstream(self):
        self.path.write_text(json.dumps(registry_doc(upstream_one='old-9001.cnb.run')),
                             encoding='utf-8')
        self.healthy(False)
        status, result = reg.register(TOKEN_ONE, 'new', 9001)
        self.assertEqual(status, 503)
        self.assertFalse(result['ok'])
        self.assertEqual(self.stored('primary')['upstream'], 'old-9001.cnb.run')

    def test_identical_registration_is_cheap_and_reports_no_switch(self):
        self.path.write_text(json.dumps(registry_doc(upstream_one='same-9001.cnb.run')),
                             encoding='utf-8')
        self.healthy(True)
        status, result = reg.register(TOKEN_ONE, 'same', 9001)
        self.assertEqual(status, 200)
        self.assertFalse(result['switched'])
        self.assertEqual(self.stored('primary')['upstream'], 'same-9001.cnb.run')

    def test_registration_keeps_the_accounts_other_settings(self):
        self.healthy(True)
        reg.register(TOKEN_TWO, 'two', 9001)
        entry = self.stored('second')
        self.assertEqual(entry['repo'], 'org/two')
        self.assertEqual(entry['reg_token'], TOKEN_TWO)
        self.assertEqual(entry['key_sha256'], cnb_accounts.key_digest(KEY_TWO))


class CandidateHealthTests(unittest.TestCase):
    def check(self, status, body):
        response = io.BytesIO(body)
        response.status = status
        with patch.object(reg._health_opener, 'open', return_value=response) as opened:
            result = reg.candidate_healthy('synthetic-9001.cnb.run')
        self.assertEqual(opened.call_args.args[0], 'https://synthetic-9001.cnb.run/health')
        return result

    def test_requires_http_200_and_json_status(self):
        self.assertTrue(self.check(200, b'{"status": "ok"}'))
        self.assertFalse(self.check(503, b'{"status":"ok"}'))
        self.assertFalse(self.check(200, b'HTML status ok'))
        self.assertFalse(self.check(200, b'[]'))
        self.assertFalse(self.check(200, b'{"status":"down"}'))


class SeedPrimaryTests(RegistryMixin):
    """Adopting a pre-multi-account deployment must never erase other accounts."""

    def seed_files(self, tmpdir):
        env_file = Path(tmpdir) / 'register.env'
        key_file = Path(tmpdir) / 'client-key'
        env_file.write_text('REG_TOKEN=%s\n' % ('c' * 48), encoding='utf-8')
        key_file.write_text('sk-adopted-client-key\n', encoding='utf-8')
        patcher = patch.dict(reg.CONF, {'env_file': str(env_file),
                                        'seed_key_file': str(key_file)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unreadable_registry_is_never_treated_as_empty(self):
        # The file exists but a hand-edit broke it. Reading it as "no accounts"
        # and writing the adopted account back would delete every other account.
        broken = '{ not valid json'
        self.path.write_text(broken, encoding='utf-8')
        with tempfile.TemporaryDirectory() as tmpdir:
            self.seed_files(tmpdir)
            reg.seed_primary()
        self.assertEqual(self.path.read_text(encoding='utf-8'), broken)

    def test_invalid_entry_does_not_let_seeding_overwrite_the_registry(self):
        document = registry_doc()
        document['accounts']['second']['port'] = 70000  # out of range => unreadable
        original = json.dumps(document)
        self.path.write_text(original, encoding='utf-8')
        with tempfile.TemporaryDirectory() as tmpdir:
            self.seed_files(tmpdir)
            reg.seed_primary()
        self.assertEqual(self.path.read_text(encoding='utf-8'), original)

    def test_missing_registry_still_adopts_primary(self):
        self.path.unlink()
        with tempfile.TemporaryDirectory() as tmpdir:
            self.seed_files(tmpdir)
            reg.seed_primary()
        stored = json.loads(self.path.read_text(encoding='utf-8'))['accounts']
        self.assertEqual(sorted(stored), ['primary'])
        self.assertEqual(stored['primary']['reg_token'], 'c' * 48)

    def test_register_reports_unusable_registry_instead_of_writing(self):
        broken = '{ not valid json'
        self.path.write_text(broken, encoding='utf-8')
        self.healthy(True)
        status, result = reg.register(TOKEN_ONE, 'one', 9001)
        self.assertEqual(status, 503)
        self.assertFalse(result['ok'])
        self.assertEqual(self.path.read_text(encoding='utf-8'), broken)


class AuthorizationTests(RegistryMixin):
    """X-Reg-Token must resolve to an account and never raise out of the handler."""

    def account_for(self, token):
        doc = cnb_accounts.load(str(self.path))
        return cnb_accounts.account_for_token(doc, token)

    def test_matching_token_resolves_and_wrong_token_does_not(self):
        self.assertEqual(self.account_for(TOKEN_ONE), 'primary')
        self.assertEqual(self.account_for(TOKEN_TWO), 'second')
        self.assertIsNone(self.account_for('c' * 48))
        self.assertIsNone(self.account_for(''))

    def test_non_ascii_header_is_rejected_instead_of_raising(self):
        # Compare bytes: hmac.compare_digest raises TypeError on a non-ASCII str,
        # so a crafted header must be digested rather than passed as text.
        self.assertIsNone(self.account_for('中文'.encode('utf-8')))


class RequestTimeoutTests(RegistryMixin):
    def test_incomplete_authenticated_body_releases_single_threaded_server(self):
        with patch.dict(reg.CONF, {'read_timeout': 0.1}), \
                patch.object(reg, 'read_registry', return_value=registry_doc()), \
                patch.object(reg, 'register', return_value=(200, {'ok': True})):
            server = HTTPServer(('127.0.0.1', 0), reg.H)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with socket.create_connection(server.server_address, timeout=2) as client:
                    client.sendall(b'POST /register HTTP/1.0\r\nX-Reg-Token: '
                                   + TOKEN_ONE.encode('ascii')
                                   + b'\r\nContent-Length: 100\r\n\r\n{')
                    self.assertIn(b' 408 ', client.recv(4096))
                with socket.create_connection(server.server_address, timeout=2) as client:
                    client.sendall(b'GET / HTTP/1.0\r\nX-Reg-Token: '
                                   + TOKEN_ONE.encode('ascii') + b'\r\n\r\n')
                    self.assertIn(b' 200 ', client.recv(4096))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
