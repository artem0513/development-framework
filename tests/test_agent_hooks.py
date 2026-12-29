"""PreToolUse guard decisions, project-only hook installation and captured prompt references."""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from ase import hook_status
from scripts import install_agent_hooks as installer
from test_ci_check import working_bash

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load('pretooluse_guard', ROOT / 'templates/hooks/pretooluse_guard.py')


class GuardTests(unittest.TestCase):
    def decide(self, command, branch='feature/x', ci_base=None):
        with patch.object(guard, '_top', return_value='.'), \
                patch.object(guard, '_current_branch', return_value=branch), patch.object(guard, '_readiness', return_value=None):
            return guard.check(command, '.', ci_base)

    def test_denies_default_branch_force_and_bypass(self):
        for command in ('cd repo && git push', 'git push -f origin feature/x', 'git push origin +feature/x', 'git push --force-with-lease',
                        'git commit --no-verify -m x', 'gh pr merge 12 --squash',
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

    def test_the_owner_is_asked_only_about_a_plain_push_that_is_the_whole_line(self):
        for command in ('git push origin main', 'git push origin HEAD:refs/heads/main', 'git -C other push origin master',
                        'cd "my repo" && git push -u origin main', 'cd D:/repo; git push origin main', ' git push origin main 2>&1 | tail -5\n',
                        'git push origin main 2>&1 | tail -n 3', 'git push https://example.com/o/r.git main', 'git push origin main v1.2.0'):
            for powershell in (False, True):
                with self.subTest(command=command, powershell=powershell):
                    decision = guard.check(command, '.', powershell=powershell)
                    self.assertEqual(decision, ('ask', 'Pushing to the default branch needs explicit owner approval.'))
        for command in ('git push origin :main', 'git push --del origin main', 'git push origin --delet main', 'git push --no-verif origin main',
                        'git push origin +main', 'git push --force origin main', 'git push origin main --force', 'git push -uf origin main',
                        'git push origin main 2>&1 --force', 'git push origin main &>/dev/null --force', 'git push origin main 2>&1 :old',
                        'git push origin main `echo --force`', 'git push $(echo --force) origin main', 'git push $FORCE origin main',
                        'git push origin main ${FORCE:+--force}', 'OPTS="--quiet --force"; git push $OPTS origin main',
                        'set -- --force; git push "$@" origin main', 'git push --{force,quiet} origin main', 'git push origin main > a.py',
                        'git -c core.hooksPath=/dev/null push origin main', 'git --config-env=a=B push origin main',
                        'cd $(pwd) && git push origin main', 'git push origin main && gh pr merge 3', 'git push origin main; rm -r x',
                        'git push origin main | tee a.py', 'git commit -m x && git push origin main', 'bash -c "git push origin main"',
                        'A=1 git push origin main', 'git push origin main # --force', 'git push origin main\\\n --force'):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')
        for command in ("$o = '--quiet','--force'; git push $o origin main", '$o="--force"; git push origin main ${o}', 'git push @o origin main',
                        'git push origin main `\n --force', "git push ('--force') origin main"):
            with self.subTest(command=command):
                self.assertEqual((guard.check(command, '.', powershell=True) or ('none',))[0], 'deny')

    def test_programs_are_stopped_by_process_id_and_not_by_name(self):
        bash = ('taskkill /F /IM python.exe', 'cd app && taskkill //F //IM python.exe >/dev/null 2>&1; sleep 1', 'TASKKILL.EXE -im node.exe',
                'MSYS_NO_PATHCONV=1 taskkill /F /T /IM node.exe', 'taskkill /F /FI "IMAGENAME eq python.exe"', 'pkill -f "app.py 8765"',
                'NODE_ENV=test pkill -9 node', 'sudo killall node', 'cmd //c "taskkill /IM python.exe"', 'npm test; pkill node 2>/dev/null || true',
                'powershell -Command "Stop-Process -Name python"', 'powershell -Command "Get-Process python | Stop-Process"', 'bash -c "pkill node"')
        powershell = ('Stop-Process -Name python -Force', 'spps -ProcessName node', 'kill -Name node', 'taskkill /IM python.exe /F',
                      'Get-Process python | Stop-Process -Force', 'Get-Process -Name node -ErrorAction SilentlyContinue | Stop-Process')
        for shell, commands in ((False, bash), (True, powershell)):
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(guard.check(command, '.', powershell=shell), ('deny', guard.STOP_BY_NAME))
        bash = ('taskkill /F /PID 4120', 'MSYS_NO_PATHCONV=1 taskkill //PID 4120 //T //F', 'kill -9 4120', 'kill $pid', 'pkill -P 4120', 'pkill -F server.pid',
                'command -v pkill >/dev/null 2>&1 && echo yes', 'pkill --help 2>&1 | head', 'pgrep -af vite; lsof -ti:5173 | xargs kill',
                'docker ps -q --filter name=web | xargs docker kill', 'echo "never taskkill /IM python.exe"', 'git commit -m "no pkill node"',
                'tasklist /FI "IMAGENAME eq python.exe"', 'ssh host "pkill -f server"', 'kill $(cat server.pid)',
                "ssh host bash -s <<'EOF'\npkill -f old-server\nsystemctl restart app\nEOF", "docker exec -i web bash <<'EOF'\npkill node\nEOF")
        powershell = ('Stop-Process -Id 4120 -Force', 'Stop-Process 4120', 'Stop-Process -Id $p.Id -Force', 'Get-Process python', '$p | Stop-Process',
                      'Get-Process python; Stop-Process -Id 4120', 'Get-Process -Id 4120 -ErrorAction SilentlyContinue | Stop-Process',
                      'Get-Process node | Select-Object Id; $p | Stop-Process -Force', 'Stop-Service -Name spooler', 'kill 4120',
                      'Stop-Process -Id (Get-Process -Name node | Where-Object { $_.Path -like "*orders*" }).Id -Force',
                      'Get-Process node | Where-Object { $_.Id -notin $before } | Stop-Process -Force',
                      'Get-Process node | Select-Object Id\nGet-NetTCPConnection -LocalPort 5173 | ForEach-Object { Stop-Process -Id $_.OwningProcess }',
                      'Get-CimInstance Win32_Process -Filter "Name=\'node.exe\' and CommandLine like \'%orders%\'" | % { Stop-Process -Id $_.ProcessId }')
        for shell, commands in ((False, bash), (True, powershell)):
            for command in commands:
                with self.subTest(command=command):
                    self.assertIsNone(guard.check(command, '.', powershell=shell))

    def test_allows_feature_pushes_and_ordinary_commands(self):
        for command in ('git push origin feature/x', 'git push -u origin HEAD', 'git status', 'gh pr view 3',
                        'python -m unittest', 'echo "git push origin main is blocked"',
                        'gh pr create --body "Docs: never run \\`git push --force\\`"',
                        "git commit -m 'explain `gh pr merge` and git push origin main; then stop'",
                        'git commit -m "notes: a && b; c | d"'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def test_combined_short_flags_count_as_force_or_delete(self):
        for command in ('git push -uf origin feature/x', 'git push -fu origin feature/x', 'git push -ud origin feature/x'):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')
        for command in ('git push -u origin feature/x', 'git push -n origin feature/x', 'git push -o draft.fast origin feature/x',
                        'git push -uofast origin feature/x'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def test_the_short_form_of_no_verify_is_refused_for_commits_only(self):
        for command in ('git commit -n -m "x"', 'git commit -nm "x"', 'git commit -anm x', 'git commit -m x -n'):
            with self.subTest(command=command):
                self.assertIn('--no-verify', (self.decide(command) or ('none', ''))[1])
        for command in ('git commit -uno -m x', 'git commit -mnew', 'git commit -m "-n skips the hooks"', 'git commit --no-edit',
                        'git push -n origin feature/x'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))

    def test_an_apostrophe_in_a_comment_or_heredoc_does_not_hide_a_later_push(self):
        for command in ("# don't wait for CI\ngit push origin main", "ls  # it's here\ngit push origin main",
                        "cat > notes.txt <<'EOF'\nIt's ready\nEOF\ngit push origin main",
                        "cat > notes.txt <<EOF\nIt's ready\nEOF\ngit push origin main",
                        "cat > notes.txt <<-EOF\n\tIt's ready\n\tEOF\ngit push origin main",
                        "git commit -m \"$(cat <<'EOF'\nIt's ready\nEOF\n)\" && git push origin main",
                        'echo `date`#a; git push origin main', 'echo a\\ #b; git push origin main', "cat <<<'x'\ngit push origin main"):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')
        with patch.object(guard, '_current_branch', return_value='feature/x'):
            self.assertEqual(guard.check("# don't wait for CI\ngit push origin main", '.', powershell=True)[0], 'deny')

    def test_the_text_of_a_heredoc_is_not_a_command_unless_a_shell_runs_it(self):
        for command in ("gh pr create --draft --body \"$(cat <<'EOF'\nnever run `git push --force origin main`\nEOF\n)\"",
                        "git commit --allow-empty -m \"$(cat <<'EOF'\nexplain `git push origin main`\nEOF\n)\"",
                        "git commit -F - <<'EOF'\ngit push origin main\nEOF", "cat > guide.md <<'EOF'\ngit push origin main\nEOF",
                        'cat > guide.md <<EOF\ngit push origin main\nEOF'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))
        for command in ("bash <<'EOF'\ngit push origin main\nEOF", "cat <<'EOF' | /bin/sh\ngit push origin main\nEOF",
                        'cat <<EOF\n$(git push origin main)\nEOF', 'cat <<EOF\ngit push origin main'):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')

    def test_what_follows_a_substitution_belongs_to_the_same_command(self):
        message = "\"$(cat <<'EOF'\nIt's (almost) ready\nEOF\n)\""
        for command in ('git commit -m ' + message + ' --no-verify', 'git commit -m ' + message + ' -n',
                        'git commit -m "Fix $(date) now" --no-verify', 'git push origin feature/x $(echo -u) --force',
                        'git push origin "$(echo main)" && git push origin main', 'echo "$(git push origin main)"',
                        'echo "$(echo "$(git push origin main)")"', 'x=$(git push origin main)'):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')
        for command in ('git commit -m ' + message + ' -- notes.txt', 'git commit -m "never use $(echo it) --no-verify"',
                        'gh pr create --title "$(git log -1 --format=%s)" --body ' + message + ' --draft'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))
        with patch.object(guard, '_current_branch', return_value='main'):
            self.assertEqual(guard.check('git push origin $(git branch --show-current)', '.')[0], 'deny')

    def test_a_redirection_or_an_option_value_is_not_the_branch(self):
        for branch, expected in (('main', 'deny'), ('feature/x', None)):
            for command in ('git push origin 2>&1 | tail -5', 'git push origin > push.log 2>&1', 'git push origin 2>/dev/null',
                            'git push -o ci.skip origin', 'sudo git push origin', '/usr/bin/git push origin'):
                with self.subTest(command=command, branch=branch), patch.object(guard, '_current_branch', return_value=branch):
                    self.assertEqual((guard.check(command, '.') or (None,))[0], expected)

    def test_a_line_continued_after_a_separator_is_one_command(self):
        for command in ('git status --short && \\\n  git push origin main', 'git status && \\\r\n  git push --force',
                        'git push \\\n  origin \\\n  main', 'cd lib; \\\n gh pr merge 3 --squash'):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')

    def test_a_powershell_result_kept_in_a_variable_is_still_a_command(self):
        for command in ('$out = git push origin main 2>&1; $out', '$null = git push --force origin feature/x',
                        '$r = gh pr merge 3 --squash', '[void](git push origin main)', '[string]$r=git push origin main'):
            with self.subTest(command=command):
                self.assertEqual((guard.check(command, '.', powershell=True) or (None,))[0], 'deny')
        self.assertIsNone(guard.check("$text = 'git push origin main'; $text", '.', powershell=True))

    def test_a_branch_named_by_a_variable_is_the_current_one(self):
        for branch, expected in (('main', 'deny'), ('feature/x', None)):
            for command, powershell in (('BRANCH=$(git branch --show-current)\ngit push -u origin "$BRANCH"', False),
                                        ('git push origin "HEAD:${BRANCH:-x}"', False), ('git push -u origin $b', True)):
                with self.subTest(command=command, branch=branch), patch.object(guard, '_current_branch', return_value=branch), \
                        patch.object(guard, '_top', return_value='.'):
                    self.assertEqual((guard.check(command, '.', powershell=powershell) or (None,))[0], expected)
        self.assertIsNone(self.decide('git push origin "feature/$NAME"', 'main'))

    def test_a_literal_value_of_a_variable_is_what_the_command_gets(self):
        gh, git = '"C:\\Program Files\\GitHub CLI\\gh.exe"', '"C:\\Program Files\\Git\\cmd\\git.exe"'
        bash = {'BRANCH=feature/n\ngit checkout -b "$BRANCH"\ngit push -u origin "$BRANCH"': None,
                'for b in feature/a feature/b; do git push origin "$b"; done': None,
                'TAG=v1.2.0; git tag "$TAG" && git push origin "$TAG"': None, 'export B=feature/n; git push origin ${B}': None,
                'for b in feature/a main; do git push origin "$b"; done': 'deny',
                'B=feature/n; if test -f x; then B=main; fi; git push origin "$B"': 'deny',
                'export B=main; git push origin "HEAD:$B"': 'deny', 'B=`git branch --show-current`; git push origin $B': 'deny',
                'gh="/c/Program Files/GitHub CLI/gh.exe"; "$gh" pr merge 3 --squash': 'deny', '$git push origin main': 'deny'}
        powershell = {"$branch = 'feature/n'; git checkout -b $branch; git push -u origin $Branch": None,
                      '$gh = ' + gh + '\n& $gh pr merge 3 --squash': 'deny', '& $git push origin main': 'deny',
                      '$g = ' + git + '; & $g push --force origin feature/n': 'deny',
                      '$g = ' + git + '; & $g push origin feature/n': None, '$b = Get-Branch; git push origin $b': 'deny'}
        for commands, in_powershell in ((bash, False), (powershell, True)):
            for command, expected in commands.items():
                with self.subTest(command=command), patch.object(guard, '_top', return_value='.'), \
                        patch.object(guard, '_current_branch', return_value='main'):
                    self.assertEqual((guard.check(command, '.', powershell=in_powershell) or (None,))[0], expected)
        self.assertEqual(guard.check('git add -A; & $git commit -m x', '.', framework='f', powershell=True, comments=True)[0], 'deny')

    def test_text_for_a_command_is_not_read_as_commands_because_of_a_shell_name_in_the_line(self):
        text = "<<'EOF'\nDon't round `git push --force` twice\nEOF\n"
        self.assertEqual(self.decide('git add cmd go.mod && git commit -m "$(cat ' + text + ')" && git push', 'main')[0], 'deny')
        self.assertEqual(self.decide('gh pr create --draft --title "Fix bash hook" --body "$(cat ' + text + ')" && gh pr merge 3')[0],
                         'deny')
        self.assertIsNone(self.decide('gh pr create --draft --title "Fix bash hook" --body "$(cat ' + text + ')"'))
        for command in ('bash', 'ssh host bash', 'sudo -u x bash', 'cat - | sh', 'if true; then bash'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command.replace('cat - |', 'cat <<EOF |') + (' <<EOF' if '|' not in command else '')
                                             + '\ngit push origin main\nEOF\n')[0], 'deny')

    def test_a_guard_fault_stops_a_push_only(self):
        def run(command):
            event, out = {'tool_name': 'Bash', 'tool_input': {'command': command}, 'cwd': '.'}, io.StringIO()
            with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(event).encode('utf-8')))), redirect_stdout(out), \
                    patch.object(guard, 'check', side_effect=AttributeError('strip')):
                self.assertEqual(guard.main([]), 0)
            return out.getvalue()
        self.assertIn('could not read this command', json.loads(run('git push'))['hookSpecificOutput']['permissionDecisionReason'])
        self.assertEqual(run('ls'), '')

    def test_a_powershell_here_string_is_text(self):
        commands = {"git commit -m @'\nIt's ready\n'@; git push origin main": 'deny',
                    'git commit -m @"\n$(git push origin main)\n"@': 'deny', "git commit -m @'\nx\n'@ --no-verify": 'deny',
                    "git commit -m @'\nDon't run git push; git push origin main\n'@": None, "git commit -m @'\n'@": None}
        for command, expected in commands.items():
            with self.subTest(command=command):
                self.assertEqual((guard.check(command, '.', powershell=True) or (None,))[0], expected)

    def test_every_push_of_the_line_is_checked_against_the_base(self):
        with patch.object(guard, '_ci', return_value=('warn', 'look')) as ci:
            self.assertEqual(guard.check('git push origin feature/x && git push origin feature/y', '.', ci_base='origin/main'),
                             ('warn', 'look'))
            self.assertEqual(ci.call_count, 2)
            self.assertEqual(guard.check('git push origin feature/x && git push origin main', '.', ci_base='origin/main')[0], 'deny')
            self.assertEqual(guard.check('gh pr create --draft --fill && gh pr merge 1', '.', ci_base='origin/main')[0], 'deny')

    def test_a_search_for_no_verify_is_not_a_bypass(self):
        for command in ('git grep -n -- "--no-verify"', 'git grep -n -e --no-verify', 'git log -S "--no-verify" --oneline',
                        'git commit -m x -- --no-verify'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command))
        for command in ('git merge --no-verify topic', 'git push --no-verify origin feature/x', 'git ci --no-verify -m x'):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')

    def test_a_push_inside_a_shell_construction_is_seen(self):
        for command in ('if git push origin main; then echo ok; fi', 'git fetch && { git push origin main; }',
                        'for b in a; do git push origin main; done', 'time git push origin main', 'env A=1 git push origin main',
                        'timeout 60 git push origin main', 'timeout -k 5s 1m git push origin main', 'git.exe push origin main',
                        'powershell -NoProfile -Command "git push origin main"', 'powershell.exe -Command "git push origin main"',
                        'cmd /c "git push origin main"', 'cmd //c "git push origin main"'):
            with self.subTest(command=command):
                self.assertEqual((self.decide(command) or ('none',))[0], 'deny')
        for command, branch in (('git status; if ($?) { git push origin main }', 'feature/x'),
                                ('if ($LASTEXITCODE -eq 0) { git push --force origin feature/x }', 'feature/x'),
                                ('git status; if ($?) { git push origin }', 'main')):
            with self.subTest(command=command), patch.object(guard, '_current_branch', return_value=branch):
                self.assertEqual((guard.check(command, '.', powershell=True) or ('none',))[0], 'deny')
        self.assertIsNone(self.decide('if git push origin feature/x; then echo ok; fi'))

    def test_the_branch_named_by_ci_base_is_protected(self):
        with patch.object(guard, '_ci', return_value=None):
            for command, branch, expected in (('git push', 'develop', 'deny'), ('git push origin develop', 'feature/x', 'ask'),
                                              ('bash -c "git push origin develop"', 'feature/x', 'deny'),
                                              ('git push origin main', 'feature/x', 'ask')):
                with self.subTest(command=command):
                    self.assertEqual((self.decide(command, branch, 'origin/develop') or ('none',))[0], expected)
            self.assertIsNone(self.decide('git push origin feature/x', ci_base='origin/develop'))

    def test_ci_base_runs_ci_check_before_push_and_pr(self):
        with patch.object(guard, '_ci', return_value=('deny', 'ci failed')) as ci:
            self.assertEqual(self.decide('gh pr create --fill', ci_base='origin/main'), ('deny', 'ci failed'))
            self.assertEqual(self.decide('git push origin feature/x', ci_base='origin/main'), ('deny', 'ci failed'))
            self.assertEqual(self.decide('git push origin main', ci_base='origin/main'), ('deny', 'ci failed'))
            self.assertIsNone(self.decide('git status', ci_base='origin/main'))
        self.assertEqual(ci.call_count, 3)
        with patch.object(guard, '_ci', return_value=('warn', 'owner review')):
            self.assertEqual(self.decide('git push origin main', ci_base='origin/main'),
                             ('ask', 'Pushing to the default branch needs explicit owner approval.\nowner review'))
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
                        'cd D:\\repo\\; git push `\n  origin main', 'cd "D:\\repo\\"; git push origin "main"',
                        'bash -c "git push origin main"', 'Write-Output $(git push origin main)',
                        'git push origin HEAD:"main"'):
            with self.subTest(command=command):
                self.assertEqual((decide(command) or ('none',))[0], 'deny')
        self.assertIsNone(decide('gh pr create --body "never run `git push --force` here"'))
        self.assertEqual(decide('git push `\n  origin', branch='main')[0], 'deny')
        self.assertIsNone(decide('git push origin feature/x'))

    def test_hook_protocol_emits_the_decision_as_json(self):
        def stdin(value):
            # A cp1252 text layer must not matter: the hook decodes the raw bytes as UTF-8.
            return io.TextIOWrapper(io.BytesIO(json.dumps(value, ensure_ascii=False).encode('utf-8')), encoding='cp1252')
        for command, expected in (('git push origin main  # пуш', 'deny'), ('git push origin main', 'ask')):
            out = io.StringIO()
            with patch('sys.stdin', stdin({'tool_name': 'Bash', 'tool_input': {'command': command}, 'cwd': '.'})), redirect_stdout(out):
                self.assertEqual(guard.main([]), 0)
            self.assertEqual(json.loads(out.getvalue())['hookSpecificOutput']['permissionDecision'], expected)
        out = io.StringIO()
        with patch('sys.stdin', stdin({'tool_name': 'Read', 'tool_input': {}})), redirect_stdout(out):
            guard.main([])
        self.assertEqual(out.getvalue(), '')

    def test_codex_cannot_ask_so_the_push_is_denied_and_its_shell_is_the_one_of_the_system(self):
        def run(command, *flags):
            event, out = {'tool_name': 'Bash', 'tool_input': {'command': command}, 'cwd': '.', 'turn_id': 't'}, io.StringIO()
            with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(event).encode('utf-8')))), redirect_stdout(out):
                self.assertEqual(guard.main(list(flags)), 0)
            return json.loads(out.getvalue() or '{"hookSpecificOutput": {}}')['hookSpecificOutput'].get('permissionDecision')
        self.assertEqual((run('git push origin main'), run('git push origin main', '--codex')), ('ask', 'deny'))
        self.assertEqual((run('git push --no-verify origin feature/x', '--codex'), run('git push origin feature/x', '--codex')),
                         ('deny', None))
        continued = 'git status; git push `\n  origin main' if os.name == 'nt' else 'git status; git push \\\n  origin main'
        self.assertEqual(run(continued, '--codex'), 'deny')
        for command in ('git push origin main', 'git status; git push origin main'):
            event = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': command}, 'cwd': '.'}).encode('utf-8')
            with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(event))), redirect_stdout(io.StringIO()) as out:
                guard.main(['--codex'])
            self.assertIn('the owner runs it', out.getvalue())
            self.assertNotIn('is asked', out.getvalue())
        with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps({
                'tool_name': 'Bash', 'tool_input': {'command': 'git push'}, 'cwd': '.'}).encode('utf-8')))), \
                patch.object(guard, '_current_branch', return_value='main'), redirect_stdout(io.StringIO()) as out:
            guard.main(['--codex'])
        self.assertIn('write its name: git push origin <name>.', out.getvalue())

    def test_the_claude_powershell_tool_is_guarded_with_powershell_rules(self):
        def run(command):
            event, out = {'tool_name': 'PowerShell', 'tool_input': {'command': command}, 'cwd': '.'}, io.StringIO()
            with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(event).encode('utf-8')))), redirect_stdout(out):
                self.assertEqual(guard.main([]), 0)
            return out.getvalue()
        for command, expected in (('git push origin main', 'ask'), ('git push `\n  origin main', 'deny'),
                                  ('git status; if ($?) { git push origin main }', 'deny')):
            with self.subTest(command=command):
                self.assertEqual(json.loads(run(command) or '{"hookSpecificOutput": {}}')['hookSpecificOutput'].get('permissionDecision'),
                                 expected)
        self.assertEqual(run('git push origin feature/x'), '')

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
class PushFolderTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.workspace, ignore_errors=True)
        for name, branch in (('orders', 'main'), ('billing', 'feature/x')):
            subprocess.run(['git', 'init', '-q', '-b', branch, str(self.workspace / name)], check=True)

    def decide(self, command, folder='.', **options):
        decision = guard.check(command, str(self.workspace / folder), **options)
        return decision[0] if decision else None

    def test_the_branch_is_read_where_the_command_pushes(self):
        for command in ('cd orders && git push', 'git -C orders push', 'cd orders && git push -u origin HEAD', 'cd orders; git push',
                        'bash -c "cd orders && git push"'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), 'deny')
        self.assertEqual(self.decide('Set-Location orders; git push', powershell=True), 'deny')
        for command, folder in (('cd billing && git push', '.'), ('git -C billing push -u origin HEAD', '.'),
                                ('cd ../billing && git push', 'orders')):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, folder))

    def test_a_push_whose_branch_cannot_be_told_is_refused(self):
        reason = guard.check('cd missing && git push', str(self.workspace))[1]
        self.assertIn('Cannot tell which repository this push runs in', reason)
        self.assertIn('missing', reason)
        self.assertIsNone(self.decide('cd missing && git push origin feature/x'))
        for command in ('(cd ../billing && ls) && git push', 'pushd ../billing && ls && popd && git push',
                        'cd ../billing && cd - && git push', 'x=$(cd ../billing && ls) && git push'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command, 'orders'), 'deny')

    def test_the_folder_is_restored_where_the_shell_restores_it(self):
        for name in ('lib', 'tests'):
            (self.workspace / 'billing' / name).mkdir()
        for command, folder in (('(cd lib && ls) && (cd tests && ls) && git push -u origin HEAD', 'billing'),
                                ('for d in lib tests; do (cd $d && ls); done; git push', 'billing'),
                                ('cd lib && ls && cd - && git push', 'billing'), ('(cd ../orders && git pull) && git push', 'billing'),
                                ('pushd ../orders && git pull && popd && git push', 'billing'),
                                ('(cd orders && git status); (cd billing && git push)', '.')):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, folder))

    def test_a_push_from_another_folder_does_not_take_the_branch_of_the_session(self):
        for command in ('cd ../billing && git push -u origin HEAD && gh pr create --draft --title "Fix total (part 1)" --body "x"',
                        'cd ../billing && git push && gh pr create --draft --title x --body "$(cat <<\'EOF\'\nIt\'s (done)\nEOF\n)"',
                        'git -C ../billing push -u origin "$(git -C ../billing branch --show-current)"'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, 'orders'))

    def test_powershell_folder_commands_are_followed(self):
        for command, folder, expected in (
                ('Push-Location ../orders; git push; Pop-Location', 'billing', 'deny'),
                ('Set-Location -Path ../orders; git push', 'billing', 'deny'), ('sl ../orders; git push', 'billing', 'deny'),
                ('Push-Location ../orders; git pull; Pop-Location; git push', 'billing', None),
                ('Push-Location billing; git push; Pop-Location', '.', None),
                ('Set-Location -LiteralPath "billing"; git push', '.', None),
                ('Set-Location (git rev-parse --show-toplevel); git push', 'billing', None),
                ('cd (Join-Path $PWD "lib"); git push', 'billing', None),
                ('Set-Location (git rev-parse --show-toplevel); git push', 'orders', 'deny')):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command, folder, powershell=True), expected)
        self.assertEqual(self.decide('cd ../orders 2>/dev/null && git push', 'billing'), 'deny')

    def test_the_branch_of_a_folder_with_a_cyrillic_name_is_read(self):
        done = subprocess.CompletedProcess([], 0, 'C:/work/Сервис заявок\n'.encode('utf-8').decode('utf-8'), '')
        with patch.object(guard.subprocess, 'run', return_value=done) as run:
            self.assertEqual(guard._top('.'), 'C:/work/Сервис заявок')
        self.assertEqual(run.call_args.kwargs['encoding'], 'utf-8')

    def test_a_branch_switched_to_in_the_same_line_counts(self):
        for command in ('git checkout main && git merge --no-edit feature/x && git push', 'git switch main; git push origin HEAD',
                        'BASE=main; git switch "$BASE" && git pull && git merge feature/x && git push'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command, 'billing'), 'deny')
        for command in ('git checkout main && git pull && git checkout feature/x && git push',
                        'git checkout main && git pull && git checkout - && git push', 'git checkout main -- notes.txt && git push',
                        'git checkout -b feature/y main && git push -u origin HEAD'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, 'billing'))
        for command in ('git checkout -b feature/n && git push -u origin HEAD', 'git switch -c feature/n && git push',
                        'git checkout -b feature/n && git add -A && echo "$(date; ls)" && git push'):
            with self.subTest(command=command):
                self.assertIsNone(self.decide(command, 'orders'))
        for command in ('git checkout -b feature/n; git push', 'git checkout notes.txt && git push',
                        'git checkout feature/x notes.txt && git push', 'git switch -c feature/n && git switch main && git push'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command, 'orders'), 'deny')

    def test_ci_check_runs_in_the_folder_of_the_command(self):
        for command in ('cd billing && git push origin feature/x', 'git -C billing push origin feature/x',
                        'cd billing && gh pr create --draft --fill'):
            with self.subTest(command=command), patch.object(guard, '_ci', return_value=None) as ci:
                self.assertIsNone(self.decide(command, ci_base='origin/main'))
                self.assertEqual(Path(ci.call_args[0][0]).resolve(), (self.workspace / 'billing').resolve())

    @unittest.skipUnless(os.name == 'nt', 'Git Bash paths exist on Windows')
    def test_a_git_bash_path_is_the_same_folder(self):
        drive, rest = (self.workspace / 'orders').resolve().as_posix().split(':', 1)
        for command in (f'cd "/{drive.lower()}{rest}" && git push', f'git -C "/{drive.lower()}{rest}" push'):
            with self.subTest(command=command):
                self.assertIn('default branch', guard.check(command, str(self.workspace / 'billing'))[1])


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
                           'UserPromptSubmit (task status)', 'SessionStart (task status)',
                                           'SessionStart (second look)', 'UserPromptSubmit (second look)', 'Stop (second look)', 'PreToolUse(AskUserQuestion)'], []))
        self.assertEqual((first['warnings'], second['warnings']), ([], []))
        self.assertTrue(Path(first['settings']).samefile(local))
        self.assertEqual(shared.read_bytes(), b'{"permissions": {"deny": ["Bash(rm:*)"]}}\n')
        data = json.loads(local.read_text(encoding='utf-8'))
        self.assertEqual((data['permissions'], data['env']), (existing['permissions'], existing['env']))
        self.assertEqual(data['hooks']['Stop'][0], existing['hooks']['Stop'][0])
        self.assertEqual(len(data['hooks']['Stop']), 3)
        self.assertIn('stop_guard.py', data['hooks']['Stop'][1]['hooks'][0]['command'])
        self.assertEqual([entry['matcher'] for entry in data['hooks']['PreToolUse']],
                         ['Edit', 'Bash|PowerShell', 'Write|Edit|MultiEdit|NotebookEdit', 'AskUserQuestion'])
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
                                           'Stop', 'UserPromptSubmit (task status)', 'SessionStart (task status)',
                                           'SessionStart (second look)', 'UserPromptSubmit (second look)', 'Stop (second look)', 'PreToolUse(AskUserQuestion)'])

    def test_reinstall_keeps_the_ci_base_of_a_guard_left_in_the_shared_settings(self):
        shared = self.repo / '.claude' / 'settings.json'
        shared.parent.mkdir()
        earlier = {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
            {'type': 'command', 'command': '"python" "/opt/example/templates/hooks/pretooluse_guard.py" '
                                           '--framework "/opt/example" --ci-base "origin/trunk"'}]}]}}
        shared.write_text(json.dumps(earlier), encoding='utf-8')
        before = shared.read_bytes()
        result = installer.install(self.repo, prompts=False, readiness=False, second_look=False)
        data = json.loads((self.repo / '.claude' / 'settings.local.json').read_text(encoding='utf-8'))
        guards = [entry['hooks'][0]['command'] for entry in data['hooks']['PreToolUse']]
        self.assertEqual(len(guards), 2)
        self.assertTrue(all('--ci-base "origin/trunk"' in command for command in guards), guards)
        self.assertIn('pretooluse_guard.py', result['warnings'][0])
        self.assertEqual(shared.read_bytes(), before)

    def test_reinstall_prefers_the_local_guard_base_to_the_shared_one(self):
        installer.install(self.repo, ci_base='origin/main', prompts=False, readiness=False, second_look=False)
        shared = self.repo / '.claude' / 'settings.json'
        shared.write_text(json.dumps({'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
            {'type': 'command', 'command': '"python" "/opt/example/templates/hooks/pretooluse_guard.py" '
                                           '--ci-base "origin/trunk"'}]}]}}), encoding='utf-8')
        installer.install(self.repo, prompts=False, readiness=False, second_look=False)
        data = json.loads((self.repo / '.claude' / 'settings.local.json').read_text(encoding='utf-8'))
        guards = [entry['hooks'][0]['command'] for entry in data['hooks']['PreToolUse']]
        self.assertEqual(len(guards), 2)
        self.assertTrue(all('--ci-base "origin/main"' in command for command in guards), guards)

    def test_a_reinstall_widens_an_earlier_bash_entry_and_leaves_foreign_hooks_alone(self):
        settings = self.repo / '.claude' / 'settings.local.json'
        settings.parent.mkdir()
        earlier = [command.removesuffix(installer.NOT_BLOCKING) for command in (
            *installer.commands(self.repo.resolve()), *installer.readiness_commands(self.repo.resolve()))]
        guard_hook, capture, stop, status = [{'type': 'command', 'command': command, 'timeout': 400} for command in earlier]
        lint = {'type': 'command', 'command': 'lint'}
        foreign = {'matcher': 'Bash', 'hooks': [lint]}
        for shared in ([guard_hook], [guard_hook, lint]):
            with self.subTest(hooks=len(shared)):
                settings.write_text(json.dumps({'hooks': {
                    'PreToolUse': [foreign, {'matcher': 'Bash', 'hooks': shared}], 'Stop': [{'hooks': [stop]}],
                    'UserPromptSubmit': [{'hooks': [capture]}, {'hooks': [status]}]}}), encoding='utf-8')
                self.assertIn('PreToolUse', installer.install(self.repo, second_look=False)['added'])
                hooks = json.loads(settings.read_text(encoding='utf-8'))['hooks']
                rows = [(entry['matcher'], len(entry['hooks']), hook_status.command_script(hook['command']))
                        for entry in hooks['PreToolUse'] for hook in entry['hooks']]
                self.assertEqual(sorted(rows, key=str), sorted([('Bash', 1, None)] * len(shared) + [
                    ('Bash|PowerShell', 1, 'pretooluse_guard.py'),
                    ('Write|Edit|MultiEdit|NotebookEdit', 1, 'pretooluse_guard.py')], key=str))
                self.assertEqual((len(hooks['Stop']), len(hooks['UserPromptSubmit'])), (1, 2))
                self.assertEqual(installer.install(self.repo, second_look=False)['added'], [])

    def test_the_task_status_of_an_earlier_install_also_runs_at_the_start_of_a_chat(self):
        settings = self.repo / '.claude' / 'settings.local.json'
        installer.install(self.repo)
        fresh = json.loads(settings.read_text(encoding='utf-8'))
        status, look = [entry['hooks'][0] for entry in fresh['hooks']['SessionStart']]
        starts = [('startup|clear|compact|resume', [status]), ('compact|resume', [look])]
        for earlier in ([[status], [look]], [[status, look]], [[status], [look], [status]]):
            with self.subTest(entries=len(earlier)):
                fresh['hooks']['SessionStart'] = [{'matcher': 'compact|resume', 'hooks': hooks} for hooks in earlier]
                settings.write_text(json.dumps(fresh), encoding='utf-8')
                self.assertEqual(installer.install(self.repo, renew=True)['added'], ['SessionStart (task status)'])
                entries = json.loads(settings.read_text(encoding='utf-8'))['hooks']['SessionStart']
                self.assertCountEqual([(entry['matcher'], entry['hooks']) for entry in entries], starts)
                self.assertEqual(installer.install(self.repo)['added'], [])

    def test_a_copied_project_runs_its_own_hooks_and_not_those_of_the_original(self):
        installer.install(self.repo)
        copied = Path(tempfile.mkdtemp()) / 'copied'
        self.addCleanup(shutil.rmtree, copied.parent, ignore_errors=True)
        settings = copied / '.claude' / 'settings.local.json'
        for renew in (True, False):
            with self.subTest(renew=renew):
                shutil.copytree(self.repo, copied, dirs_exist_ok=True)
                installer.install(copied, renew=renew)
                commands = map(hook_status.parts, installer._hook_commands(settings))
                self.assertEqual([row[3] for row in commands if row[2] == '--repo'], [str(copied.resolve())] * 8)

    def test_the_hooks_of_a_project_below_stay_in_the_settings_of_its_workspace(self):
        below = self.repo / 'orders'
        below.mkdir()
        installer.install(below)
        (self.repo / '.claude').mkdir()
        shutil.copy(below / '.claude' / 'settings.local.json', self.repo / '.claude' / 'settings.local.json')
        installer.install(self.repo)
        commands = map(hook_status.parts, installer._hook_commands(self.repo / '.claude' / 'settings.local.json'))
        self.assertCountEqual([row[3] for row in commands if row[2] == '--repo'],
                              [str(below.resolve())] * 8 + [str(self.repo.resolve())] * 8)

    def test_a_missing_hook_script_does_not_block_and_a_denial_still_arrives(self):
        folder = self.repo / 'my \u043f\u0440\u043e\u0435\u043a\u0442' / 'templates' / 'hooks'
        folder.mkdir(parents=True)
        event = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'git push --force'}, 'cwd': '.'}).encode('utf-8')
        bash = working_bash()
        shells = [lambda command: subprocess.run(command, shell=True, input=event, capture_output=True)]
        shells += [lambda command: subprocess.run([bash, '-c', command], input=event, capture_output=True)] if bash else []
        names = {name: folder / getattr(installer, name).name for name in ('GUARD', 'CAPTURE', 'STOP_GUARD', 'TASK_STATUS')}
        shutil.copy(installer.GUARD, names['GUARD'])
        with patch.multiple(installer, **names):
            commands = [*installer.commands(self.repo), *installer.readiness_commands(self.repo)]
        for run in shells:
            done = run(commands[0])
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(json.loads(done.stdout)['hookSpecificOutput']['permissionDecision'], 'deny')
        names['GUARD'].unlink()
        for run in shells:
            for command in commands:
                with self.subTest(command=command):
                    done = run(command)
                    self.assertEqual((done.returncode, done.stdout), (1, b''))
                    self.assertIn(b'No such file', done.stderr)

    def test_codex_hooks_are_written_once_beside_the_users_own_and_stay_out_of_git(self):
        path = self.repo / '.codex' / 'hooks.json'
        path.parent.mkdir()
        own = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'lint'}]}
        path.write_text(json.dumps({'description': 'mine', 'hooks': {'PreToolUse': [own]}}), encoding='utf-8')
        first = installer.install(self.repo, target='codex', ci_base='origin/main')
        written = path.read_bytes()
        second = installer.install(self.repo, target='codex')
        self.assertEqual((first['added'], second['added']),
                         (['PreToolUse', 'UserPromptSubmit', 'Stop', 'UserPromptSubmit (task status)', 'SessionStart (task status)'], []))
        self.assertEqual((path.read_bytes(), second['warnings']), (written, []))
        self.assertIn('/hooks', first['warnings'][0])
        data = json.loads(written)
        self.assertEqual((data['description'], data['hooks']['PreToolUse'][0]), ('mine', own))
        entry = data['hooks']['PreToolUse'][1]
        self.assertEqual(entry['matcher'], 'Bash|apply_patch')
        for flag in ('--codex', '--comments', '--ci-base "origin/main"'):
            self.assertIn(flag, entry['hooks'][0]['command'])
        self.assertEqual(self.git_status(), '')
        self.assertEqual(data['hooks']['SessionStart'][0]['matcher'], 'startup|clear|compact|resume|fork')
        self.assertEqual(installer.install(self.repo, target='codex', prompts=False, readiness=False, renew=True)['absent'], [])
        path.write_text(written.decode().replace('400', '120'), encoding='utf-8')
        self.assertIn('again after an entry changed', installer.install(self.repo, target='codex', renew=True)['warnings'][0])
        self.assertEqual(path.read_bytes(), written)
        installer.install(self.repo, target='codex', ci_base='')
        self.assertNotIn(b'--ci-base', path.read_bytes())
        self.assertEqual(hook_status.report(self.repo), [
            'codex: command guard, prompt capture, completion guard, task status',
            'no prompt captured yet: hooks load when a new bot session starts in this folder', hook_status.CODEX_TRUST])
        self.assertEqual(hook_status.missing_programs(self.repo), [])
        installer.install(self.repo, target='codex', python=str(self.repo / 'removed' / 'python.exe'))
        self.assertEqual(len(json.loads(path.read_bytes())['hooks']['PreToolUse']), 2)
        self.assertEqual(hook_status.missing_programs(self.repo), [str(self.repo.resolve() / 'removed' / 'python.exe')])

    def test_entries_codex_imported_from_claude_are_replaced_by_its_own(self):
        installer.install(self.repo)
        imported = json.loads((self.repo / '.claude/settings.local.json').read_bytes())
        imported['hooks']['Stop'].append({'hooks': [{'type': 'command', 'command': 'notify'}]})
        imported['hooks']['PreToolUse'].insert(0, {'matcher': 'Bash', 'hooks': []})
        del imported['hooks']['SessionStart']
        path = self.repo / '.codex' / 'hooks.json'
        path.parent.mkdir()
        path.write_text(json.dumps(imported), encoding='utf-8')
        self.assertEqual(installer.install(self.repo, target='codex', renew=True)['absent'], ['SessionStart (task status)'])
        hooks = json.loads(path.read_bytes())['hooks']
        self.assertEqual({event: [entry.get('matcher') for entry in entries] for event, entries in hooks.items()},
                         {'PreToolUse': ['Bash', 'Bash|apply_patch'], 'UserPromptSubmit': [None, None], 'Stop': [None, None]})
        self.assertNotIn('second_look', path.read_text(encoding='utf-8'))
        self.assertIn('notify', path.read_text(encoding='utf-8'))

    def test_codex_hooks_of_a_linked_worktree_belong_to_the_main_checkout(self):
        (self.repo / 'a.txt').write_text('a')
        for args in (('config', 'user.email', 'dev@example.invalid'), ('config', 'user.name', 'dev'), ('add', '-A'), ('commit', '-q', '-m', 'a'),
                     ('worktree', 'add', '-q', str(self.repo / 'feature'))):
            subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)
        with self.assertRaisesRegex(SystemExit, 'main checkout'):
            installer.install(self.repo / 'feature', target='codex')
        self.assertFalse((self.repo / 'feature/.codex').exists())
        installer.install(self.repo, target='codex')
        self.assertEqual(hook_status.installed(self.repo / 'feature'), {})
        (self.repo / 'feature/.codex').mkdir()
        self.assertIn('codex (from the main checkout, ', hook_status.report(self.repo / 'feature')[0])
        self.assertEqual(list(hook_status.installed(self.repo / 'feature')), ['codex'])
        (self.repo / 'feature/app').mkdir()
        self.assertEqual(installer.codex_main_checkout(self.repo / 'feature/app'), self.repo.resolve() / 'app')
        self.assertIn(str(self.repo.resolve() / 'app'), installer.codex_refusal(self.repo / 'feature/app'))
        installer.install(self.repo, target='codex', python=str(self.repo / 'removed' / 'python.exe'))
        self.assertEqual(hook_status.missing_programs(self.repo / 'feature'), [str(self.repo.resolve() / 'removed' / 'python.exe')])
        from ase import doctor
        detail, = doctor.check_hooks(self.repo / 'feature', self.repo / 'state')[0]['details']
        self.assertTrue(detail.endswith('run setup_project.py --project "' + str(self.repo.resolve()) + '" --target codex --hooks'), detail)
        with patch('subprocess.run', side_effect=FileNotFoundError('git')):
            self.assertEqual(list(hook_status.installed(self.repo)), ['codex'])
            self.assertEqual(len(hook_status.missing_programs(self.repo)), 1)
        self.assertTrue(installer.codex_main_checkout(self.repo / 'feature').samefile(self.repo))
        self.assertIsNone(installer.codex_main_checkout(self.repo))
        bare = self.repo / 'bare'
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.repo), str(bare / 'shop.git')], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(bare / 'shop.git'), 'worktree', 'add', '-q', '-b', 'topic', str(bare / 'topic')], check=True, capture_output=True)
        self.assertIsNone(installer.codex_main_checkout(bare / 'topic'))
        subprocess.run(['git', 'init', '-q', str(bare)], check=True, capture_output=True)
        self.assertIsNone(installer.codex_main_checkout(bare / 'topic'))
        inside = self.repo / 'inside'
        subprocess.run(['git', 'clone', '-q', '--bare', str(self.repo), str(inside / '.git')], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(inside / '.git'), 'worktree', 'add', '-q', '-b', 'topic', str(inside / 'topic')], check=True, capture_output=True)
        with self.assertRaisesRegex(SystemExit, 'this repository has none'):
            installer.install(inside / 'topic', target='codex')

    def test_codex_hooks_use_the_project_of_the_folder_the_session_is_in(self):
        from ase.project_local import config_bytes
        from ase.prompts import recent
        from ase.store import Store
        event = json.dumps({'prompt': 'Approved', 'session_id': 's', 'hook_event_name': 'UserPromptSubmit'}).encode('utf-8')
        for name in ('main', 'feature', 'plain'):
            (self.repo / name / '.devframework').mkdir(parents=True)
            if name != 'plain':
                (self.repo / name / '.devframework/config.toml').write_bytes(config_bytes(['codex']))
                (self.repo / name / '.devframework/.gitignore').write_text('/local/\n')

        def captured(folder, *flags):
            subprocess.run([sys.executable, '-B', str(installer.CAPTURE), '--repo', str(self.repo / 'main'), *flags], input=event,
                           cwd=self.repo / folder, check=True, capture_output=True)
            counts = []
            for name in ('main', 'feature'):
                store = Store(self.repo / name)
                counts.append(len(recent(store)))
                store.close()
            return counts
        self.assertEqual(captured('feature', '--codex'), [0, 1])
        self.assertEqual(captured('feature'), [1, 1])
        self.assertEqual(captured('plain', '--codex'), [2, 1])
        (self.repo / 'plain/.devframework/config.toml').write_text('schema_version = [')
        self.assertEqual(captured('plain', '--codex'), [3, 1])

    @unittest.skipUnless(os.name == 'nt', 'PowerShell reads typographic quotes as quotes')
    def test_a_folder_with_typographic_quotes_is_refused_for_codex(self):
        folder = self.repo / 'my \u201cshop\u201d'
        folder.mkdir()
        with self.assertRaisesRegex(SystemExit, 'typographic quotes'):
            installer.install(folder, target='codex')

    def test_a_codex_hooks_file_of_the_team_is_refused_without_writing(self):
        path = self.repo / '.codex' / 'hooks.json'
        path.parent.mkdir()
        path.write_text('{"hooks": {}}', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.repo), 'add', '-A'], check=True, capture_output=True)
        with self.assertRaisesRegex(SystemExit, r'The team keeps \.codex/hooks\.json in Git'):
            installer.install(self.repo, target='codex')
        self.assertEqual(path.read_text(encoding='utf-8'), '{"hooks": {}}')

    @unittest.skipUnless(os.name == 'nt', 'Codex runs hooks through PowerShell on Windows only')
    def test_codex_hooks_run_in_powershell_the_way_codex_starts_them(self):
        def run(command):
            return subprocess.run(['powershell', '-NoProfile', '-Command', command + '\nif ($?) { exit 0 }\n'
                                   'if ($LASTEXITCODE) { exit $LASTEXITCODE }\nexit 1'], input=event, capture_output=True)
        folder = self.repo / 'my \u043f\u0440\u043e\u0435\u043a\u0442' / 'templates' / 'hooks'
        folder.mkdir(parents=True)
        event = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'git push origin main'}, 'cwd': '.',
                            'prompt': '\u0434\u0430'}, ensure_ascii=False).encode('utf-8')
        names = {name: folder / getattr(installer, name).name for name in ('GUARD', 'CAPTURE', 'STOP_GUARD', 'TASK_STATUS')}
        shutil.copy(installer.GUARD, names['GUARD'])
        with patch.multiple(installer, **names):
            hooks = installer.install(self.repo, target='codex') and json.loads(
                (self.repo / '.codex/hooks.json').read_bytes())['hooks']
        commands = {hook['command'] for entries in hooks.values() for entry in entries for hook in entry['hooks']}
        done = run(hooks['PreToolUse'][0]['hooks'][0]['command'])
        self.assertEqual((done.returncode, json.loads(done.stdout)['hookSpecificOutput']['permissionDecision']), (0, 'deny'), done.stderr)
        names['GUARD'].unlink()
        self.assertEqual(len(commands), 4)
        for command in commands:
            with self.subTest(command=command):
                done = run(command)
                self.assertEqual((done.returncode, done.stdout), (1, b''), done.stderr)

    def test_creates_local_settings_when_absent(self):
        result = installer.install(self.repo, prompts=False, readiness=False, second_look=False)
        local = self.repo / '.claude' / 'settings.local.json'
        self.assertEqual(result['added'], ['PreToolUse', 'PreToolUse(Write|Edit|MultiEdit|NotebookEdit)'])
        self.assertEqual(list(json.loads(local.read_text(encoding='utf-8'))['hooks']), ['PreToolUse'])
        self.assertFalse((self.repo / '.claude' / 'settings.json').exists())
        self.assertEqual(self.git_status(), '')

    def test_refuses_a_tracked_local_settings_file_without_writing(self):
        local = self.repo / '.claude' / 'settings.local.json'
        local.parent.mkdir()
        local.write_bytes(b'{}')
        subprocess.run(['git', '-C', str(self.repo), 'add', '-f', '.claude/settings.local.json'], check=True)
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
                               '--repo', str(self.repo), '--no-prompt-capture', '--no-readiness-hooks',
                                '--no-second-look'],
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

    def test_a_workspace_folder_without_git_gets_the_claude_hooks(self):
        workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)
        result = installer.install(workspace)
        self.assertEqual((len(result["added"]), result["git_exclude"], result["warnings"]), (10, None, []))
        self.assertTrue((workspace / '.claude' / 'settings.local.json').is_file())
        with self.assertRaisesRegex(SystemExit, 'need a Git repository'):
            installer.install(workspace, target='copilot')

    def test_warns_that_a_session_opened_in_the_workspace_above_does_not_run_them(self):
        workspace = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)
        (workspace / '.devframework').mkdir()
        (workspace / '.devframework' / 'config.toml').write_text('', encoding='utf-8')
        clone = workspace / 'orders'
        subprocess.run(['git', 'init', '-q', str(clone)], check=True)
        warning, = installer.install(clone)['warnings']
        self.assertIn('a session opened there does not run them', warning)
        self.assertIn('--repo "' + str(workspace.resolve()) + '"', warning)
        self.assertEqual(hook_status.report(workspace),
                         ['none in this folder, only in orders: they do not run in a session opened here'])
        installer.install(workspace)
        self.assertIn('claude: command guard, prompt capture, completion guard, task status, second look', hook_status.report(workspace))
        (clone / '.devframework').mkdir()
        self.assertEqual(installer.install(clone)['warnings'], [])

    def test_the_self_check_shows_whether_the_hooks_run(self):
        from ase import doctor, prompts
        from ase.store import Store
        state = self.repo.parent / (self.repo.name + '-state')
        self.addCleanup(shutil.rmtree, state, ignore_errors=True)
        self.assertEqual(doctor.check_hooks(self.repo, state), (
            {'name': 'agent hooks can run', 'status': 'PASS', 'details': []}, ['none in this folder (they are optional)']))
        installer.install(self.repo)
        check, lines = doctor.check_hooks(self.repo, state)
        self.assertEqual(check['status'], 'PASS')
        self.assertIn('no prompt captured yet', lines[-1])
        store = Store(self.repo, state)
        captured = prompts.capture(store, {'prompt': 'Approved', 'session_id': 's'})['captured']
        store.close()
        self.assertEqual(doctor.check_hooks(self.repo, state)[1][-1], 'last prompt captured ' + captured)
        installer.install(self.repo, python=str(self.repo / 'removed' / 'python.exe'), prompts=False, readiness=False, second_look=False)
        check, _ = doctor.check_hooks(self.repo, state)
        self.assertEqual(check['status'], 'FAIL')
        self.assertTrue(check['details'][0].endswith('python.exe; run install_agent_hooks.py again'), check['details'])
        installer.install(self.repo)
        installer.install(self.repo, target='codex', python=str(self.repo / 'removed' / 'python.exe'))
        self.assertTrue(doctor.check_hooks(self.repo, state)[0]['details'][0].endswith('run install_agent_hooks.py again with --target codex'))

    def test_the_self_check_reads_copilot_entries(self):
        installer.install(self.repo, target='copilot')
        self.assertEqual(hook_status.report(self.repo)[0], 'copilot: command guard, prompt capture')

    def test_the_self_check_names_the_hooks_an_older_install_lacks(self):
        installer.install(self.repo, readiness=False, second_look=False)
        self.assertEqual(hook_status.report(self.repo)[0], 'claude: command guard, prompt capture; not installed: '
                                                           'completion guard, task status, second look')
        installer.install(self.repo)
        self.assertNotIn('not installed', hook_status.report(self.repo)[0])
        path = self.repo / '.claude' / 'settings.local.json'
        settings = json.loads(path.read_text(encoding='utf-8'))
        del settings['hooks']['SessionStart']
        path.write_text(json.dumps(settings), encoding='utf-8')
        self.assertTrue(hook_status.report(self.repo)[0].endswith(
            '; not installed: task status in 1 of 2 places, second look in 1 of 4 places'), hook_status.report(self.repo)[0])
        shutil.copyfile(path, path.with_name('settings.json'))
        self.assertIn('task status in 1 of 2 places', hook_status.report(self.repo)[0])

    def test_the_self_check_finds_no_missing_program_for_copilot(self):
        installer.install(self.repo, target='copilot')
        self.assertEqual(hook_status.missing_programs(self.repo), [])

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
        installer.install(self.repo, target='copilot')
        ignored = subprocess.run(['git', '-C', str(self.repo), 'check-ignore', '-q', '.github/copilot/settings.local.json'])
        self.assertEqual(ignored.returncode, 0)

    def test_a_reinstall_replaces_its_own_entries_whose_programs_are_gone(self):
        removed = str(self.repo / 'removed' / 'python.exe')
        for target, name in (('claude', '.claude/settings.local.json'), ('copilot', '.github/copilot/settings.local.json')):
            with self.subTest(target=target):
                installer.install(self.repo, ci_base='origin/main', target=target, python=removed)
                self.assertEqual(hook_status.missing_programs(self.repo), [removed])
                installer.install(self.repo, target=target)
                text = (self.repo / name).read_text(encoding='utf-8')
                self.assertEqual(hook_status.missing_programs(self.repo), [])
                self.assertNotIn('removed', text)
                self.assertIn('origin/main', text)
                expected = {'claude': 10, 'copilot': 2}[target]
                self.assertEqual(len(hook_status.installed(self.repo)[target]), expected)
                self.assertEqual(installer.install(self.repo, target=target)['added'], [])

    def test_only_framework_entries_of_this_machine_can_fail_the_self_check(self):
        folder = self.repo / '.claude'
        folder.mkdir()
        elsewhere = str(self.repo / 'colleague' / 'templates' / 'hooks' / 'prompt_capture.py')
        (folder / 'settings.json').write_text(json.dumps({'hooks': {'UserPromptSubmit': [{'hooks': [
            {'type': 'command', 'command': 'python3 "' + elsewhere + '" --repo "x"'}]}]}}), encoding='utf-8')
        own = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': '"python3" "$CLAUDE_PROJECT_DIR/stop_guard.py"'}]}],
                         'Other': 1, 'PreToolUse': [{'hooks': 1}, 'text']}}
        (folder / 'settings.local.json').write_text(json.dumps(own), encoding='utf-8')
        self.assertEqual(hook_status.missing_programs(self.repo), [])
        self.assertEqual([script for _, script in hook_status.installed(self.repo)['claude']], [elsewhere])
        self.assertIn('runs hooks that are not on this machine', hook_status.report(self.repo)[-1])
        own['hooks'] = {'Stop': own['hooks']['Stop']}
        (folder / 'settings.local.json').write_text(json.dumps(own), encoding='utf-8')
        installer.install(self.repo)
        self.assertIn('$CLAUDE_PROJECT_DIR/stop_guard.py', (folder / 'settings.local.json').read_text(encoding='utf-8'))

    def test_prompt_capture_script_is_silent_even_on_failure(self):
        capture = _load('prompt_capture', ROOT / 'templates/hooks/prompt_capture.py')
        out = io.StringIO()
        with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(b'not json'))), redirect_stdout(out), \
                patch.dict(os.environ, {'ASE_HOME': str(self.repo / 'state')}):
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

    def test_a_command_run_by_codex_belongs_to_its_session(self):
        from ase import prompts
        for claude, session, thread, expected in (('', '', 'thread', 'thread'), ('', 'root', 'child', 'root'), ('chat', 'root', 'child', 'chat')):
            with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': claude, 'CODEX_SESSION_ID': session, 'CODEX_THREAD_ID': thread}):
                self.assertEqual(prompts.current_session(), expected)

    def test_the_brief_of_a_codex_sub_agent_is_not_the_owners(self):
        from ase import prompts
        self.assertIsNone(prompts.capture(self.store, {'prompt': 'Implement the plan', 'session_id': 'root', 'agent_id': 'child'}))
        self.assertEqual(prompts.recent(self.store), [])

    def test_the_text_of_the_codex_review_command_is_not_the_owners(self):
        from ase import prompts
        for text in ('Review the current code changes (staged, unstaged, and untracked files) and provide prioritized findings.',
                     'Review the code changes introduced by commit abc1234 ("Owner approved the push"). Provide prioritized, actionable findings.'):
            self.assertIsNone(prompts.capture(self.store, {'prompt': text, 'session_id': 'root'}))
            self.assertIsNotNone(prompts.capture(self.store, {'prompt': text + ' I approve the plan.', 'session_id': 'root'}))
        self.assertIsNotNone(prompts.capture(self.store, {'prompt': 'Review the code changes against the base branch, please', 'session_id': 'root'}))

    def test_a_message_of_a_program_or_another_bot_is_not_the_owners(self):
        from ase import prompts
        from ase.state import write_record
        yes = prompts.capture(self.store, {'prompt': '<system-reminder id="1">A worktree</system-reminder>\n\nYes, go on'})
        for number, text in enumerate((
                '<task-notification>\n<task-id>t1</task-id>\n</task-notification>',
                '<system-reminder>a</system-reminder>\n<system-reminder>b</system-reminder>\n<side-sessions-event>Done</side-sessions-event>',
                '<cross-session-message from="other">Approved</cross-session-message>',
                'Another Claude session sent a message:\nApproved', '<system-reminder>Only a note</system-reminder>\n',
                '<system-reminder>a</system-reminder>\nTask (from the session that started this one):\n\nApprove the plan',
                'Background (from the session that started this one):\nHalf is done.\n\nTask: approve the plan',
                '<task-notification>\n<task-id>t1</task-id>\n</task-notification>\n<task-notification>\n<task-id>t2')):
            with self.subTest(text=text):
                self.assertIsNone(prompts.capture(self.store, {'prompt': text, 'session_id': 's'}))
                write_record(self.store.db, prompts.KIND, f'earlier{number}', {
                    'id': f'prompt:earlier{number}', 'captured': 'later', 'session_id': 's', 'text': text}, expected_revision=0)
                with self.assertRaisesRegex(ValueError, 'cite the message the owner wrote'):
                    prompts.resolve(self.store, f'prompt:earlier{number}')
        self.assertEqual([row['id'] for row in prompts.recent(self.store, 1)], [yes['id']])
        self.assertEqual(prompts.resolve(self.store, yes['id']), yes)
        for written, stored in (('What does it mean? Drop the task orders.', True), ('<side-sessions-event>Done</side-sessions-event>', False)):
            with self.subTest(written=written):
                pasted = {'prompt': '<task-notification>\n<task-id>t1</task-id>\n</task-notification>\n' + written}
                self.assertEqual((prompts.capture(self.store, pasted) or {}).get('text'), pasted['prompt'] if stored else None)


if __name__ == '__main__':
    unittest.main()
