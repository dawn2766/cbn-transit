"""Guard the relay's nginx deployment boundary; no nginx is installed or run.

Multi-account note: nginx no longer switches an upstream map (registration writes
the account registry instead), so the vhost must route *every* API path to the
relay process — that is the only place the client key can select an account.

The .cnb.yml assertions stay in cnb2dsh (they describe the workspace repo).
"""
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VHOST = REPO / 'deploy' / 'nginx' / 'sites-available' / 'ai.example.com'
CONFD = REPO / 'deploy' / 'nginx' / 'conf.d'
REGISTER = 'location = /ops/register {'
CATCH_ALL = 'location / {'
NAMED_UNAVAILABLE = 'location @upstream_unavailable {'


def strip_comments(config):
    """Drop `#` comments so only real directives are inspected."""
    return '\n'.join(line.split('#', 1)[0] for line in config.splitlines())


def balanced_block(config, header, occurrence=0):
    """Return the text inside the n-th `header { ... }` block, braces excluded."""
    start = -1
    for _ in range(occurrence + 1):
        start = config.index(header, start + 1)
    brace = config.index('{', start)
    depth = 0
    for index in range(brace, len(config)):
        if config[index] == '{':
            depth += 1
        elif config[index] == '}':
            depth -= 1
            if depth == 0:
                return config[brace + 1:index]
    raise AssertionError('unbalanced braces after %r' % header)


def error_page_source_codes(block):
    """Status codes nginx intercepts in a block (the `=NNN` target is excluded)."""
    codes = []
    for line in block.splitlines():
        stripped = line.strip()
        if not stripped.startswith('error_page '):
            continue
        for token in stripped.split()[1:]:
            if token.startswith('='):
                break
            if token.isdigit():
                codes.append(token)
    return codes


class DeploymentConfigTests(unittest.TestCase):
    def setUp(self):
        self.raw = VHOST.read_text(encoding='utf-8')
        self.config = strip_comments(self.raw)
        # The vhost has two server blocks (port 80 redirect, then the real one).
        self.server = balanced_block(self.config, 'server {', occurrence=1)

    def test_every_api_path_reaches_the_relay_process(self):
        # The relay is what maps a client key to an account, so a direct
        # proxy_pass on any API path would bypass account routing entirely.
        block = balanced_block(self.server, CATCH_ALL)
        self.assertIn('proxy_pass http://cnb_imgsanitize;', block)
        self.assertNotIn('$cnb_ai_upstream', self.config)
        self.assertNotIn('proxy_ssl_server_name', self.config)

    def test_no_nginx_upstream_map_remains(self):
        # Registration now writes /etc/cnb-ai/config/accounts.json; a leftover map file
        # would silently point every account at one workspace.
        self.assertFalse((CONFD / 'cnb-ai-upstream.conf').exists())
        self.assertIn('http://127.0.0.1:9003/register', self.config)

    def test_relay_location_disables_replay_and_buffering(self):
        block = balanced_block(self.server, CATCH_ALL)
        # One attempt only: a timed-out POST must never be re-sent upstream.
        self.assertIn('proxy_next_upstream off;', block)
        # SSE must reach the client as it is produced.
        self.assertIn('proxy_buffering off;', block)
        self.assertIn('proxy_cache off;', block)
        self.assertIn('proxy_http_version 1.1;', block)

    def test_relay_forwards_the_anthropic_key_header(self):
        # Anthropic clients authenticate with x-api-key, not Authorization; the
        # relay routes on that header too, so nginx must pass it through.
        block = balanced_block(self.server, CATCH_ALL)
        self.assertIn('proxy_set_header x-api-key $http_x_api_key;', block)
        self.assertIn('proxy_set_header Authorization $http_authorization;', block)

    def test_uploads_are_admitted_by_the_relay_not_by_nginx(self):
        # Server-level: no independent upload cap and no full-body spooling, so
        # the relay's own JSON 401/413/503 answer is what the client sees.
        self.assertIn('client_max_body_size 0;', self.server)
        self.assertIn('proxy_request_buffering off;', self.server)
        # ...and those two directives genuinely sit outside every location
        # block, otherwise they would only cover one route.
        for header in (REGISTER, CATCH_ALL, NAMED_UNAVAILABLE):
            block = balanced_block(self.server, header)
            self.assertNotIn('client_max_body_size 0;', block)
            self.assertNotIn('proxy_request_buffering off;', block)

    def test_relay_location_never_rewrites_a_busy_503(self):
        block = balanced_block(self.server, CATCH_ALL)
        # The relay and the workspace proxy answer 503 ("relay_busy" /
        # "server_busy" + Retry-After) for admission pressure and for a
        # workspace that is still registering; converting that would destroy the
        # explanation and the backoff hint.
        self.assertNotIn('503', error_page_source_codes(block),
                         'relay 503 must keep its explanation and Retry-After')
        # Transport failures still become the retryable 503.
        codes = error_page_source_codes(block)
        for code in ('502', '504'):
            self.assertIn(code, codes)
        self.assertIn('@upstream_unavailable', block)
        self.assertIn('proxy_intercept_errors on;', block)

    def test_upstream_unavailable_is_retryable_json(self):
        block = balanced_block(self.server, NAMED_UNAVAILABLE)
        self.assertIn('Retry-After', block)
        self.assertIn('upstream_unavailable', block)

    def test_registration_endpoint_is_throttled_and_small(self):
        block = balanced_block(self.server, REGISTER)
        self.assertIn('limit_req zone=cnbreg', block)
        self.assertIn('client_max_body_size 8k;', block)
        self.assertIn('proxy_pass http://127.0.0.1:9003/register;', block)

    def test_tls_and_acme_are_still_wired(self):
        self.assertIn('ssl_certificate     /etc/letsencrypt/live/ai.example.com/fullchain.pem;',
                      self.server)
        self.assertIn('/.well-known/acme-challenge/', self.config)


class InstallerInputTests(unittest.TestCase):
    """Invalid CLI coordinates are refused before installation has side effects."""

    @classmethod
    def setUpClass(cls):
        override = os.environ.get('DEPLOY_TEST_BASH')
        if override:
            cls.bash = override
            return
        if sys.platform == 'win32':
            roots = []
            git = shutil.which('git')
            if git:
                roots.append(Path(git).resolve().parent.parent)
            for variable in ('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
                value = os.environ.get(variable)
                if value:
                    roots.append(Path(value) / ('Programs/Git' if variable == 'LOCALAPPDATA' else 'Git'))
            candidates = [root / relative for root in roots
                          for relative in ('bin/bash.exe', 'usr/bin/bash.exe')]
            cls.bash = next((str(candidate) for candidate in candidates if candidate.is_file()), None)
            if cls.bash is None:
                candidate = shutil.which('bash')
                if candidate and Path(candidate).parent.name.lower() not in ('system32', 'sysnative'):
                    cls.bash = candidate
        else:
            cls.bash = shutil.which('bash')
        if cls.bash is None:
            raise unittest.SkipTest('bash is required to exercise installer argument validation')

    def run_installer(self, *args):
        return subprocess.run(
            [self.bash, str(REPO / 'install.sh'), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(os.environ), timeout=10, check=False,
        )

    def test_invalid_domains_are_rejected(self):
        for domain in ('../evil', 'ai.example.com/path', 'ai example.com',
                       'ai..example.com', 'ai.example.com.', '-ai.example.com',
                       'ai.example.com;', '-bad.example', 'bad-.example',
                       'a' * 64 + '.example', 'a' * 250 + '.com'):
            with self.subTest(domain=domain):
                result = self.run_installer('--domain', domain)
                stderr = result.stderr.decode('utf-8', 'replace')
                self.assertEqual(result.returncode, 2, stderr)
                self.assertIn('--domain must be a DNS hostname', stderr)
                self.assertNotIn(b'1/8 checking prerequisites', result.stdout)

    def test_invalid_ports_are_rejected(self):
        for port in ('0', '65536', '-1', '9001x', '', '999999999999999999999'):
            with self.subTest(port=port):
                result = self.run_installer('--domain', 'ai.example.com', '--port', port)
                stderr = result.stderr.decode('utf-8', 'replace')
                self.assertEqual(result.returncode, 2, stderr)
                self.assertIn('--port must be an integer in 1..65535', stderr)
                self.assertNotIn(b'1/8 checking prerequisites', result.stdout)

    def test_valid_coordinates_pass_validation(self):
        # Exercise only the validation prefix, with the root check shadowed. This
        # is independent of the host user and cannot reach installation effects.
        for domain, port in (('ai.example.com', '9002'),
                             ('127.0.0.1', '1'),
                             ('a-b.example', '65535')):
            with self.subTest(domain=domain, port=port):
                script = (REPO / 'install.sh').read_text(encoding='utf-8')
                script = script[:script.index('say "1/8 checking prerequisites"')]
                script = '\nid() { echo 0; }\n' + script
                result = subprocess.run(
                    [self.bash, '-c', script + '\necho VALIDATION_OK\n',
                     'install-probe', '--domain', domain, '--port', port, '--yes'],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=10, check=False,
                )
                stderr = result.stderr.decode('utf-8', 'replace')
                self.assertEqual(result.returncode, 0, stderr)
                self.assertIn(b'VALIDATION_OK', result.stdout)
                self.assertNotIn('--domain must be', stderr)
                self.assertNotIn('--port must be', stderr)


class BootstrapScriptTests(unittest.TestCase):
    """The account replay script must carry no deployment data of its own.

    An organization name in this file would be published with the repository, so
    each account's repository is read from its own secret file instead; a
    hard-coded table would also be wrong for anyone else's install.
    """

    def setUp(self):
        self.source = (REPO / 'deploy' / 'bootstrap-accounts.sh').read_text(encoding='utf-8')

    def test_each_account_repository_comes_from_its_secret_file(self):
        self.assertIn('/root/.cnb/repo.$id', self.source)
        self.assertIn('--repo "$repo"', self.source)
        # No organization slug is baked in: an assignment of the form
        # `repo="org/name"` would be deployment data, not code.
        self.assertIsNone(re.search(r'^\s*repo="[^"$]*/[^"$]*"', self.source, re.MULTILINE))

    def test_the_chain_is_a_single_editable_list(self):
        self.assertRegex(self.source, r'(?m)^CHAIN="[\w ]+"$')
        # The per-account upsert loop walks exactly that list.
        self.assertIn('for id in $CHAIN; do', self.source)

    def test_replay_uses_the_active_workspace_generation_port(self):
        self.assertIn('PORT="${PROXY_PORT:-9002}"', self.source)
        self.assertIn('--port "$PORT"', self.source)
        self.assertNotIn('--port 9001', self.source)


class PoolModuleResolutionTests(unittest.TestCase):
    """The CLI and the relay must load the same `cnb_pool` module.

    `cnb_accounts.py` is installed twice: into /opt/cnb-imgre beside cnb_pool.py,
    and as /usr/local/bin/cnb_accounts.py with no siblings. Python puts the
    running script's directory first on sys.path, so a second cnb_pool.py dropped
    beside the CLI silently shadows the installed one -- and an upgrade that
    refreshed only /opt/cnb-imgre then makes every pool verb read the old module.
    That happened in the field: `show-pool` raised AttributeError on state_epoch
    exactly when it was being used to explain a month-boundary reset.
    """

    def setUp(self):
        self.install = (REPO / 'install.sh').read_text(encoding='utf-8')
        self.cli = (REPO / 'deploy' / 'cnb_accounts.py').read_text(encoding='utf-8')

    def test_the_installer_never_places_a_second_pool_module(self):
        copies = re.findall(r'^\s*install\b[^\n]*?cnb_pool\.py[^\n]*?(/\S+)\s*$',
                            self.install, re.MULTILINE)
        self.assertEqual(copies, ['/opt/cnb-imgre/cnb_pool.py'],
                         'cnb_pool.py must be installed in exactly one place')
        # ...and an existing stray copy beside the CLI is removed on upgrade.
        self.assertRegex(self.install, r'(?m)^rm -f /usr/local/bin/cnb_pool\.py$')

    def test_the_cli_prefers_the_installed_module_over_its_own_directory(self):
        # The lookup names the install directory explicitly instead of relying on
        # sys.path order, which the script's own directory always wins.
        self.assertIn('/opt/cnb-imgre', self.cli)
        self.assertIn('CNB_POOL_HOME', self.cli)

    def test_a_version_mismatch_is_reported_not_raised_later(self):
        # Every cursor function the verbs call is checked once, up front, so a
        # half-upgraded install names the problem instead of failing mid-report.
        for name in ('current_month', 'load_state', 'save_state', 'state_epoch'):
            self.assertIn("'%s'" % name, self.cli)


if __name__ == '__main__':
    unittest.main()
