import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ase import prompts
from ase.store import Store
from ase.tasks import TaskService
from scripts import install_agent_hooks as installer
from test_obligations import contract

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load('readiness_pretooluse_guard', ROOT / 'templates/hooks/pretooluse_guard.py')
stop_guard = _load('readiness_stop_guard', ROOT / 'templates/hooks/stop_guard.py')
task_status = _load('readiness_task_status', ROOT / 'templates/hooks/task_status.py')


def completed(payload, code=0):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8')
    return subprocess.CompletedProcess([], code, stdout=body, stderr=b'')


LINE = 'Task orders (READY) is not done, 1 open: plan step S2 open: Post the write-up'
NOT_READY = {'line': LINE, 'status': 'NOT_READY', 'tasks': [{'task_id': 'orders'}],
             'summary': ['Task orders (READY) is not done:', '- plan step S2 open: Post the write-up']}
READY = {'status': 'READY', 'tasks': [{'task_id': 'orders'}], 'summary': ['Task orders (READY): no open items']}


class LeaveDraftGuardTests(unittest.TestCase):
    def decide(self, command, readiness=('deny', 'open items')):
        with patch.object(guard, '_top', return_value='.'), patch.object(guard, '_current_branch', return_value='feature/x'), \
                patch.object(guard, '_readiness', return_value=readiness) as check:
            return guard.check(command, '.'), check.call_count

    def test_commands_that_take_a_pr_out_of_draft_need_readiness(self):
        for command in ('gh pr ready 12', 'gh pr create --fill', 'gh pr create --draft=false --fill',
                        "gh api graphql -f query='mutation { markPullRequestReadyForReview(input: {}) { clientMutationId } }'",
                        'az repos pr create --title t', 'az repos pr create --draft false', 'az repos pr create --draft=no',
                        'az repos pr update --id 3 --draft false', 'bash -c "gh pr ready"'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (('deny', 'open items'), 1))

    def test_draft_work_and_feature_pushes_need_no_readiness(self):
        for command in ('gh pr ready 12 --undo', 'gh pr create --draft --fill', 'gh pr create -d', 'gh pr view 12',
                        'az repos pr create --draft --title t', 'az repos pr create --draft true',
                        'az repos pr update --id 3 --title t', 'git push origin feature/x', 'gh api repos/o/r/pulls'):
            with self.subTest(command=command):
                self.assertEqual(self.decide(command), (None, 0))

    def test_ready_task_lets_the_pr_leave_draft(self):
        self.assertEqual(self.decide('gh pr ready 12', readiness=None), (None, 1))

    def test_readiness_reads_open_items(self):
        def run(result=None, error=None):
            with patch.object(guard.subprocess, 'run', side_effect=error, return_value=result), \
                    patch.object(guard, '_project_root', return_value='.'):
                return guard._readiness('.', None)
        self.assertIsNone(run(completed(READY)))
        decision = run(completed(NOT_READY, 2))
        self.assertEqual(decision[0], 'deny')
        self.assertIn('plan step S2 open', decision[1])
        self.assertEqual(run(completed(b'{"status": "BLOCKED", "error": "no project"}', 3))[0], 'deny')
        self.assertEqual(run(completed(b'not json', 3))[0], 'deny')
        self.assertEqual(run(error=subprocess.TimeoutExpired('ase', 180))[0], 'deny')

    def test_project_root_prefers_the_claude_project_directory(self):
        with patch.dict(os.environ, {'CLAUDE_PROJECT_DIR': 'D:/work/project'}):
            self.assertEqual(guard._project_root('.'), 'D:/work/project')


class StopGuardTests(unittest.TestCase):
    def test_completion_claims_in_both_languages(self):
        for message in ('Done.', 'All set: the PR is ready for review.', 'The task is complete', 'Готово, PR создан.',
                        'Всё сделано', 'Закончил работу', 'Задача выполнена', 'Работа завершена', 'Сделал.',
                        'Выполнил все шаги', 'Шаг выполнен', 'Этап завершён', 'Готов PR', 'Не готов был вчера, сегодня всё готово',
                        'Пока всё готово', 'Push is not done by me, the task is done',
                        'Задача orders выполнена, PR готов к мержу. Релиз на прод ещё не сделан, это отдельная задача.',
                        'Не останавливался, пока не выполнил все шаги. Задача завершена.', 'Задача выполнена, но релиз ещё не сделан',
                        '**Task sort:** done. The PR is not ready to merge yet: CI is running.', 'Задача orders — выполнена. PR ещё не готов к мержу',
                        'The task, including its tests, is done. The PR is not ready to merge yet.', 'Проверял, пока не закончил всю работу. Всё готово.',
                        'The task is done but the nightly build is not finished yet', 'Больше не видно «Отчёт ещё не готов». Задача сделана.'):
            with self.subTest(message=message):
                self.assertTrue(stop_guard.claims_completion(message))
        for message in ('Not done yet: C2 is BLOCKED.', 'Это ещё не готово', 'The tests are not finished', 'I need your OK',
                        "It isn't complete", 'Шаг S2 не сделано', 'Отчёт ещё не готов', 'Готовлю отчёт',
                        'Правка сделана, но задача пока не готова: ждёт ревью', 'Тесты готовы, PR ещё не готов', 'The fix is done. The task is not yet finished',
                        'Сделал правку и тесты. Пока задача не вся готова: осталось ревью.', 'Сделал правку. Задача ещё не полностью готова',
                        'The fix is done. The task is not ready to merge yet.', "The fix is complete; the task isn't fully done yet",
                        'The fix is done but the work is still not finished'):
            with self.subTest(message=message):
                self.assertFalse(stop_guard.claims_completion(message))

    def test_last_message_comes_from_the_event_or_the_transcript_tail(self):
        self.assertEqual(stop_guard.last_assistant_message({'last_assistant_message': 'Done'}), 'Done')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'transcript.jsonl'
            entries = [{'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Earlier done'}]}},
                       {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'ok'}]}},
                       {'type': 'assistant', 'message': {'content': [{'type': 'thinking', 'thinking': 'x'}]}},
                       {'type': 'assistant', 'isSidechain': True, 'message': {'content': [{'type': 'text', 'text': 'Sub'}]}},
                       {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'C2 is BLOCKED.'}]}},
                       {'type': 'last-prompt', 'lastPrompt': 'x'}]
            path.write_text('broken line\n' + '\n'.join(json.dumps(entry) for entry in entries) + '\n', encoding='utf-8')
            self.assertEqual(stop_guard.last_assistant_message({'transcript_path': str(path)}), 'C2 is BLOCKED.')
        self.assertEqual(stop_guard.last_assistant_message({'transcript_path': str(ROOT / 'missing.jsonl')}), '')

    def run_hook(self, event, result=None, error=None):
        out = io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(event).encode('utf-8')))
        with patch('sys.stdin', stdin), redirect_stdout(out), \
                patch.object(stop_guard.subprocess, 'run', side_effect=error, return_value=result) as run:
            self.assertEqual(stop_guard.main(['--repo', '.']), 0)
        return out.getvalue(), run.call_count

    def test_a_completion_claim_with_open_items_is_blocked_once(self):
        claim = {'last_assistant_message': 'Готово: всё сделано.'}
        output, calls = self.run_hook(claim, completed(NOT_READY, 2))
        decision = json.loads(output)
        self.assertEqual((decision['decision'], calls), ('block', 1))
        self.assertIn('plan step S2 open', decision['reason'])
        self.assertEqual(self.run_hook({**claim, 'stop_hook_active': True}, completed(NOT_READY, 2)), ('', 0))
        self.assertEqual(self.run_hook({'last_assistant_message': 'C2 is BLOCKED; S2 awaits your OK.'},
                                       completed(NOT_READY, 2)), ('', 0))
        self.assertEqual(self.run_hook(claim, completed(READY)), ('', 1))
        output, _ = self.run_hook(claim, error=subprocess.TimeoutExpired('ase', 180))
        self.assertIn('could not check', json.loads(output)['reason'])

    def test_a_check_that_fails_as_a_whole_blocks_no_known_session(self):
        claim = {'last_assistant_message': 'Done.', 'session_id': 'one'}
        self.assertEqual(self.run_hook(claim, completed(b'{"status": "BLOCKED", "error": "no project"}', 3)), ('', 1))
        self.assertEqual(self.run_hook(claim, error=subprocess.TimeoutExpired('ase', 180)), ('', 1))
        self.assertIn('plan step S2 open', self.run_hook(claim, completed(NOT_READY, 2))[0])


class TaskStatusTests(unittest.TestCase):
    def run_hook(self, result=None, error=None, **event):
        out = io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps({'prompt': 'next', **event}).encode('utf-8')))
        with patch('sys.stdin', stdin), redirect_stdout(out), \
                patch.object(task_status.subprocess, 'run', side_effect=error, return_value=result) as run:
            self.assertEqual(task_status.main(['--repo', '.']), 0)
        command = run.call_args[0][0]
        self.assertEqual(command[command.index('task'):], ['task', 'open-items', '--no-gate']
                         + (['--session', event['session_id']] if 'session_id' in event else []))
        return out.getvalue()

    def test_status_is_added_only_for_managed_tasks(self):
        context = json.loads(self.run_hook(completed(NOT_READY, 2)))['hookSpecificOutput']
        self.assertEqual(context['hookEventName'], 'UserPromptSubmit')
        self.assertIn('plan step S2 open', context['additionalContext'])
        self.assertEqual(self.run_hook(completed({'status': 'READY', 'tasks': [], 'summary': []})), '')
        self.assertEqual(self.run_hook(completed(b'{"status": "BLOCKED", "error": "x"}', 3)), '')
        self.assertEqual(self.run_hook(error=OSError('missing')), '')

    def test_a_prompt_shows_only_open_items_of_its_session_and_a_resumed_session_names_the_others(self):
        others = {'others': 'Not part of this session: refunds'}
        prompt = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'one'}
        self.assertEqual(self.run_hook(completed({**READY, **others}), **prompt), '')
        shown = self.run_hook(completed({**NOT_READY, **others}, 2), **prompt)
        self.assertEqual(json.loads(shown)['hookSpecificOutput']['additionalContext'], LINE)
        resumed = json.loads(self.run_hook(completed({'status': 'READY', 'tasks': [], 'summary': [], **others}),
                                           hook_event_name='SessionStart', session_id='one'))['hookSpecificOutput']
        self.assertEqual(resumed['hookEventName'], 'SessionStart')
        self.assertIn('refunds', resumed['additionalContext'])


@unittest.skipUnless(shutil.which('git'), 'git required')
class ReadinessInstallTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)

    def test_stop_and_status_hooks_install_once_and_can_be_skipped(self):
        first = installer.install(self.repo)
        second = installer.install(self.repo)
        self.assertEqual(first['added'], ['PreToolUse', 'PreToolUse(Write|Edit|MultiEdit|NotebookEdit)', 'UserPromptSubmit', 'Stop',
                                          'UserPromptSubmit (task status)', 'SessionStart (task status)',
                                           'SessionStart (second look)', 'UserPromptSubmit (second look)', 'Stop (second look)', 'PreToolUse(AskUserQuestion)'])
        self.assertEqual(second['added'], [])
        settings = json.loads(next((self.repo / '.claude').glob('settings*.json')).read_text(encoding='utf-8'))
        stop = settings['hooks']['Stop'][0]['hooks'][0]['command']
        status = settings['hooks']['UserPromptSubmit'][1]['hooks'][0]['command']
        self.assertIn('stop_guard.py', stop)
        self.assertIn('task_status.py', status)
        self.assertIn('--repo', stop)
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        self.assertEqual(installer.install(other, readiness=False, second_look=False)['added'], ['PreToolUse', 'PreToolUse(Write|Edit|MultiEdit|NotebookEdit)', 'UserPromptSubmit'])

    def test_reinstalling_raises_an_older_hook_timeout(self):
        installer.install(self.repo)
        path = next((self.repo / '.claude').glob('settings*.json'))
        settings = json.loads(path.read_text(encoding='utf-8'))
        for entry in settings['hooks']['PreToolUse']:
            entry['hooks'][0]['timeout'] = 200
        path.write_text(json.dumps(settings), encoding='utf-8')
        self.assertEqual(installer.install(self.repo)['added'], [])
        settings = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual([entry['hooks'][0]['timeout'] for entry in settings['hooks']['PreToolUse']],
                         [installer.HOOK_TIMEOUT_SECONDS] * 3)
        copilot = installer.install(self.repo, target='copilot')
        self.assertNotIn('Stop', copilot['added'])


class ProcessTests(unittest.TestCase):
    def project(self, base):
        repo = base / 'project'
        repo.mkdir()
        (repo / 'guide.txt').write_text('Guide', encoding='utf-8')
        with patch.dict(os.environ, {'ASE_HOME': str(base / 'state')}):
            store = Store(repo)
            try:
                tasks = TaskService(store)
                task = tasks.create(contract())
                task = tasks.propose('orders', {'summary': 's', 'stage_ids': ['draft'], 'steps': ['Post the write-up']},
                                     expected_revision=task['revision'])
                time.sleep(0.002)
                approval = prompts.capture(store, {'prompt': 'Approved', 'session_id': 'owner'})['id']
                tasks.approve('orders', proposal_hash=task['proposal_hash'], user_message_ref=approval,
                              approved_stage_ids=['draft'])
            finally:
                store.close()
        return repo

    def test_the_guard_keeps_a_real_pr_in_draft(self):
        with tempfile.TemporaryDirectory(prefix='ase-pr-guard-') as folder:
            base = Path(folder).resolve()
            repo = self.project(base)
            environment = dict(os.environ, ASE_HOME=str(base / 'state'), CLAUDE_PROJECT_DIR=str(repo),
                               PYTHONDONTWRITEBYTECODE='1')
            event = {'tool_name': 'Bash', 'tool_input': {'command': 'gh pr ready 12'}, 'cwd': str(repo)}
            run = subprocess.run([sys.executable, str(ROOT / 'templates/hooks/pretooluse_guard.py'), '--framework',
                                  str(ROOT)], input=json.dumps(event).encode('utf-8'), capture_output=True,
                                 env=environment, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)
            decision = json.loads(run.stdout)['hookSpecificOutput']
            self.assertEqual(decision['permissionDecision'], 'deny')
            self.assertIn('plan step S1 open: Post the write-up', decision['permissionDecisionReason'])

    def test_the_hooks_never_import_the_modules_of_the_project(self):
        with tempfile.TemporaryDirectory(prefix='ase-own-modules-') as folder:
            base = Path(folder).resolve()
            repo = self.project(base)
            for name, text in (('email/__init__.py', 'X = 1\n'), ('ase/__init__.py', ''),
                               ('ase/__main__.py', 'print(\'{"status": "READY", "tasks": [1], "summary": ["project code"]}\')\n')):
                (repo / name).parent.mkdir(exist_ok=True)
                (repo / name).write_text(text, encoding='utf-8')
            hooks = ROOT / 'templates/hooks'
            for paths in ('', os.pathsep):
                environment = dict(os.environ, ASE_HOME=str(base / 'state'), CLAUDE_PROJECT_DIR=str(repo),
                                   PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=paths)
                for arguments, event in (
                        ([hooks / 'stop_guard.py', '--repo', repo], {'last_assistant_message': 'Done.'}),
                        ([hooks / 'task_status.py', '--repo', repo], {'prompt': 'next'}),
                        ([hooks / 'pretooluse_guard.py', '--framework', ROOT],
                         {'tool_name': 'Bash', 'tool_input': {'command': 'gh pr ready 12'}, 'cwd': str(repo)})):
                    with self.subTest(hook=arguments[0].name, paths=paths):
                        run = subprocess.run([sys.executable, *map(str, arguments)], input=json.dumps(event).encode('utf-8'),
                                             capture_output=True, env=environment, cwd=repo, timeout=120)
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertIn(b'Task orders (READY) is not done, 5 open: ' if 'task_status' in arguments[0].name else
                                      b'plan step S1 open: Post the write-up', run.stdout)

    def test_hook_checks_a_real_project(self):
        with tempfile.TemporaryDirectory(prefix='ase-stop-hook-') as folder:
            base = Path(folder).resolve()
            repo = self.project(base)
            environment = dict(os.environ, ASE_HOME=str(base / 'state'), PYTHONDONTWRITEBYTECODE='1')
            run = subprocess.run([sys.executable, str(ROOT / 'templates/hooks/stop_guard.py'), '--repo', str(repo)],
                                 input=json.dumps({'last_assistant_message': 'Done.'}).encode('utf-8'),
                                 capture_output=True, env=environment, timeout=120)
            self.assertEqual(run.returncode, 0, run.stderr)
            decision = json.loads(run.stdout)
            self.assertEqual(decision['decision'], 'block')
            self.assertIn('plan step S1 open: Post the write-up', decision['reason'])
            self.assertIn('clause flow/C2', decision['reason'])
            for hook, event in (('stop_guard.py', {'last_assistant_message': 'Done.'}),
                                ('task_status.py', {'hook_event_name': 'UserPromptSubmit', 'prompt': 'next'})):
                for session in ('owner', 'other'):
                    with self.subTest(hook=hook, session=session):
                        run = subprocess.run([sys.executable, str(ROOT / 'templates/hooks' / hook), '--repo', str(repo)],
                                             input=json.dumps({**event, 'session_id': session}).encode('utf-8'),
                                             capture_output=True, env=environment, timeout=120)
                        self.assertEqual((run.returncode, (b'plan step S1 open' if 'stop' in hook else b'is not done, 5 open') in run.stdout, bool(run.stdout)),
                                         (0, session == 'owner', session == 'owner'))


if __name__ == '__main__':
    unittest.main()
