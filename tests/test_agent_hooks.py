"""PreToolUse guard decisions, project-only hook installation and captured prompt references."""
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import install_agent_hooks as installer

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load('pretooluse_guard', ROOT / 'templates/hooks/pretooluse_guard.py')


class GuardTests(unittest.TestCase):
    def decide(self, command, branch='feature/x', ci_base=None):
        with patch.object(guard, '_current_branch', return_value=branch), patch.object(guard, '_readiness', return_value=None):
            return guard.check(command, '.', ci_base)

    def test_denies_default_branch_force_and_bypass(self):
        for command in ('git push origin main', 'git push origin HEAD:refs/heads/main', 'cd repo && git push',
                        'git push -f origin feature/x', 'git push origin +feature/x', 'git push --force-with-lease',
                        'git commit --no-verify -m x', 'gh pr merge 12 --squash', 'git -C other push origin master',
                        'gh api -X DELETE repos/o/r/branches/main/protection', 'git --git-dir=.git push origin main',
                        '(git push origin main)', 'bash -c "git push origin main"', 'git push --all origin',
                        'bash -c "cd r && git push origin main"', 'echo $(git push origin main)',
                        'sleep 1 & git push origin main', 'echo "$(git push origin "main")"',
                        'echo "$(git push origin $\'main\')"', 'bash -c \'echo "$( git push origin HEAD:"main" )"\'',
                        'echo "$(bash -c "git push \\"--force\\" origin feature/x")"',
                        'echo "`git push origin \\"main\\"`"', 'powershell -Command \'git push `\n origin main\''):
            with self.subTest(command=command):
                decision = self.decide(command, branch='main' if command == 'cd repo && git push' else 'feature/x')
                self.assertEqual(decision[0] if decision else None, 'deny')

    def test_allows_feature_pushes_and_ordinary_commands(self):
        for command in ('git push origin feature/x', 'git push -u origin HEAD', 'git status', 'gh pr view 3',
                        'python -m unittest', 'echo "git push origin main is blocked"',
                        'gh pr create --body "Docs: never run \\`git push --force\\`"',
                        "git commit -m 'explain `gh pr merge` and git push origin main; then stop'",
                        'git commit -m "notes: a && b; c | d"'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def test_ci_base_runs_ci_check_before_push_and_pr(self):
        with patch.object(guard, '_ci', return_value=('deny', 'ci failed')) as ci:
            self.assertEqual(self.decide('gh pr create --fill', ci_base='origin/main'), ('deny', 'ci failed'))
            self.assertEqual(self.decide('git push origin feature/x', ci_base='origin/main'), ('deny', 'ci failed'))
            self.assertIsNone(self.decide('git status', ci_base='origin/main'))
        self.assertEqual(ci.call_count, 2)
        with patch.object(guard, '_ci', return_value=None) as ci:
            self.assertIsNone(self.decide('pwsh -Command "git push origin feature/x"', ci_base='origin/main'))
        self.assertEqual(ci.call_count, 1)
        with patch.object(guard, '_ci', return_value=('warn', 'owner review')):
            decision = self.decide("pwsh -Command 'git pu`sh origin feature/x'; git push origin main", ci_base='origin/main')
        self.assertEqual(decision[0], 'deny')

    def test_only_fail_findings_deny_and_review_items_are_reported(self):
        def run(findings, stdout=None):
            body = stdout if stdout is not None else json.dumps({'status': 'FAIL', 'findings': findings}).encode()
            done = subprocess.CompletedProcess([], 2, stdout=body, stderr=b'')
            with patch.object(guard.subprocess, 'run', return_value=done):
                return guard._ci('.', 'origin/main', None)
        review = {'level': 'REVIEW', 'check': 'protected_paths', 'message': 'owner review', 'paths': ['AGENTS.md']}
        fail = {'level': 'FAIL', 'check': 'test_skip_added', 'message': 'skip added', 'paths': ['tests/t.py']}
        self.assertEqual(run([review])[0], 'warn')
        self.assertEqual(run([review, fail])[0], 'deny')
        self.assertIsNone(run([{'level': 'INFO', 'check': 'x', 'message': 'm', 'paths': []}]))
        self.assertEqual(run(None, stdout=b'{"status": "BLOCKED", "error": "bad ref"}')[0], 'deny')
        self.assertEqual(run(None, stdout='\u043e'.encode('cp1251'))[0], 'deny')
        with patch.object(guard.subprocess, 'run', side_effect=subprocess.TimeoutExpired('ase', 180)):
            self.assertEqual(guard._ci('.', 'origin/main', None)[0], 'deny')

    def test_powershell_commands_use_powershell_escaping(self):
        def decide(command, branch='feature/x'):
            with patch.object(guard, '_current_branch', return_value=branch), patch.object(guard, '_readiness', return_value=None):
                return guard.check(command, '.', powershell=True)
        for command in ('git push `\n  origin main', 'git push `\n  --force origin feature/x',
                        'git push `\r\n  origin main', 'Write-Output "$(git push origin "main")"',
                        'cd D:\\repo\\; git push origin main', 'cd "D:\\repo\\"; git push origin main',
                        'bash -c "git push origin main"', 'Write-Output $(git push origin main)',
                        'git push origin HEAD:"main"'):
            with self.subTest(command=command):
                self.assertEqual((decide(command) or ('none',))[0], 'deny')
        self.assertIsNone(decide('gh pr create --body "never run `git push --force` here"'))
        self.assertEqual(decide('git push `\n  origin', branch='main')[0], 'deny')
        self.assertIsNone(decide('git push origin feature/x'))

    def test_hook_protocol_emits_deny_json(self):
        def stdin(value):
            # A cp1252 text layer must not matter: the hook decodes the raw bytes as UTF-8.
            return io.TextIOWrapper(io.BytesIO(json.dumps(value, ensure_ascii=False).encode('utf-8')), encoding='cp1252')
        event = {'tool_name': 'Bash', 'tool_input': {'command': 'git push origin main  # пуш'}, 'cwd': '.'}
        out = io.StringIO()
        with patch('sys.stdin', stdin(event)), redirect_stdout(out):
            self.assertEqual(guard.main([]), 0)
        self.assertEqual(json.loads(out.getvalue())['hookSpecificOutput']['permissionDecision'], 'deny')
        out = io.StringIO()
        with patch('sys.stdin', stdin({'tool_name': 'Read', 'tool_input': {}})), redirect_stdout(out):
            guard.main([])
        self.assertEqual(out.getvalue(), '')

    def test_copilot_shell_tools_get_a_top_level_decision(self):
        def run(event):
            out = io.StringIO()
            with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(event).encode('utf-8')))), redirect_stdout(out):
                self.assertEqual(guard.main([]), 0)
            return out.getvalue()
        for tool, arguments in (('powershell', json.dumps({'command': 'git push origin main'})),
                                ('bash', {'command': 'git push --force origin feature/x'})):
            with self.subTest(tool=tool):
                output = json.loads(run({'toolName': tool, 'toolArgs': arguments, 'cwd': '.'}))
                self.assertEqual(output['permissionDecision'], 'deny')
                self.assertTrue(output['permissionDecisionReason'])
        self.assertEqual(run({'toolName': 'view', 'toolArgs': {'command': 'git push origin main'}, 'cwd': '.'}), '')
        self.assertEqual(run({'toolName': 'powershell', 'toolArgs': 'not json', 'cwd': '.'}), '')
        with patch.object(guard, 'check', return_value=('warn', 'owner review needed')):
            output = json.loads(run({'toolName': 'bash', 'toolArgs': {'command': 'git push'}, 'cwd': '.'}))
        self.assertEqual(output, {'type': 'progress', 'message': 'owner review needed'})


@unittest.skipUnless(shutil.which('git'), 'git required')
class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)

    def git_status(self):
        return subprocess.run(['git', '-C', str(self.repo), 'status', '--porcelain', '--untracked-files=all'],
                              capture_output=True, text=True, check=True).stdout

    def test_merges_into_local_settings_keeping_user_keys_and_shared_file(self):
        shared = self.repo / '.claude' / 'settings.json'
        local = self.repo / '.claude' / 'settings.local.json'
        shared.parent.mkdir()
        shared.write_bytes(b'{"permissions": {"deny": ["Bash(rm:*)"]}}\n')
        existing = {'permissions': {'allow': ['Bash(ls)']}, 'env': {'EXAMPLE_FLAG': '1'},
                    'hooks': {'PreToolUse': [{'matcher': 'Edit', 'hooks': [{'type': 'command', 'command': 'lint'}]}],
                              'Stop': [{'hooks': [{'type': 'command', 'command': 'notify'}]}]}}
        local.write_text(json.dumps(existing), encoding='utf-8')
        first = installer.install(self.repo, ci_base='origin/main')
        second = installer.install(self.repo, ci_base='origin/main')
        self.assertEqual((first['added'], second['added']),
                         (['PreToolUse', 'PreToolUse(Write|Edit|MultiEdit|NotebookEdit)', 'UserPromptSubmit', 'Stop',
                           'UserPromptSubmit (task status)'], []))
        self.assertEqual((first['warnings'], second['warnings']), ([], []))
        self.assertTrue(Path(first['settings']).samefile(local))
        self.assertEqual(shared.read_bytes(), b'{"permissions": {"deny": ["Bash(rm:*)"]}}\n')
        data = json.loads(local.read_text(encoding='utf-8'))
        self.assertEqual((data['permissions'], data['env']), (existing['permissions'], existing['env']))
        self.assertEqual(data['hooks']['Stop'][0], existing['hooks']['Stop'][0])
        self.assertEqual(len(data['hooks']['Stop']), 2)
        self.assertIn('stop_guard.py', data['hooks']['Stop'][1]['hooks'][0]['command'])
        self.assertEqual([entry['matcher'] for entry in data['hooks']['PreToolUse']],
                         ['Edit', 'Bash', 'Write|Edit|MultiEdit|NotebookEdit'])
        self.assertEqual(data['hooks']['PreToolUse'][0], existing['hooks']['PreToolUse'][0])
        self.assertIn('--ci-base', data['hooks']['PreToolUse'][1]['hooks'][0]['command'])
        self.assertIn('--framework', data['hooks']['PreToolUse'][2]['hooks'][0]['command'])
        capture = data['hooks']['UserPromptSubmit'][0]['hooks'][0]['command']
        self.assertIn('prompt_capture.py', capture)
        self.assertNotIn('&&', capture)
        status = self.git_status()
        self.assertNotIn('settings.local.json', status)
        self.assertIn('.claude/settings.json', status)

    def test_warns_about_framework_hooks_an_earlier_install_left_in_the_shared_settings(self):
        shared = self.repo / '.claude' / 'settings.json'
        shared.parent.mkdir()
        earlier = {'permissions': {'allow': ['Bash(python tools/task_status.py)']},
                   'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
                       {'type': 'command', 'timeout': 200,
                        'command': '"python" "/opt/example/templates/hooks/pretooluse_guard.py"'},
                       {'type': 'command', 'command': 'lint'}]}]}}
        shared.write_text(json.dumps(earlier), encoding='utf-8')
        before = shared.read_bytes()
        result = installer.install(self.repo)
        self.assertEqual(len(result['warnings']), 1)
        self.assertIn('.claude/settings.json', result['warnings'][0])
        self.assertIn('pretooluse_guard.py', result['warnings'][0])
        self.assertNotIn('prompt_capture.py', result['warnings'][0])
        self.assertNotIn('task_status.py', result['warnings'][0])
        self.assertEqual(shared.read_bytes(), before)
        self.assertEqual(result['added'], ['PreToolUse', 'PreToolUse(Write|Edit|MultiEdit|NotebookEdit)', 'UserPromptSubmit',
                                           'Stop', 'UserPromptSubmit (task status)'])

    def test_reinstall_keeps_the_ci_base_of_a_guard_left_in_the_shared_settings(self):
        shared = self.repo / '.claude' / 'settings.json'
        shared.parent.mkdir()
        earlier = {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
            {'type': 'command', 'command': '"python" "/opt/example/templates/hooks/pretooluse_guard.py" '
                                           '--framework "/opt/example" --ci-base "origin/trunk"'}]}]}}
        shared.write_text(json.dumps(earlier), encoding='utf-8')
        before = shared.read_bytes()
        result = installer.install(self.repo, prompts=False, readiness=False)
        data = json.loads((self.repo / '.claude' / 'settings.local.json').read_text(encoding='utf-8'))
        guards = [entry['hooks'][0]['command'] for entry in data['hooks']['PreToolUse']]
        self.assertEqual(len(guards), 2)
        self.assertTrue(all('--ci-base "origin/trunk"' in command for command in guards), guards)
        self.assertIn('pretooluse_guard.py', result['warnings'][0])
        self.assertEqual(shared.read_bytes(), before)

    def test_reinstall_prefers_the_local_guard_base_to_the_shared_one(self):
        installer.install(self.repo, ci_base='origin/main', prompts=False, readiness=False)
        shared = self.repo / '.claude' / 'settings.json'
        shared.write_text(json.dumps({'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
            {'type': 'command', 'command': '"python" "/opt/example/templates/hooks/pretooluse_guard.py" '
                                           '--ci-base "origin/trunk"'}]}]}}), encoding='utf-8')
        installer.install(self.repo, prompts=False, readiness=False)
        data = json.loads((self.repo / '.claude' / 'settings.local.json').read_text(encoding='utf-8'))
        guards = [entry['hooks'][0]['command'] for entry in data['hooks']['PreToolUse']]
        self.assertEqual(len(guards), 2)
        self.assertTrue(all('--ci-base "origin/main"' in command for command in guards), guards)

    def test_creates_local_settings_when_absent(self):
        result = installer.install(self.repo, prompts=False, readiness=False)
        local = self.repo / '.claude' / 'settings.local.json'
        self.assertEqual(result['added'], ['PreToolUse', 'PreToolUse(Write|Edit|MultiEdit|NotebookEdit)'])
        self.assertEqual(list(json.loads(local.read_text(encoding='utf-8'))['hooks']), ['PreToolUse'])
        self.assertFalse((self.repo / '.claude' / 'settings.json').exists())
        self.assertEqual(self.git_status(), '')

    def test_refuses_a_tracked_local_settings_file_without_writing(self):
        local = self.repo / '.claude' / 'settings.local.json'
        local.parent.mkdir()
        local.write_bytes(b'{}')
        subprocess.run(['git', '-C', str(self.repo), 'add', '.claude/settings.local.json'], check=True)
        with self.assertRaisesRegex(ValueError, 'already tracked'):
            installer.install(self.repo)
        self.assertEqual(local.read_bytes(), b'{}')

    def test_keeps_an_earlier_private_block(self):
        from ase.project_local import PRIVATE_BEGIN, PRIVATE_END
        exclude = self.repo / '.git' / 'info' / 'exclude'
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text('\n'.join([PRIVATE_BEGIN, '/.devframework/', PRIVATE_END]) + '\n', encoding='utf-8')
        (self.repo / '.devframework').mkdir()
        (self.repo / '.devframework' / 'config.toml').write_text('', encoding='utf-8')
        installer.install(self.repo)
        text = exclude.read_text(encoding='utf-8')
        self.assertEqual(text.count(PRIVATE_BEGIN), 1)
        self.assertIn('/.devframework/\n/.claude/settings.local.json\n' + PRIVATE_END, text)
        self.assertEqual(self.git_status(), '')

    def test_a_negating_ignore_rule_stops_before_the_settings_are_written(self):
        (self.repo / '.gitignore').write_text('!/.claude/settings.local.json\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'would show framework files'):
            installer.install(self.repo)
        self.assertFalse((self.repo / '.claude' / 'settings.local.json').exists())

    def test_runs_as_a_script(self):
        done = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts' / 'install_agent_hooks.py'),
                               '--repo', str(self.repo), '--no-prompt-capture', '--no-readiness-hooks'],
                              capture_output=True, text=True, cwd=self.repo)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)['added'], ['PreToolUse', 'PreToolUse(Write|Edit|MultiEdit|NotebookEdit)'])
        self.assertEqual(self.git_status(), '')

    def test_creates_a_missing_info_folder(self):
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        subprocess.run(['git', 'init', '-q', '--template=', str(repo)], check=True)
        self.assertFalse((repo / '.git' / 'info').exists())
        installer.install(repo, prompts=False)
        self.assertIn('/.claude/settings.local.json', (repo / '.git' / 'info' / 'exclude').read_text(encoding='utf-8'))

    def test_framework_source_gets_no_exclude_entry(self):
        exclude = self.repo / '.git' / 'info' / 'exclude'
        before = exclude.read_bytes() if exclude.exists() else None
        with patch.object(installer, 'is_framework_source', return_value=True):
            result = installer.install(self.repo)
        self.assertIsNone(result['git_exclude'])
        self.assertEqual(exclude.read_bytes() if exclude.exists() else None, before)
        self.assertTrue((self.repo / '.claude' / 'settings.local.json').is_file())

    def test_copilot_target_writes_shell_free_local_settings_once(self):
        settings = self.repo / '.github' / 'copilot' / 'settings.local.json'
        settings.parent.mkdir(parents=True)
        (self.repo / '.gitignore').write_text('.github/copilot/settings.local.json\n', encoding='utf-8')
        existing = {'model': 'kept', 'hooks': {'postToolUse': [{'type': 'command', 'bash': 'lint'}]}}
        settings.write_text(json.dumps(existing), encoding='utf-8')
        first = installer.install(self.repo, ci_base='origin/main', target='copilot')
        second = installer.install(self.repo, ci_base='origin/main', target='copilot')
        self.assertEqual((first['added'], second['added'], first['warnings']),
                         (['preToolUse', 'userPromptSubmitted'], [], []))
        data = json.loads(settings.read_text(encoding='utf-8'))
        self.assertEqual((data['model'], data['hooks']['postToolUse']), ('kept', existing['hooks']['postToolUse']))
        guard_entry = data['hooks']['preToolUse'][0]
        self.assertEqual((guard_entry['exec'], guard_entry['matcher']), (sys.executable, 'bash|powershell'))
        self.assertEqual(guard_entry['args'][0], str(installer.GUARD))
        self.assertEqual(guard_entry['args'][-2:], ['--ci-base', 'origin/main'])
        capture_entry = data['hooks']['userPromptSubmitted'][0]
        self.assertEqual(capture_entry['args'], [str(installer.CAPTURE), '--repo', str(self.repo.resolve())])
        self.assertFalse({'command', 'bash', 'powershell'} & (set(guard_entry) | set(capture_entry)))
        installer.install(self.repo)
        warning = installer.install(self.repo, target='copilot')['warnings'][0]
        self.assertIn('.claude/settings.local.json', warning)
        self.assertNotIn('.claude/settings.json', warning)
        earlier = (self.repo / '.claude' / 'settings.local.json').read_text(encoding='utf-8')
        (self.repo / '.claude' / 'settings.json').write_text(earlier, encoding='utf-8')
        self.assertIn('.claude/settings.local.json and .claude/settings.json',
                      installer.install(self.repo, target='copilot')['warnings'][0])
        (self.repo / '.gitignore').unlink()
        self.assertIn('not ignored', installer.install(self.repo, target='copilot')['warnings'][-1])

    def test_prompt_capture_script_is_silent_even_on_failure(self):
        capture = _load('prompt_capture', ROOT / 'templates/hooks/prompt_capture.py')
        out = io.StringIO()
        with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'not json'))), redirect_stdout(out):
            self.assertEqual(capture.main(['--repo', str(self.repo)]), 0)
        self.assertEqual(out.getvalue(), '')


class PromptReferenceTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.store = type('S', (), {})()
        self.store.db = sqlite3.connect(':memory:', isolation_level=None)
        self.store.db.execute('CREATE TABLE runtime_records(kind TEXT, key TEXT, revision INT, payload TEXT, updated TEXT, PRIMARY KEY(kind,key))')

    def test_each_submission_is_its_own_record_and_references_resolve(self):
        from ase import prompts
        first = prompts.capture(self.store, {'prompt': 'Да, пушь', 'session_id': 's1'})
        again = prompts.capture(self.store, {'prompt': 'Да, пушь', 'session_id': 's2'})
        self.assertNotEqual(first['id'], again['id'])
        self.assertEqual(first['sha256'], again['sha256'])
        self.assertEqual(prompts.resolve(self.store, first['id'])['text'], 'Да, пушь')
        self.assertIsNone(prompts.resolve(self.store, 'chat:free-text'))
        with self.assertRaisesRegex(ValueError, 'Unknown captured prompt'):
            prompts.resolve(self.store, 'prompt:0000000000000000')
        with self.assertRaises(ValueError):
            prompts.capture(self.store, {'prompt': '  '})
        self.assertEqual(prompts.recent(self.store)[0]['excerpt'], 'Да, пушь')
        copilot = prompts.capture(self.store, {'prompt': 'Да', 'sessionId': 'copilot-session'})
        self.assertEqual(copilot['session_id'], 'copilot-session')


if __name__ == '__main__':
    unittest.main()
