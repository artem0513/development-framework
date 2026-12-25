"""Deterministic CI merge checks against a real temporary Git repository."""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import sys
import subprocess
import tempfile
import tracemalloc
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ase import ci_check
from ase.__main__ import main


def working_bash():
    """Git for Windows bash first, then PATH bash; each must actually run a script."""
    candidates = []
    git = shutil.which('git')
    if git and os.name == 'nt':
        candidates.append(Path(git).resolve().parents[1] / 'bin' / 'bash.exe')
    if shutil.which('bash'):
        candidates.append(Path(shutil.which('bash')))
    for bash in candidates:
        try:
            done = subprocess.run([str(bash), '-c', 'echo ok'], capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0 and done.stdout.strip() == b'ok':
            return str(bash)
    return None


@unittest.skipUnless(shutil.which('git'), 'git required')
class CiCheckTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'ci@example.invalid')
        self.git('config', 'user.name', 'ci')
        self.write('app.py', 'def add(a, b):\n    return a + b\n')
        self.write('tests/test_app.py', 'import unittest\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(1, 1)\n        self.assertTrue(True)\n')
        self.write('tests/test_other.py', 'def test_x():\n    assert True\n')
        self.write('shared/jobs.py', 'JOBS = []\n')
        self.write('.devframework/protected-paths.txt', 'shared/\n')
        self.commit('base')
        self.git('checkout', '-q', '-b', 'feature')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True).stdout.decode()

    def write(self, rel, content):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8', newline='\n')

    def commit(self, message):
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message)

    def checks(self, result):
        return {row['check']: row for row in result['findings']}

    def test_clean_change_with_test_passes(self):
        self.write('app.py', 'def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n')
        self.write('tests/test_app.py', (self.repo / 'tests/test_app.py').read_text() + '    def test_sub(self):\n        self.assertEqual(0, 0)\n')
        self.commit('feature')
        result = ci_check.run(self.repo, 'main')
        self.assertEqual(result['status'], 'PASS', result)

    def test_deleted_tests_and_added_skips_fail(self):
        (self.repo / 'tests/test_other.py').unlink()
        self.write('tests/test_app.py', 'import unittest\nclass T(unittest.TestCase):\n    @unittest.skip("flaky")\n    def test_add(self):\n        self.assertEqual(1, 1)\n        self.assertTrue(True)\n')
        self.commit('tamper')
        result = ci_check.run(self.repo, 'main')
        found = self.checks(result)
        self.assertEqual(result['status'], 'FAIL')
        self.assertEqual(found['test_deleted']['paths'], ['tests/test_other.py'])
        self.assertEqual(found['test_deleted']['level'], 'REVIEW')
        self.assertEqual(found['test_skip_added']['level'], 'REVIEW')
        overridden = self.checks(ci_check.run(self.repo, 'main', allow_test_skip=True, allow_test_removal=True))
        self.assertEqual((overridden['test_skip_added']['level'], overridden['test_deleted']['level']), ('INFO', 'INFO'))
        self.assertEqual(self.checks(ci_check.run(self.repo, 'main', allow_test_removal=True))['test_deleted']['level'], 'INFO')
        self.assertEqual(found['test_skip_added']['paths'], ['tests/test_app.py'])

    def test_moved_tests_are_not_deleted_and_skiptest_is_a_skip(self):
        (self.repo / 'tests/unit').mkdir()
        self.git('mv', 'tests/test_other.py', 'tests/unit/test_other.py')
        self.write('tests/test_app.py', (self.repo / 'tests/test_app.py').read_text()
                   + '    def test_later(self):\n        self.skipTest("later")\n')
        self.commit('move')
        found = self.checks(ci_check.run(self.repo, 'main'))
        self.assertNotIn('test_deleted', found)
        self.assertEqual(found['test_skip_added']['paths'], ['tests/test_app.py'])

    def test_moved_test_keeps_its_existing_skips_but_lost_assertions_count(self):
        self.write('tests/test_skipped.py', 'import unittest\nclass S(unittest.TestCase):\n    def test_a(self):\n'
                   '        self.skipTest("platform")\n        self.assertTrue(1)\n        self.assertTrue(2)\n'
                   '        self.assertTrue(3)\n        self.assertTrue(4)\n')
        self.commit('skipped test on base')
        self.git('branch', '-f', 'main', 'HEAD')
        (self.repo / 'tests/unit').mkdir()
        self.git('mv', 'tests/test_skipped.py', 'tests/unit/test_skipped.py')
        self.commit('move only')
        found = self.checks(ci_check.run(self.repo, 'main'))
        self.assertNotIn('test_skip_added', found)
        self.assertNotIn('test_deleted', found)
        moved = self.repo / 'tests/unit/test_skipped.py'
        moved.write_text(moved.read_text().replace('        self.assertTrue(4)\n', ''), encoding='utf-8', newline='\n')
        self.commit('move and weaken')
        self.assertEqual(self.checks(ci_check.run(self.repo, 'main'))['assertions_removed']['paths'], ['tests/unit/test_skipped.py'])

    def test_template_step_fails_the_job_when_ci_check_fails(self):
        bash = working_bash()
        if not bash:
            self.skipTest('a working bash is required (the WindowsApps WSL stub without a distribution does not count)')
        root = Path(__file__).resolve().parents[1]
        template = (root / 'templates/ci/ase-merge-check.yml').read_text(encoding='utf-8')
        self.assertIn('shell: bash', template)
        script = re.search(r'name: Deterministic merge checks.*?run: \|\n(.*?)\n      - name:', template, re.S).group(1)
        script = (script.replace('${{ inputs.max_lines }}', '2000').replace('${{ inputs.max_files }}', '60')
                  .replace('$GITHUB_WORKSPACE/framework', root.as_posix())
                  .replace('$GITHUB_WORKSPACE/project', self.repo.as_posix())
                  .replace('"origin/$BASE_REF"', '"$BASE_REF"')
                  .replace('python -m ase', '"' + Path(sys.executable).as_posix() + '" -m ase'))
        self.write('tests/test_other.py', 'import pytest\n@pytest.mark.skip\ndef test_x():\n    assert True\n')
        self.commit('skip')
        summary = self.repo.parent / (self.repo.name + '-summary.md')
        self.addCleanup(lambda: summary.unlink(missing_ok=True))
        env = {**os.environ, 'BASE_REF': 'main', 'ALLOW_PROTECTED': 'false', 'ALLOW_LARGE': 'false',
               'ALLOW_TEST_REMOVAL': 'false', 'ALLOW_TEST_SKIP': 'false', 'GITHUB_STEP_SUMMARY': str(summary)}
        done = subprocess.run([bash, '-e', '-c', script], env=env, capture_output=True)
        self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(b'FAIL', done.stdout)

    def test_removed_assertions_need_review(self):
        self.write('tests/test_app.py', 'import unittest\nclass T(unittest.TestCase):\n    def test_add(self):\n        pass\n')
        self.commit('weaken')
        found = self.checks(ci_check.run(self.repo, 'main'))
        self.assertEqual(found['assertions_removed']['level'], 'REVIEW')

    def test_protected_rules_come_from_base_so_branch_cannot_unprotect(self):
        self.write('.devframework/protected-paths.txt', '# nothing protected now\n')
        self.write('shared/jobs.py', 'JOBS = ["new"]\n')
        self.commit('unprotect')
        result = ci_check.run(self.repo, 'main')
        paths = self.checks(result)['protected_paths']['paths']
        self.assertIn('shared/jobs.py', paths)
        self.assertIn('.devframework/protected-paths.txt', paths)
        self.assertEqual(result['status'], 'FAIL')
        overridden = ci_check.run(self.repo, 'main', allow_protected=True)
        self.assertEqual(self.checks(overridden)['protected_paths']['level'], 'INFO')

    def test_a_key_in_any_commit_of_the_branch_fails_and_is_never_printed(self):
        github, service = 'ghp_' + 'Ab3dEf6hIj9kLm2n' + 'Op5qRs8tUv1w', 'sk-' + 'qwertyuiopasdfghjklzxcvb'
        self.write('app.py', f'def add(a, b):\n    return a + b\n\n\nTOKEN = "{service}"\n')
        self.write('logs/run.log', f'++ export TOKEN={github}\n++ TOKEN={github}\n+ curl -H {service}\n')
        self.commit('settings')
        self.write('app.py', f'def add(a, b):\n    return a + b\n\n\napi_key = {github}\n')
        self.commit('other key')
        first, second = self.git('log', '--format=%h', '--reverse', 'main..HEAD').split()
        self.write('app.py', 'def add(a, b):\n    return b + a\n')
        self.commit('without the key')
        result = ci_check.run(self.repo, 'main')
        found = self.checks(result)['keys']
        self.assertEqual((result['status'], found['level']), ('FAIL', 'FAIL'))
        self.assertEqual(found['paths'], sorted([f'app.py (commit {first})', f'app.py (commit {second})',
                                                 f'logs/run.log (commit {first})']))
        self.assert_hidden(result, github, service)
        self.assertEqual(self.checks(ci_check.run(self.repo, 'main', allow_protected=True))['keys'], found)

    def assert_hidden(self, result, *keys):
        shown = json.dumps(result) + ci_check.summary_text(result)
        for key in keys:
            self.assertNotIn(key[4:20], shown)

    def test_a_key_typed_while_merging_is_found_and_one_from_the_base_is_not(self):
        base_key, own_key = 'ghp_' + 'Ab3dEf6hIj9kLm2n' + 'Op5qRs8tUv1w', 'sk-' + 'qwertyuiopasdfghjklzxcvb'
        names = ('app.py', 'settings.json', 'site.lock')

        def commit(text, *others):
            for name in names:
                self.write(name, text + 'last = 1\n')
            for name in others:
                self.write(name, 'text\n')
            self.commit('change')
        self.write('.gitattributes', '*.json -diff\n*.lock binary\n')
        commit('x = 0\n')
        self.git('branch', '-f', 'main', 'HEAD')
        for turn, typed in enumerate(('', f'x = "{own_key}"\n')):
            self.git('checkout', '-q', 'main')
            commit(f'x = "{base_key}{turn}"\n', f'certs/base{turn}.pem')
            self.git('checkout', '-q', 'feature')
            commit(f'x = {turn + 5}\n')
            self.assertNotEqual(subprocess.run(['git', '-C', str(self.repo), 'merge', 'main'], capture_output=True).returncode, 0)
            commit(f'x = {turn + 5}\nx = "{base_key}{turn}"\n{typed}', *(['server.pem'] if typed else []))
            result = ci_check.run(self.repo, 'main')
            found = {name: row['paths'] for name, row in self.checks(result).items() if name in ('keys', 'key_files')}
            merged = self.git('log', '-1', '--format=%h').strip()
            self.assertEqual(found, {'keys': [f'{name} (commit {merged})' for name in names], 'key_files': ['server.pem']}
                             if typed else {})
            self.assert_hidden(result, base_key, own_key)

    def test_an_attribute_of_the_branch_does_not_hide_a_key(self):
        self.write('.gitattributes', '*.json -diff\n*.lock binary\n')
        self.write('settings.json', '{"k": "sk-' + 'qwertyuiopasdfghjklzxcvb"}\n')
        self.write('site.lock', '\0\nghp_' + 'Ab3dEf6hIj9kLm2n' + 'Op5qRs8tUv1w\n')
        self.commit('settings')
        commit = self.git('log', '-1', '--format=%h').strip()
        self.assertEqual(self.checks(ci_check.run(self.repo, 'main')).get('keys', {}).get('paths'),
                         [f'settings.json (commit {commit})', f'site.lock (commit {commit})'])

    def test_an_attribute_of_the_branch_hides_no_change_of_a_test_or_a_dependency(self):
        self.write('.gitattributes', '* -diff\n')
        self.write('tests/test_app.py', 'import pytest\n@pytest.mark.skip\ndef test_add():\n    pass\n')
        self.write('requirements.txt', 'helper==1.0\n')
        (self.repo / 'logo.png').write_bytes(b'\0\n\n')
        self.commit('skip')
        result = ci_check.run(self.repo, 'main')
        self.assertEqual((result['status'], result['files'], result['lines']), ('FAIL', 4, 11))
        self.assertLessEqual({'test_skip_added', 'assertions_removed'}, set(self.checks(result)))
        self.assertEqual(result['dependency_lines'], [{'manifest': 'requirements.txt', 'line': 'helper==1.0'}])

    def test_a_file_the_base_marks_as_generated_does_not_fill_the_size_budget(self):
        self.write('.gitattributes', 'package-lock.json text eol=lf -diff\n')
        self.write('package-lock.json', 'version 1\n' * 3000)
        self.commit('lock file')
        self.git('branch', '-f', 'main', 'HEAD')
        self.write('package-lock.json', 'version 2\n' * 3000)
        self.write('.gitattributes', '* -diff\n')
        self.write('app.py', 'x = 2\n' * 3)
        self.commit('update')
        result = ci_check.run(self.repo, 'main')
        self.assertNotIn('diff_budget', self.checks(result))
        self.assertLess(result['lines'], 20)
        self.assertGreater(result['lines'], 4)

    def test_the_diff_settings_of_the_user_hide_no_change(self):
        self.write('tests/test_app.py', 'import pytest\n@pytest.mark.skip\ndef test_add():\n    pass\n')
        self.write('requirements.txt', 'helper==1.0\n')
        self.commit('skip')
        for name, value in (('color.ui', 'always'), ('diff.external', 'echo')):
            self.git('config', name, value)
            with self.subTest(setting=name):
                result = ci_check.run(self.repo, 'main')
                self.assertLessEqual({'test_skip_added', 'assertions_removed'}, set(self.checks(result)))
                self.assertEqual(result['dependency_lines'], [{'manifest': 'requirements.txt', 'line': 'helper==1.0'}])
            self.git('config', '--unset', name)

    def test_line_ending_attributes_make_no_unchanged_file_look_changed(self):
        self.write('.gitattributes', '* text=auto\n*.bat text eol=crlf\n')
        for name in ('run.bat', 'tool.py', 'notes.txt'):
            (self.repo / name).write_bytes(b'x = 1\r\ny = 2\r\n')
        self.commit('line endings')
        self.git('branch', '-f', 'main', 'HEAD')
        (self.repo / 'tool.py').write_bytes(b'x = 1\r\ny = 3\r\n')
        self.commit('one line')
        for turn, value in enumerate(('true', 'false', 'input'), 1):
            self.git('config', 'core.autocrlf', value)
            for name in ('run.bat', 'tool.py', 'notes.txt'):
                os.utime(self.repo / name, (turn, turn))
            with self.subTest(autocrlf=value):
                result = ci_check.run(self.repo, 'main')
                self.assertEqual((result['status'], result['files'], result['lines']), ('PASS', 1, 2))
                self.assertEqual(ci_check.comment_violations(self.repo, 'main', ('worktree',), {}), ([], []))

    def test_a_key_search_that_hangs_or_fails_could_not_run(self):
        self.write('app.py', 'TOKEN = "ghp_' + 'Ab3dEf6hIj9kLm2n' + 'Op5qRs8tUv1w"\n')
        self.commit('settings')
        real, limits = subprocess.run, []
        for script, reason in (('import time; print(1, flush=True); time.sleep(60)', 'timed out'), ('print(1); raise SystemExit(3)', 'git -c')):
            def run(command, **options):
                if '--patch' in command:
                    limits.append(options['timeout'])
                    command, options = [sys.executable, '-c', script], {**options, 'timeout': 2}
                return real(command, **options)
            with self.subTest(reason=reason), patch.object(ci_check.subprocess, 'run', run):
                result = ci_check.run(self.repo, 'main')
                self.assertEqual((result['status'], self.checks(result)['ci_check']['level']), ('FAIL', 'FAIL'))
                self.assertIn('could not run', self.checks(result)['ci_check']['message'])
                self.assertIn(reason, self.checks(result)['ci_check']['message'])
        self.assertEqual(limits, [120, 120])

    def test_the_key_search_does_not_hold_a_large_binary_file_in_memory(self):
        size = 8 * 2 ** 20
        (self.repo / 'asset.bin').write_bytes(hashlib.shake_256(b'asset').digest(size))
        self.commit('asset')
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        ci_check._keys(self.repo, 'main', 'HEAD')
        self.assertLess(tracemalloc.get_traced_memory()[1], size)

    def test_a_private_key_block_needs_the_owner(self):
        block = '-----BEGIN ' + 'PRIVATE KEY-----'
        self.write('config.json', '{"key": "' + block + '\\nMIIEvQIBADANBgkqhkiG9w0B"}\n')
        self.write('Key.java', 'String a = "' + block + '\\n" +\n    "MIIEvQIBADANBgkqhkiG9w0B\\n";\n')
        self.write('key.js', "const a = '" + block + "\\r\\n'\r\n  + 'MIIEvQIBADANBgkqhkiG9w0B';\r\n")
        self.write('guide.md', f'{block}\n...\n')
        self.write('tests/tls/server.key', f'{block}\nMIIEvQ\n')
        self.commit('keys for the tests')
        commit = self.git('log', '-1', '--format=%h').strip()
        result = ci_check.run(self.repo, 'main')
        found = self.checks(result)
        self.assertNotIn('keys', found)
        self.assertEqual((result['status'], found['key_files']['level']), ('FAIL', 'REVIEW'))
        self.assertEqual(found['key_files']['paths'], sorted(
            ['tests/tls/server.key', *(f'{name} (commit {commit})' for name in
                                       ('config.json', 'Key.java', 'key.js', 'guide.md', 'tests/tls/server.key'))]))
        allowed = ci_check.run(self.repo, 'main', allow_protected=True)
        self.assertEqual((allowed['status'], self.checks(allowed)['key_files']['level']), ('PASS', 'INFO'))

    def test_a_key_in_a_comment_a_dependency_or_a_copied_line_is_not_shown(self):
        key = 'ghp_' + 'Ab3dEf6hIj9kLm2n' + 'Op5qRs8tUv1w'
        copied = f'TOKEN = "{key}"\nclient = make_client(TOKEN)\nclient.open_session()\nrows = client.read_rows()\n'
        self.write('one.py', copied)
        self.commit('a key on the base')
        self.git('branch', '-f', 'main', 'HEAD')
        self.write('two.py', copied)
        self.write('app.py', f'def add(a, b):\n    return a + b\n# old token {key}\n')
        self.write('requirements.txt', f'helper @ git+https://{key}@git.example.invalid/helper.git\n')
        self.commit('more keys')
        result = ci_check.run(self.repo, 'main')
        self.assertLessEqual({'keys', 'no_new_comments', 'repeated_code', 'dependency_manifest_changes'}, set(self.checks(result)))
        self.assert_hidden(result, key)
        self.assertEqual(result['dependency_lines'], [{'manifest': 'requirements.txt',
                                                       'line': 'helper @ git+https://[REDACTED]@git.example.invalid/helper.git'}])

    def test_no_row_of_a_private_key_is_shown_but_its_place_a_pinned_hash_and_a_long_name_are(self):
        begin, end = ('-----' + word + ' PRIVATE KEY-----' for word in ('BEGIN', 'END'))
        rows = [base64.b64encode(hashlib.sha384(bytes([turn])).digest()).decode() for turn in range(26)]
        long_name = 'ShouldReturnNotFoundWhenTheOrderDoesNotExistAnymore'
        inline = f'"{begin}\\n{rows[0]}\\n{end}\\n"'
        copied = f'TOKEN = {inline}\nclient = make_client(TOKEN)\nclient.open_session()\nrows = client.read_rows()\n'
        self.write('one.py', copied)
        self.commit('a key on the base')
        self.git('branch', '-f', 'main', 'HEAD')
        self.write('two.py', copied)
        self.write('app.py', f'def add(a, b):\n    return a + b\n# old = {inline}\n# {long_name}\n')
        self.write('settings.js', 'const a = 1;\n' + ''.join(f'// {row}\n' for row in (begin, *rows, end)))
        self.write('package.json', f'{{\n"key": {inline}\n}}\n')
        pinned = 'helper==1.0 --hash=sha256:' + hashlib.sha256(b'helper').hexdigest()
        self.write('requirements.txt', pinned + '\n')
        self.commit('more keys')
        result = ci_check.run(self.repo, 'main')
        found, text = self.checks(result), ci_check.summary_text(result)
        self.assertLessEqual({'key_files', 'no_new_comments', 'repeated_code', 'dependency_manifest_changes'}, set(found))
        self.assert_hidden(result, *rows)
        for place in ('app.py:3: ', long_name, *(f'settings.js:{line}: ' for line in range(2, 30)), 'two.py: ', 'repeats one.py:1'):
            self.assertIn(place, text)
        self.assertIn({'manifest': 'requirements.txt', 'line': pinned}, result['dependency_lines'])

    def test_ordinary_code_and_invented_values_are_no_keys(self):
        self.write('old.txt', 'sk-' + 'qwertyuiopasdfghjklzxcvb\nlast\n')
        self.commit('a key that is already on the base')
        self.git('branch', '-f', 'main', 'HEAD')
        self.write('old.txt', 'sk-' + 'qwertyuiopasdfghjklzxcvb\nlast line\n')
        self.write('page.ts', '\n'.join((
            'send(url, { token: cancellationToken });', 'this.accessToken = response.accessToken;',
            'login({ password: this.form.value.password });', 'const css = "sk-fading-circle-container sk-chase-dot-before";',
            'const key = "sk-' + 'a' * 24 + '";', 'const other = "ghp_' + 'x' * 36 + '";', 'const id = "task-a1b2c3d4e5f6a7b8c9d0";',
            'const secret = "refreshed-fake-secret";', 'if (text.startsWith("-----BEGIN PRIVATE KEY-----")) return;',
            'if (text.startsWith("-----BEGIN PRIVATE KEY-----\\n"))')) + '\n')
        self.commit('ordinary code')
        self.assertFalse({'keys', 'key_files'} & set(self.checks(ci_check.run(self.repo, 'main'))))

    def test_a_new_key_file_needs_the_owner(self):
        self.write('certs/site.pem', 'public part\n')
        self.commit('certificate on the base')
        self.git('branch', '-f', 'main', 'HEAD')
        (self.repo / 'tls').mkdir()
        self.git('mv', 'certs/site.pem', 'tls/site.pem')
        self.write('.env.example', 'NAME=\n')
        self.commit('a moved certificate and an example')
        self.assertNotIn('key_files', self.checks(ci_check.run(self.repo, 'main')))
        self.write('.env', 'NAME=value\n')
        self.commit('settings')
        (self.repo / 'tls/server.pfx').write_bytes(b'\0binary')
        self.write('tls/id_rsa', 'text\n')
        self.commit('key files')
        self.git('rm', '-q', '.env')
        self.commit('without the settings')
        result = ci_check.run(self.repo, 'main')
        found = self.checks(result)['key_files']
        self.assertEqual((result['status'], found['level'], found['paths']), ('FAIL', 'REVIEW', ['.env', 'tls/id_rsa', 'tls/server.pfx']))
        self.assertEqual(self.checks(ci_check.run(self.repo, 'main', allow_protected=True))['key_files']['level'], 'INFO')

    def test_diff_budget_and_dependency_report(self):
        self.write('requirements.txt', 'requests==2.32.3\n')
        self.write('big.py', ''.join(f'x{i} = {i}\n' for i in range(30)))
        self.commit('big')
        result = ci_check.run(self.repo, 'main', max_lines=20)
        found = self.checks(result)
        self.assertEqual(found['diff_budget']['level'], 'REVIEW')
        self.assertEqual(result['dependency_lines'], [{'manifest': 'requirements.txt', 'line': 'requests==2.32.3'}])
        self.assertEqual(self.checks(ci_check.run(self.repo, 'main', max_lines=20, allow_large=True))['diff_budget']['level'], 'INFO')

    def test_a_subfolder_gives_the_same_findings(self):
        self.write('tests/test_other.py', 'import pytest\n@pytest.mark.skip\ndef test_x():\n    assert True\n')
        self.write('tests/test_app.py', 'import unittest\nclass T(unittest.TestCase):\n    def test_add(self):\n        pass\n')
        self.write('lib/deep/x.ts', 'export const x = 1;\n')
        self.commit('skip')
        expected = ci_check.run(self.repo, 'main')
        self.assertLessEqual({'test_skip_added', 'assertions_removed'}, set(self.checks(expected)))
        self.assertEqual(ci_check.run(self.repo / 'lib' / 'deep', 'main'), expected)

    def test_cli_exit_codes(self):
        self.write('tests/test_other.py', 'import pytest\n@pytest.mark.skip\ndef test_x():\n    assert True\n')
        self.commit('skip')
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(['--repo', str(self.repo), 'ci-check', '--base', 'main'])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())['status'], 'FAIL')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(['--repo', str(self.repo), 'ci-check', '--base', 'missing-ref']), 3)


if __name__ == '__main__':
    unittest.main()
