"""Execute watchdog functions with fake HTTP/API/sleep helpers; never contact CNB.

The controller is multi-account: one registry describes every account, and each
account gets its own failure counters so one account's outage cannot mask
another's. These regressions pin the safety properties that stop the controller
from destroying a healthy workspace.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy' / 'cnb-ai-watchdog.sh'
SOURCE = SCRIPT.read_text(encoding='utf-8')


def find_bash():
    override = os.environ.get('DEPLOY_TEST_BASH')
    if override:
        return override
    if sys.platform == 'win32':
        # System32/bash.exe is a WSL launcher, not the local shell these
        # subprocess tests need. Prefer Git for Windows even when WSL is first.
        roots = []
        git = shutil.which('git')
        if git:
            roots.append(Path(git).resolve().parent.parent)
        for variable in ('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            value = os.environ.get(variable)
            if value:
                roots.append(Path(value) / ('Programs/Git' if variable == 'LOCALAPPDATA' else 'Git'))
        for root in roots:
            for relative in ('bin/bash.exe', 'usr/bin/bash.exe'):
                candidate = root / relative
                if candidate.is_file():
                    return str(candidate)
        bash = shutil.which('bash')
        if bash and Path(bash).parent.name.lower() not in ('system32', 'sysnative'):
            return bash
        return None
    return shutil.which('bash')


BASH = find_bash()


def function(name, next_marker):
    return SOURCE[SOURCE.index(name + '() {'):SOURCE.index(next_marker, SOURCE.index(name + '() {'))]


@unittest.skipUnless(BASH, 'Bash is required for deployment shell regressions')
class WatchdogTests(unittest.TestCase):
    def bash(self, code):
        env = dict(os.environ, AUDIT_PYTHON=Path(sys.executable).as_posix())
        result = subprocess.run([BASH, '-c', 'set -uo pipefail\n' + code],
                                text=True, encoding='utf-8', errors='replace',
                                capture_output=True, timeout=20, env=env)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def fake_death(self, fresh='old-sn'):
        """Drive fake_death() alone with a fake CNB API.

        The direct-health pre-check now lives in recover_account(), which owns
        the per-account health verdict; fake_death() itself only ever stops an sn
        that workspace/list still reports as running.
        """
        return self.bash('''
LAST_FAKEDEATH_FILE=/dev/null
FAIL_FILE=/dev/null
FAKEDEATH_COOLDOWN=1800
FAKEDEATH_STOP_WAIT=0
API=https://synthetic.invalid
date() { printf '100000\\n'; }
cat() { printf '0\\n'; }
sleep() { :; }
log() { printf '%s\\n' "$*"; }
list_running_info() { LIST_INFO="''' + fresh + ''' synthetic"; }
api_call() { printf 'API %s %s %s\\n' "$2" "$3" "${4:-}"; API_CODE=503; API_BODY=unavailable; }
''' + function('fake_death', '# poll_recover') + '''
fake_death synthetic-token test/repo old-sn || true
''')

    def test_changed_generation_is_never_stopped(self):
        output = self.fake_death(fresh='new-sn')
        self.assertIn('running sn changed', output)
        self.assertNotIn('API POST', output)

    def test_unhealthy_unchanged_target_uses_only_expected_sn(self):
        output = self.fake_death()
        self.assertIn('API POST https://synthetic.invalid/workspace/stop {"sn":"old-sn"}', output)
        self.assertNotIn('workspace/start', output)

    def test_cooldown_skips_without_touching_the_workspace(self):
        output = self.bash('''
LAST_FAKEDEATH_FILE=/dev/null
FAKEDEATH_COOLDOWN=1800
log() { printf '%s\\n' "$*"; }
date() { printf '100000\\n'; }
cat() { printf '99990\\n'; }
api_call() { printf 'UNEXPECTED_API\\n'; }
''' + function('fake_death', '# poll_recover') + '''
fake_death synthetic-token test/repo old-sn || true
''')
        self.assertIn('cooling down', output)
        self.assertNotIn('UNEXPECTED_API', output)

    def test_locked_out_invocation_cannot_probe_or_mutate_failures(self):
        main = SOURCE[SOURCE.index('# ---------------------------------------------------------------- main ----'):]
        output = self.bash('''
LOCK=/dev/null
flock() { return 1; }
log() { printf '%s\\n' "$*"; }
probe_url() { printf 'UNEXPECTED_PROBE\\n'; return 1; }
cat() { printf 'UNEXPECTED_STATE_READ\\n'; }
''' + main)
        self.assertIn('SKIP:', output)
        self.assertNotIn('UNEXPECTED_', output)

    def test_invalid_workspace_list_cannot_trigger_no_running_start(self):
        listing = function('list_running_info', '# register_upstream')
        for body, expected in [('{}', 2), ('{"list":[]}', 1),
                               ('{"list":[{"status":"starting"}]}', 3),
                               ('{"list":[{"status":"running","sn":"one","business_id":"synthetic","create_time":"2026-01-01"}]}', 0)]:
            with self.subTest(body=body):
                output = self.bash('''
API=https://synthetic.invalid
PYTHON="$AUDIT_PYTHON"
api_call() { API_CODE=200; API_BODY='手工BODY'; }
'''.replace('手工BODY', body) + listing + '''
list_running_info synthetic-token test/repo; result=$?
printf 'RESULT=%s\\n' "$result"
''')
                self.assertIn('RESULT=%s' % expected, output)

    def test_probe_requires_http_200_and_valid_json_status(self):
        probe = function('probe_url', '# probe_relay')
        for body, code, expected in [('{"status": "ok"}', 200, 0),
                                      ('{"status":"ok"}', 503, 1),
                                      ('<html>"status":"ok"</html>', 200, 1),
                                      ('[]', 200, 1)]:
            with self.subTest(body=body, code=code):
                output = self.bash('''
PROBE_TIMEOUT=1
PYTHON="$AUDIT_PYTHON"
curl() { printf '%s\\n%s' '手工BODY' '手工CODE'; }
'''.replace('手工BODY', body).replace('手工CODE', str(code)) + probe + '''
probe_url https://synthetic.invalid; result=$?
printf 'RESULT=%s\\n' "$result"
''')
                self.assertIn('RESULT=%s' % expected, output)

    def test_relay_probe_accepts_the_bare_ok_healthz(self):
        # The relay's /healthz answers the literal body `ok`, not JSON: it must
        # still count as healthy, and only the status code decides.
        probe = function('probe_relay', '# api_call')
        for code, expected in ((200, 0), (503, 1), ('', 1)):
            with self.subTest(code=code):
                output = self.bash('''
PROBE_TIMEOUT=1
curl() { printf '%s' '手工CODE'; }
'''.replace('手工CODE', str(code)) + probe + '''
probe_relay https://synthetic.invalid/healthz; result=$?
printf 'RESULT=%s\\n' "$result"
''')
                self.assertIn('RESULT=%s' % expected, output)


@unittest.skipUnless(BASH, 'Bash is required for deployment shell regressions')
class AccountRegistryReadTests(unittest.TestCase):
    """The watchdog derives every account from the registry, never from a guess."""

    def bash(self, code):
        env = dict(os.environ, AUDIT_PYTHON=Path(sys.executable).as_posix())
        result = subprocess.run([BASH, '-c', 'set -uo pipefail\n' + code],
                                text=True, encoding='utf-8', errors='replace',
                                capture_output=True, timeout=20, env=env)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def account_lines(self, doc):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'accounts.json'
            path.write_text(json.dumps(doc), encoding='utf-8')
            return self.bash('''
ACCOUNTS=%s
PYTHON="$AUDIT_PYTHON"
''' % json.dumps(path.as_posix()) + function('account_lines', '# list_running_info') + '''
account_lines
''')

    def entry(self, **kw):
        base = {'key_sha256': 'a' * 64, 'reg_token': 'r' * 32, 'upstream': 'abc-9001.cnb.run',
                'port': 9001, 'repo': 'org/repo', 'cnb_token': 't' * 32}
        base.update(kw)
        return base

    def test_only_accounts_with_repo_and_token_are_watched(self):
        output = self.account_lines({'version': 1, 'accounts': {
            'watched': self.entry(),
            'no-repo': self.entry(repo=''),
            'no-token': self.entry(cnb_token=''),
        }})
        rows = [line for line in output.splitlines() if line.strip()]
        self.assertEqual(len(rows), 1, output)
        self.assertTrue(rows[0].startswith('watched\t'), output)

    def test_row_order_is_the_fields_the_watchdog_consumes(self):
        output = self.account_lines({'version': 1, 'accounts': {'primary': self.entry()}})
        fields = output.strip().split('\t')
        self.assertEqual(fields, ['primary', 'org/repo', 't' * 32, 'r' * 32, '9001',
                                  'abc-9001.cnb.run'])

    def test_unreadable_registry_fails_instead_of_reporting_nothing_to_watch(self):
        env = dict(os.environ, AUDIT_PYTHON=Path(sys.executable).as_posix())
        result = subprocess.run(
            [BASH, '-c', 'set -uo pipefail\nACCOUNTS=/nonexistent/accounts.json\n'
                         'PYTHON="$AUDIT_PYTHON"\n'
             + function('account_lines', '# list_running_info') + '\naccount_lines\n'],
            text=True, encoding='utf-8', errors='replace', capture_output=True,
            timeout=20, env=env)
        self.assertNotEqual(result.returncode, 0)


if __name__ == '__main__':
    unittest.main()
