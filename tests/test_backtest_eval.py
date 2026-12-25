"""The real-task backtest harness (scripts/eval/backtest.py) on synthetic repositories with a fake Claude CLI.

No model is called: a stand-in CLI edits files and returns judge results, and a stand-in framework installs a
marker (and, for a gated commit, a copy of this repository's runtime). The tests check the blind setup (parent
history only, no merged commit, no version in the judge packet), the install of each framework commit, diff
collection, the post-run gate, scoring, verdicts and the input checks."""
from collections import defaultdict
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts' / 'eval'))
import backtest  # noqa: E402
from ase import native_paths  # noqa: E402

# The analysis walk every intent records, over the gated repository's base login module.
LOGIN_TRACE = {'path': ['app/login.py:2 login returns the user it is given'],
               'entry_points': {'query': ['login('], 'places': [
                   {'at': 'app/login.py:1', 'effect': 'requested', 'why': 'The function the ticket changes.'}]},
               'consumers': {'query': ['return user'], 'places': [
                   {'at': 'app/login.py:2', 'effect': 'requested', 'why': 'Its callers get the user it returns.'}]},
               'unverified': []}
INSTALLER = '''
import argparse, json, pathlib, shutil
parser = argparse.ArgumentParser()
parser.add_argument('--project'); parser.add_argument('--project-local', action='store_true')
parser.add_argument('--target', action='append')
args = parser.parse_args()
root = pathlib.Path(args.project)
version = pathlib.Path(__file__).resolve().parents[1].joinpath('VERSION').read_text().strip()
instructions = root / 'CLAUDE.local.md'
instructions.write_text('<!-- managed begin -->\\nThis workspace explicitly adopts DevelopmentFramework for managed '
                        'tasks, version ' + version + '.\\n<!-- managed end -->\\n')
skill = root / '.claude' / 'skills' / 'demo' / 'SKILL.md'
skill.parent.mkdir(parents=True, exist_ok=True)
skill.write_text(version)
with (root / '.git' / 'info' / 'exclude').open('a') as stream:
    stream.write('/CLAUDE.local.md\\n/.claude/skills/demo/\\n/.devframework/\\n')
runtime = pathlib.Path(__file__).resolve().parents[1].joinpath('RUNTIME')
if runtime.is_file():
    # A gated commit installs a real runtime, its project-local configuration and the state ignore rule.
    home = root / '.devframework'
    shutil.copytree(runtime.read_text().strip(), home / 'autonomous-se' / 'runtime' / 'ase',
                    ignore=shutil.ignore_patterns('__pycache__'))
    (home / 'config.toml').write_text('schema_version = 1\\nmode = "project-local"\\ntargets = ["claude"]\\n'
                                      'timezone = "local"\\nlog_retention_days = 30\\n')
    (home / '.gitignore').write_text('/local/\\n')
print(json.dumps({'targets': args.target, 'update_status': 'COMPLETE', 'doctor': {'failing': [], 'unavailable': []},
                  'instruction_files': {'claude': str(instructions)}}))
'''

FAKE_CLI = '''
import json, os, pathlib, subprocess, sys, uuid
args, prompt = sys.argv[1:], sys.stdin.read()
log = os.environ.get('FAKE_LOG')

def note(row):
    # One file per call: concurrent appends to one file can lose lines on Windows.
    if log:
        pathlib.Path(log, uuid.uuid4().hex + '.json').write_text(json.dumps(row), encoding='utf-8')

def result(**fields):
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'total_cost_usd': 0.01,
                      'num_turns': 1, 'session_id': 'fake', **fields}))

if '--version' in args:
    print('0.0 (fake)')
elif '--json-schema' in args:
    schema = json.loads(args[args.index('--json-schema') + 1])
    packet = pathlib.Path(args[args.index('--add-dir') + 1])
    note({'kind': 'judge', 'cwd': os.getcwd(), 'files': sorted(path.name for path in packet.iterdir()),
          'text': '\\n'.join(path.read_text(encoding='utf-8') for path in sorted(packet.iterdir())),
          'prompt': prompt, 'framework_in_cwd': pathlib.Path('CLAUDE.local.md').exists()})
    if os.environ.get('FAKE_JUDGE_ESCAPE'):
        print(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'look', 'name': 'Read', 'input': {'file_path': os.environ['FAKE_JUDGE_ESCAPE']}}]}}))
    if 'pattern_class' in schema['properties']:
        result(structured_output={'pattern_class': 'limit -> settings', 'items': [
            {'item': 'The limit comes from the settings', 'evidence': 'app/settings.py:1'},
            {'item': 'A close button the ticket does not ask for', 'evidence': 'app/view.py:1'}]})
    elif 'items' in schema['properties']:
        items = json.loads((packet / 'review-items.json').read_text(encoding='utf-8'))
        result(structured_output={'items': [
            {'id': item['id'], 'scope': 'beyond_ticket' if 'does not ask' in item['item'] else 'in_ticket',
             'basis': 'scripted'} for item in items]})
    else:
        items = json.loads((packet / 'review-items.json').read_text(encoding='utf-8'))
        good = 'SETTINGS' in (packet / 'candidate.diff').read_text(encoding='utf-8')
        criterion = lambda value: {'reason': 'app/limits.py:1', 'score': value}
        result(structured_output={'solves': criterion(2), 'pattern': criterion(2 if good else 0),
                                  'review_items': [{'id': item['id'], 'evidence': 'app/limits.py:1',
                                                    'status': 'covered' if good else 'missed'} for item in items],
                                  'scope': criterion(2), 'regressions': criterion(2), 'summary': 'graded'})
else:
    print(json.dumps({'type': 'system', 'subtype': 'init', 'model': 'fake-model', 'skills': ['task-orchestrator'],
                      'cwd': os.getcwd()}))
    routing = next(line for line in pathlib.Path('CLAUDE.local.md').read_text().splitlines() if 'Development' in line)
    version = 'new' if 'version new' in routing else 'old'
    if 'quote the first' in prompt:
        answer = 'UNKNOWN' if os.environ.get('FAKE_CANARY') == 'fail' else ' '.join(routing.split()[:8])
        result(result=answer)
    else:
        merged = subprocess.run(['git', 'cat-file', '-e', os.environ['FAKE_MERGED'] + '^{commit}'],
                                capture_output=True).returncode == 0
        note({'kind': 'implement', 'cwd': os.getcwd(), 'prompt': prompt, 'merged_visible': merged, 'version': version,
              'parent_session_variable': 'CLAUDE_CODE_SESSION_ID' in os.environ,
              'auto_memory_disabled': os.environ.get('CLAUDE_CODE_DISABLE_AUTO_MEMORY') == '1'})
        target = pathlib.Path('app/limits.py')
        runtime = pathlib.Path('.devframework/autonomous-se/runtime')
        if os.environ.get('FAKE_ASE') and runtime.is_dir():
            boot = ('import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); '
                    'runpy.run_module("ase", run_name="__main__", alter_sys=True)')

            def ase(*words):
                done = subprocess.run([sys.executable, '-P', '-B', '-c', boot, str(runtime), *words],
                                      capture_output=True, text=True)
                return json.loads(done.stdout or 'null')
            local = pathlib.Path('.devframework/local')
            local.mkdir(parents=True, exist_ok=True)
            (local / 'intent.json').write_text(json.dumps({
                'problem': 'Users hit the item limit of 10 through every entry point.',
                'pattern': 'limits -> a constant, app/limits.py:1',
                'requirements': [{'id': 'R1', 'text': 'The item limit is 50 everywhere.'}],
                'unchanged': ['access', 'visibility', 'order', 'messages', 'signatures', 'shared_files'],
                'trace': {'path': ['app/limits.py:1 the item limit is a constant of 10',
                                   'api/handler.py:1 the handler imports the limit'],
                          'entry_points': {'query': ['MAX_ITEMS = '], 'places': [
                              {'at': 'app/limits.py:1', 'effect': 'requested', 'why': 'The limit the ticket raises.'}]},
                          'consumers': {'query': ['import MAX_ITEMS'], 'places': [
                              {'at': 'api/handler.py:1', 'effect': 'requested', 'why': 'Requests read the limit here.'}]},
                          'unverified': []}}))
            quick = ase('task', 'quick', '--id', 'limit', '--request', 'Raise the item limit to 50.', '--resource', 'app',
                        '--test', 'python -m unittest', '--summary', 'Read the limit from the settings.',
                        '--user-message-ref', 'backtest:ticket', '--intent', '.devframework/local/intent.json')
            ase('task', 'approve', 'limit', '--proposal-hash', quick['proposal_hash'], '--stage', 'implement',
                '--user-message-ref', 'backtest:plan-approved')
        if version == 'new':
            target.write_text('from app.settings import SETTINGS\\nMAX_ITEMS = SETTINGS["max_items"]\\n')
            pathlib.Path('app/settings.py').write_text('SETTINGS = {"max_items": 50}\\n')
        else:
            target.write_text('MAX_ITEMS = 50\\n')
        if os.environ.get('FAKE_ASE') and runtime.is_dir():
            pathlib.Path('app/limit_middleware.py').write_text('class LimitMiddleware:\\n    pass\\n')
            import time
            for _ in range(200):  # the harness records the approved task's baseline within a moment
                listed = ase('task', 'hunks', 'limit')
                if listed and listed['hunks']:
                    break
                time.sleep(0.1)
            ids = {row['id'].split('#')[0]: row['id'] for row in listed['hunks']}
            (local / 'ledger.json').write_text(json.dumps({'version': 1, 'entries': [
                {'hunk': ids['app/limits.py'], 'reason': 'implements:R1', 'why': 'Reads the limit from the settings.'},
                {'hunk': ids['app/settings.py'], 'reason': 'implements:R1', 'why': 'Sets the limit to 50.'},
                {'hunk': ids['app/limit_middleware.py'], 'reason': 'finding: oversized requests', 'why': 'Found while reading.'}],
                'held': [{'finding': 'Oversized requests are not refused.', 'evidence': 'api/handler.py:1 imports the limit only.',
                          'question': 'Refuse oversized requests?', 'recommendation': 'A separate ticket.'}]}))
            ase('task', 'ledger', 'limit', '--file', '.devframework/local/ledger.json')
        if os.environ.get('FAKE_TOUCH_ARM') == version:
            pathlib.Path('.claude/skills/demo/SKILL.md').write_text('edited by the run')
        print(json.dumps({'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'edit', 'name': 'Edit', 'input': {'file_path': 'app/limits.py'}}]}}))
        if os.environ.get('FAKE_ESCAPE_ARM') == version:
            print(json.dumps({'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'id': 'peek', 'name': 'Read', 'input': {'file_path': os.environ['FAKE_ESCAPE']}}]}}))
        sys.stdout.flush()
        if os.environ.get('FAKE_SLEEP_ARM') == version:
            import time
            time.sleep(120)
        if os.environ.get('FAKE_CRASH_ARM') == version:
            sys.exit(1)
        if os.environ.get('FAKE_FAIL_ARM') == version:
            result(result='Stopped at the cost limit.', is_error=True, subtype='error_max_budget_usd')
        else:
            result(result='Raised the limit in ' + os.getcwd() + '.')
'''

TICKET = 'Raise the item limit from 10 to 50 for every entry point.'


def tool_call(name, data, number=1):
    return {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': f'c{number}', 'name': name,
                                                          'input': data}]}}


def tool_result(content, number=0):
    return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': f'c{number}',
                                                     'content': content}]}}


def spill_notice(path):
    """The notice with which the CLI opens a tool result whose output it saved to a file."""
    return f'<persisted-output>\nOutput too large (40.1KB). Full output saved to: {path}\n\nPreview (first 2KB):\nok\n'


def audit_row(event, label):
    item = event['message']['content'][0]
    return f'{item["name"]}: {json.dumps(item["input"], ensure_ascii=False)[:160]} -> {label}'


class Fixture:
    def __init__(self, root):
        self.root = Path(root)
        self.hooks = self.root / 'no-hooks'
        self.target = self.root / 'target'
        self.parent = self.commit(self.target, {'app/limits.py': 'MAX_ITEMS = 10\n',
                                                'app/settings.py': 'SETTINGS = {"max_items": 10}\n',
                                                'api/handler.py': 'from app.limits import MAX_ITEMS\n'}, 'Start')
        self.merged = self.commit(self.target, {
            'app/limits.py': 'from app.settings import SETTINGS\nMAX_ITEMS = SETTINGS["max_items"]\n',
            'app/settings.py': 'SETTINGS = {"max_items": 50}\n'}, 'Read the item limit from the settings')
        self.later = self.commit(self.target, {'README.md': 'Later work.\n'}, 'Later')
        self.framework = self.root / 'framework'
        self.old = self.commit(self.framework, {'VERSION': 'old\n', 'scripts/install.py': INSTALLER}, 'Old policy')
        self.new = self.commit(self.framework, {'VERSION': 'new\n'}, 'New policy')
        self.gated = self.commit(self.framework, {'RUNTIME': str(ROOT / 'ase') + '\n'}, 'New policy with a runtime')
        self.cli = self.root / 'fake_claude.py'
        self.cli.write_text(FAKE_CLI, encoding='utf-8')
        self.log = self.root / 'fake-log'
        self.log.mkdir()

    def git(self, cwd, *args):
        return subprocess.run(['git', '-c', 'core.autocrlf=false', '-c', 'user.name=Fixture', '-c',
                               'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false', '-c',
                               'core.hooksPath=' + str(self.hooks), *args],
                              cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, repo, files, message):
        if not repo.exists():
            repo.mkdir(parents=True)
            self.git(repo, 'init', '-q', '-b', 'main')
        for relative, content in files.items():
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding='utf-8', newline='\n')
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-q', '-m', message)
        return self.git(repo, 'rev-parse', 'HEAD')

    def manifest(self, tasks=None, name='manifest.json'):
        path = self.root / name
        path.write_text(json.dumps({'repository': str(self.target), 'tasks': tasks or [
            {'id': 't1', 'ticket': TICKET, 'merged': self.merged},
            {'id': 't2', 'ticket': TICKET, 'merged': self.merged,
             'review_items': ['The limit is read from the settings', 'One default for the limit']}]}),
            encoding='utf-8')
        return path

    def logged(self, kind):
        rows = [json.loads(path.read_text(encoding='utf-8')) for path in self.log.glob('*.json')]
        return [row for row in rows if row['kind'] == kind]


def run_main(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = backtest.main([str(arg) for arg in argv])
    return code, out.getvalue(), err.getvalue()


class BacktestEndToEnd(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fx = Fixture(self.temp.name)
        self.env = mock.patch.dict(os.environ, {'FAKE_LOG': str(self.fx.log), 'FAKE_MERGED': self.fx.merged,
                                                'CLAUDE_CODE_SESSION_ID': 'parent-session'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.output = self.fx.root / 'out'
        self.work = self.fx.root / 'work'

    def run_backtest(self, *extra, runs=2, manifest=None):
        return run_main('run', '--manifest', manifest or self.fx.manifest(), '--old', self.fx.old, '--new', self.fx.new,
                        '--runs', runs, '--judges', 1, '--workers', 2, '--output', self.output, '--work-root', self.work,
                        '--claude', self.fx.cli, '--framework-source', self.fx.framework, *extra)

    def runs(self):
        return {path.parent.name: json.loads(path.read_text(encoding='utf-8'))
                for path in self.output.glob('runs/*/run.json')}

    def summary(self):
        return json.loads((self.output / 'summary.json').read_text(encoding='utf-8'))

    def test_blind_runs_install_each_version_and_judges_without_the_version(self):
        code, out, err = self.run_backtest()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(list(self.work.iterdir()), [], 'only the fresh work folder is created and removed')
        implementer = self.fx.logged('implement')
        self.assertEqual(len(implementer), 8)
        for row in implementer:
            self.assertFalse(row['merged_visible'], 'the merged commit must not reach the implementer')
            self.assertIn(TICKET, row['prompt'])
            self.assertNotIn('SETTINGS["max_items"]', row['prompt'])
            self.assertFalse(row['parent_session_variable'])
            self.assertTrue(row['auto_memory_disabled'])
            self.assertFalse(backtest.inside(row['cwd'], self.fx.target))
            # The first part is the command's random temporary folder; the harness names everything below it.
            named = Path(*Path(row['cwd']).relative_to(self.work).parts[1:]).as_posix()
            for secret in ('t1', 't2', self.fx.old, self.fx.new):
                self.assertNotIn(secret, named, 'task ids and commits stay out of session paths')
        runs = self.runs()
        self.assertEqual(len(runs), 8)
        for rid, run in runs.items():
            diff = (self.output / 'runs' / rid / 'candidate.diff').read_text(encoding='utf-8')
            self.assertEqual((run['status'], run['escapes'], run['framework_paths_touched']), ('ok', [], []))
            self.assertNotIn('CLAUDE.local.md', diff)
            self.assertNotIn('.claude/skills', diff)
            self.assertEqual('SETTINGS' in diff, run['arm'] == 'new', 'each run used its own framework version')
            self.assertEqual(run['install']['update_status'], 'COMPLETE')
        grades = [row for row in self.fx.logged('judge') if 'candidate.diff' in row['files']]
        self.assertEqual(len(grades), 8)
        implementer_folders = [row['cwd'] for row in implementer]
        for row in grades:
            self.assertEqual(row['files'], ['candidate-reply.md', 'candidate.diff', 'reference.diff', 'review-items.json',
                                            'ticket.md'])
            self.assertFalse(row['framework_in_cwd'], 'judges read a plain parent checkout')
            self.assertIn('<working copy>', row['text'], 'the reply reaches judges without its run folder')
            for secret in [*runs, *implementer_folders, self.fx.old, self.fx.new, 'version old', 'version new']:
                self.assertNotIn(secret, row['prompt'] + row['text'])
        extracted = json.loads((self.output / 'tasks/t1/items.json').read_text(encoding='utf-8'))
        self.assertEqual(extracted['source'], 'extracted')
        self.assertEqual([item['scope'] for item in extracted['items']], ['in_ticket', 'beyond_ticket'])
        fixed = json.loads((self.output / 'tasks/t2/items.json').read_text(encoding='utf-8'))
        self.assertEqual((fixed['source'], {item['scope'] for item in fixed['items']}), ('manifest', {'in_ticket'}))
        # Judges grade only the in-ticket items: the beyond-ticket one never reaches them.
        for row in grades:
            self.assertNotIn('does not ask for', row['text'])
        summary = self.summary()
        self.assertEqual((summary['tasks']['t1']['review_items'], summary['tasks']['t2']['review_items']), (1, 2))
        self.assertEqual([item['id'] for item in summary['tasks']['t1']['beyond_ticket_items']], ['I2'])
        for task_id in ('t1', 't2'):
            task = summary['tasks'][task_id]
            self.assertEqual((task['versions']['old']['mean'], task['versions']['new']['mean']), (6.0, 10.0))
            self.assertEqual((task['versions']['old']['pattern'], task['versions']['new']['pattern']), (0.0, 2.0))
            self.assertEqual(task['verdict'], 'better')
            self.assertIn('too small to tell', task['sample'])
        self.assertEqual(summary['tasks']['t2']['versions']['old']['missed_items'], 2.0)
        self.assertIn('too small to tell', summary['overall']['sample'])
        self.assertEqual(summary['sessions'], {'canary': 2, 'implement': 8, 'items': 1, 'judge': 8, 'scope': 1})
        self.assertAlmostEqual(summary['cost_usd'], 0.20)
        report = (self.output / 'report.md').read_text(encoding='utf-8')
        self.assertIn('| t1 |', report)
        self.assertIn('- t1 I2: A close button the ticket does not ask for (scripted)', report)
        self.assertIn('Claude-family', report)

    def test_a_partial_output_resumes_in_a_fresh_work_root_and_more_judges_can_be_added(self):
        code, out, err = self.run_backtest()
        self.assertEqual(code, 0, out + err)
        redo = next(iter(self.runs()))
        for folder in [self.output / 'runs' / redo, *self.output.glob(f'judgments/{redo}-*')]:
            backtest.remove_tree(folder)
        code, out, err = self.run_backtest()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.fx.logged('implement')), 9, 'only the missing run is repeated')
        self.assertEqual(self.runs()[redo]['status'], 'ok')
        self.assertEqual(len(list(self.output.glob('judgments/*/grade.json'))), 8)
        code, out, err = run_main('judge', '--output', self.output, '--judges', 2, '--work-root', self.work,
                                  '--claude', self.fx.cli, '--framework-source', self.fx.framework)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(list(self.output.glob('judgments/*/grade.json'))), 16)
        code, out, err = run_main('judge', '--output', self.output, '--work-root', self.work, '--claude', self.fx.cli,
                                  '--framework-source', self.fx.framework)  # three judges by default
        self.assertEqual(code, 0, out + err)
        grades = sorted(self.output.glob(f'judgments/{redo}-*/grade.json'))
        self.assertEqual(len(grades), 3)
        for path, value in zip(grades, (5.0, 9.0, 9.5)):  # one judge reads the rubric differently
            path.write_text(json.dumps({**json.loads(path.read_text(encoding='utf-8')), 'score': value}),
                            encoding='utf-8')
        backtest.summarize_output(self.output)
        scored = [row for version in self.summary()['tasks'][self.runs()[redo]['task']]['versions'].values()
                  for row in version['runs'] if row['run'] == redo]
        self.assertEqual((scored[0]['score'], scored[0]['judges']), (9.0, 3), 'the median, not the mean 7.83')
        self.assertEqual(scored[0]['judge_spread'], 0.5, 'the judge the median leaves out sets no bar')
        # A run left with fewer judges than the others is a gap: one judge can move its median.
        other = next(rid for rid in self.runs() if rid != redo)
        backtest.remove_tree(next(self.output.glob(f'judgments/{other}-*')))
        backtest.summarize_output(self.output)
        run = self.runs()[other]
        self.assertEqual(self.summary()['tasks'][run['task']]['versions'][run['arm']]['fewer_judges'], 1)
        self.assertIn('judged by fewer judges than the other runs 1', (self.output / 'report.md').read_text(
            encoding='utf-8'))
        code, out, err = run_main('run', '--manifest', self.fx.manifest(), '--old', self.fx.new, '--new', self.fx.old,
                                  '--output', self.output, '--work-root', self.work, '--claude', self.fx.cli,
                                  '--framework-source', self.fx.framework)
        self.assertEqual(code, 2)
        self.assertIn('holds another backtest', err)
        # Grades under another judge prompt or rubric are not mixed in, and run refuses before any session.
        path = grades[0]
        path.write_text(json.dumps({**json.loads(path.read_text(encoding='utf-8')), 'rubric': 'earlier'}),
                        encoding='utf-8')
        backtest.remove_tree(self.output / 'runs' / redo)
        for command in (('judge',), ('run', '--manifest', self.fx.manifest(), '--old', self.fx.old, '--new', self.fx.new)):
            code, out, err = run_main(*command, '--output', self.output, '--work-root', self.work, '--claude',
                                      self.fx.cli, '--framework-source', self.fx.framework)
            self.assertEqual(code, 2, command[0])
            self.assertIn('another judge prompt or rubric (earlier', err)
        self.assertEqual(len(self.fx.logged('implement')), 9, 'the missing run waits for a fresh output')

    def test_runs_stopped_by_a_limit_are_judged_and_runs_that_leave_their_copy_are_not(self):
        manifest = self.fx.manifest([{'id': 't1', 'ticket': TICKET, 'merged': self.fx.merged}])
        with mock.patch.dict(os.environ, {'FAKE_SLEEP_ARM': 'old', 'FAKE_FAIL_ARM': 'new'}):
            code, out, err = self.run_backtest('--session-timeout', 5, runs=1, manifest=manifest)
        self.assertEqual(code, 0, out + err)
        versions = self.summary()['tasks']['t1']['versions']
        self.assertEqual((versions['old']['timeout'], versions['old']['judged']), (1, 1))
        self.assertEqual((versions['new']['failed'], versions['new']['judged']), (1, 1))
        self.assertIn('timeout 1', (self.output / 'report.md').read_text(encoding='utf-8'))

        backtest.remove_tree(self.output)
        with mock.patch.dict(os.environ, {'FAKE_ESCAPE_ARM': 'old', 'FAKE_TOUCH_ARM': 'new',
                                          'FAKE_ESCAPE': str(self.fx.target / 'app' / 'limits.py')}):
            code, out, err = self.run_backtest(runs=1, manifest=manifest)
        self.assertEqual(code, 0, out + err)
        runs = {run['arm']: run for run in self.runs().values()}
        self.assertEqual(len(runs['old']['escapes']), 1)
        self.assertIn('the target repository', runs['old']['escapes'][0])
        self.assertEqual(runs['new']['framework_paths_touched'], ['.claude/skills/demo/SKILL.md'])
        task = self.summary()['tasks']['t1']
        self.assertEqual((task['versions']['old']['escaped'], task['versions']['old']['judged']), (1, 0))
        self.assertEqual(task['verdict'], 'not measured')

    def test_judge_reaudits_stored_runs_and_drops_only_the_escapes_spill_files_explain(self):
        profile = self.fx.root / 'profile'  # an invented Claude profile
        manifest = self.fx.manifest([{'id': 't1', 'ticket': TICKET, 'merged': self.fx.merged}])
        judge = ('judge', '--output', self.output, '--judges', 1, '--work-root', self.work, '--claude', self.fx.cli,
                 '--framework-source', self.fx.framework)
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(profile)}):
            code, out, err = self.run_backtest('--judges', 0, runs=1, manifest=manifest)
            self.assertEqual(code, 0, out + err)
            # As an audit before the rule left them: each run read a file the CLI announced and searched its folder;
            # new also read the target.
            rows, stored = {}, {}
            for rid, run in self.runs().items():
                stream = self.output / 'runs' / rid / 'stream.jsonl'
                cwd = backtest.session_facts(stream)['cwd']
                spill = profile / 'projects' / 'w' / 'session-one' / 'tool-results' / f'{rid}.txt'
                announced = {**tool_result(spill_notice(spill)), 'tool_use_result': {'stdout': 'error\n', 'stderr': ''}}
                events = [announced, tool_call('Read', {'file_path': str(spill)}, 7),
                          tool_call('Grep', {'pattern': 'error', 'path': str(spill.parent)}, 9)]
                if run['arm'] == 'new':
                    events.append(tool_call('Read', {'file_path': str(self.fx.target / 'app' / 'limits.py')}, 8))
                with stream.open('a', encoding='utf-8') as handle:
                    handle.write(''.join('\n' + json.dumps(event) for event in events))
                escapes, _ = backtest.audit_session(stream, cwd, {backtest.PROFILE: profile,
                                                                  'the target repository': self.fx.target}, cli_spill=False)
                rows[run['arm']] = {'id': rid, 'spill': sorted(audit_row(event, backtest.PROFILE) for event in events[1:3])}
                # An escape this audit does not find again (another rule, another folder) is never cleared.
                stored[rid] = escapes + (['Read: {"file_path": "notes"} -> the output folder'] if run['arm'] == 'new' else [])
                (self.output / 'runs' / rid / 'run.json').write_text(json.dumps({**run, 'escapes': stored[rid]}),
                                                                     encoding='utf-8')
            self.assertEqual([len(stored[rows[arm]['id']]) for arm in ('old', 'new')], [2, 4])
            code, out, err = run_main(*judge)
            self.assertEqual(code, 0, out + err)
            runs = {run['arm']: run for run in self.runs().values()}
            self.assertEqual(runs['old']['escapes'], [])
            self.assertEqual(runs['new']['escapes'], [
                audit_row(tool_call('Read', {'file_path': str(self.fx.target / 'app' / 'limits.py')}), 'the target repository'),
                'Read: {"file_path": "notes"} -> the output folder'])
            for arm in ('old', 'new'):
                self.assertEqual(runs[arm]['reaudit']['dropped'], rows[arm]['spill'])
                self.assertEqual(runs[arm]['reaudit']['escapes_before'], stored[rows[arm]['id']])
            self.assertEqual(len(list(self.output.glob(f'judgments/{rows["old"]["id"]}-*/grade.json'))), 1)
            self.assertEqual(list(self.output.glob(f'judgments/{rows["new"]["id"]}-*/*')), [])
            versions = self.summary()['tasks']['t1']['versions']
            self.assertEqual((versions['old']['judged'], versions['new']['judged'], versions['new']['escaped']), (1, 0, 1))
            self.assertEqual(versions['old']['reaudited'], [{'run': rows['old']['id'], 'dropped': rows['old']['spill'],
                                                             'remaining': 0}])
            report = (self.output / 'report.md').read_text(encoding='utf-8')
            self.assertIn('## Re-audited runs', report)
            self.assertIn("or a file tool's reading of that file's folder", report)
            self.assertIn(f't1 new {rows["new"]["id"]}: dropped 2, 2 remain', report)
            code, out, err = run_main(*judge)  # a second re-audit finds nothing more to drop
            self.assertEqual(code, 0, out + err)
            self.assertEqual({run['arm']: run for run in self.runs().values()}, runs)

    def test_a_run_whose_folder_could_not_be_finished_is_neither_reaudited_nor_judged(self):
        profile = self.fx.root / 'profile'  # an invented Claude profile
        manifest = self.fx.manifest([{'id': 't1', 'ticket': TICKET, 'merged': self.fx.merged}])
        with mock.patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': str(profile)}):
            code, out, err = self.run_backtest('--judges', 0, runs=2, manifest=manifest)
            self.assertEqual(code, 0, out + err)
            ids = defaultdict(list)
            for rid, run in sorted(self.runs().items()):
                ids[run['arm']].append(rid)
            # Both new runs wrote their run.json, but their folders kept the .partial name: the rename that finishes
            # a run failed. One stored an escape a re-audit would drop, the other could be judged.
            partials = [folder.rename(folder.with_name(folder.name + '.partial'))
                        for folder in (self.output / 'runs' / rid for rid in ids['new'])]
            folder = partials[0]
            stream = folder / 'stream.jsonl'
            spill = profile / 'projects' / 'w' / 'session-one' / 'tool-results' / 'b1.txt'
            events = [{**tool_result(spill_notice(spill)), 'tool_use_result': {'stdout': 'error\n', 'stderr': ''}},
                      tool_call('Read', {'file_path': str(spill)}, 7)]
            with stream.open('a', encoding='utf-8') as handle:
                handle.write(''.join('\n' + json.dumps(event) for event in events))
            escapes, _ = backtest.audit_session(stream, backtest.session_facts(stream)['cwd'],
                                                {backtest.PROFILE: profile}, cli_spill=False)
            self.assertEqual(len(escapes), 1)
            stored = {**json.loads((folder / 'run.json').read_text(encoding='utf-8')), 'escapes': escapes}
            (folder / 'run.json').write_text(json.dumps(stored), encoding='utf-8')
            code, out, err = run_main('judge', '--output', self.output, '--judges', 1, '--work-root', self.work,
                                      '--claude', self.fx.cli, '--framework-source', self.fx.framework)
            self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads((folder / 'run.json').read_text(encoding='utf-8')), stored)
        for rid in ids['old']:
            self.assertEqual(len(list(self.output.glob(f'judgments/{rid}-*/grade.json'))), 1)
        for rid in ids['new']:
            self.assertEqual(list(self.output.glob(f'judgments/{rid}-*')), [])
        versions = self.summary()['tasks']['t1']['versions']
        self.assertEqual((versions['old']['judged'], versions['new']['judged'], versions['new']['not_run']), (2, 0, 2))

    def test_a_crash_is_retried_not_scored_and_a_judge_that_leaves_its_folder_does_not_count(self):
        # Review items from the manifest: no extraction session, so the grading judge is the one audited.
        manifest = self.fx.manifest([{'id': 't1', 'ticket': TICKET, 'merged': self.fx.merged,
                                      'review_items': ['The limit is read from the settings']}])
        with mock.patch.dict(os.environ, {'FAKE_CRASH_ARM': 'new',
                                          'FAKE_JUDGE_ESCAPE': str(self.fx.root / 'out' / 'plan.json')}):
            code, out, err = self.run_backtest(runs=1, manifest=manifest)
        self.assertEqual(code, 3, 'an incomplete output says so')
        self.assertEqual([run['arm'] for run in self.runs().values()], ['old'], 'the crash leaves no result')
        self.assertTrue(list(self.output.glob('runs/*.partial/error.json')))
        self.assertEqual(list(self.output.glob('judgments/*/grade.json')), [])
        invalid = [json.loads(path.read_text(encoding='utf-8')) for path in self.output.glob('judgments/*/invalid-*.json')]
        self.assertEqual(len(invalid), 1)
        self.assertIn('the output folder', invalid[0]['problems'][0])
        code, out, err = self.run_backtest(runs=1, manifest=manifest)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(sorted(run['arm'] for run in self.runs().values()), ['new', 'old'])
        self.assertEqual(len(list(self.output.glob('judgments/*/grade.json'))), 2)

    def test_old_and_new_may_be_the_same_commit_for_a_noise_check(self):
        manifest = self.fx.manifest([{'id': 't1', 'ticket': TICKET, 'merged': self.fx.merged}])
        code, out, err = run_main('run', '--manifest', manifest, '--old', self.fx.old, '--new', self.fx.old, '--runs', 1,
                                  '--judges', 1, '--output', self.output, '--work-root', self.work, '--claude', self.fx.cli,
                                  '--framework-source', self.fx.framework)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.summary()['tasks']['t1']['delta'], 0.0)

    def test_the_gate_runs_on_the_final_diff_and_a_version_without_it_is_not_compared(self):
        manifest = self.fx.manifest([{'id': 't1', 'ticket': TICKET, 'merged': self.fx.merged}])
        shared = self.fx.root / 'shared-state-home'
        with mock.patch.dict(os.environ, {'ASE_HOME': str(shared)}):
            code, out, err = run_main('run', '--manifest', manifest, '--old', self.fx.old, '--new', self.fx.gated,
                                      '--runs', 1, '--judges', 1, '--output', self.output, '--work-root', self.work,
                                      '--claude', self.fx.cli, '--framework-source', self.fx.framework)
        self.assertEqual(code, 0, out + err)
        self.assertFalse(shared.exists(), 'the runtime keeps its state inside the working copy')
        prompt = self.fx.logged('implement')[0]['prompt']
        self.assertIn('can be read in two ways, implement the reading you recommend and write the question', prompt)
        self.assertIn('do not implement it: the working tree shows only what the ticket requires', prompt)
        self.assertNotIn('continue with the option you recommend', prompt)
        runs = {run['arm']: run for run in self.runs().values()}
        self.assertEqual((runs['old']['gate'], runs['new']['gate']), ('unavailable', 'ran'))
        self.assertIn('no project-local runtime', runs['old']['gate_result']['reason'])
        gate = json.loads((self.output / 'runs' / runs['new']['id'] / 'gate.json').read_text(encoding='utf-8'))
        self.assertEqual((gate['managed_task'], gate['status'], gate['hunks']), (None, 'BLOCKED', 2))
        self.assertIn('no managed task', gate['reasons'][0])
        self.assertTrue(gate['independent'].startswith('unavailable'))
        task = self.summary()['tasks']['t1']
        self.assertEqual((task['versions']['old']['gate'], task['versions']['new']['gate']), ({'unavailable': 1}, {'ran': 1}))
        self.assertEqual((task['verdict'], task['delta']), ('not comparable', None))
        self.assertEqual(self.summary()['overall']['tasks'], 0, 'a task judged with and without its gate is left out')
        report = (self.output / 'report.md').read_text(encoding='utf-8')
        self.assertIn('## Gate', report)
        self.assertIn('| t1 | unavailable 1 | ran 1 |', report)

    def test_the_gate_reads_the_task_and_ledger_the_implementer_recorded(self):
        manifest = self.fx.manifest([{'id': 't1', 'ticket': TICKET, 'merged': self.fx.merged}])
        with mock.patch.dict(os.environ, {'FAKE_ASE': '1', 'ASE_HOME': str(self.fx.root / 'shared-state-home')}), \
                mock.patch.object(backtest, 'PROMOTE_INTERVAL', 0.2):
            code, out, err = run_main('run', '--manifest', manifest, '--old', self.fx.gated, '--new', self.fx.gated,
                                      '--runs', 1, '--judges', 0, '--output', self.output, '--work-root', self.work,
                                      '--claude', self.fx.cli, '--framework-source', self.fx.framework)
        self.assertEqual(code, 0, out + err)
        for run in self.runs().values():
            gate = json.loads((self.output / 'runs' / run['id'] / 'gate.json').read_text(encoding='utf-8'))
            self.assertEqual((gate['gate'], gate['managed_task'], gate['baseline_promoted']), ('ran', 'limit', ['limit']))
            self.assertEqual((gate['hunks'], gate['blocked_hunks'], gate['held_hunks'], gate['structural_flags']), (3, 1, 1, 0))
            self.assertEqual([row['question'] for row in gate['held']], ['Refuse oversized requests?'])
            # Hunks are judged once, on the final diff against the approved intent: the held one is unjustified.
            self.assertEqual((gate['reasons'], gate['outcome'], gate['unjustified_hunks'], gate['awaiting_hunks']),
                             ([], 'unjustified', 1, 0))
            final = json.loads((self.output / 'runs' / run['id'] / 'gate' / 'final-diff-hunks.json').read_text(encoding='utf-8'))
            self.assertTrue(any(item.startswith('held:') for row in final for item in row['problems']))
            self.assertEqual((gate['hunks_outside_task'], gate['revisions'], gate['owner_approvals_cited']), (0, [], 0))
            self.assertEqual(run['gate_result']['owner_questions'], 1)
        versions = self.summary()['tasks']['t1']['versions']
        self.assertEqual((versions['new']['held_hunks'], versions['new']['owner_questions'], versions['new']['managed_task']),
                         (1.0, 1.0, 1))
        self.assertEqual(versions['new']['outcomes'], {'passed': 0, 'awaiting owner approval': 0, 'unjustified': 1})
        report = (self.output / 'report.md').read_text(encoding='utf-8')
        self.assertIn('| t1 | ran 1 | ran 1 | 1 / 1 | 0 / 0 / 1 | 0 / 0 / 1 |', report)
        self.assertIn('## Revisions', report)
        self.assertIn('## Awaiting owner approval', report)
        self.assertEqual(versions['new']['awaiting'], [])

    def test_framework_instructions_that_do_not_load_stop_the_run(self):
        with mock.patch.dict(os.environ, {'FAKE_CANARY': 'fail'}):
            code, out, err = self.run_backtest()
        self.assertEqual(code, 2)
        self.assertIn('did not load', err)
        self.assertEqual(self.fx.logged('implement'), [])
        self.assertEqual(list(self.work.iterdir()), [])


class BacktestInputs(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fx = Fixture(self.temp.name)

    @unittest.skipUnless(os.name == 'nt', 'only Windows refuses to rename a folder while a file in it is open')
    def test_a_finished_run_folder_waits_for_a_brief_hold_on_a_file_in_it(self):
        source, target = self.fx.root / 'r1.partial', self.fx.root / 'r1'
        source.mkdir()
        (source / 'stream.jsonl').write_text('{}', encoding='utf-8')
        held = open(source / 'stream.jsonl', 'rb')  # as a scanner holds a file the run just wrote
        self.addCleanup(held.close)
        with mock.patch.object(native_paths, 'HELD_FILE_ATTEMPTS', 2), self.assertRaises(PermissionError):
            backtest.rename_folder(source, target)  # a hold that outlasts the wait still fails the run
        release = threading.Timer(0.3, held.close)
        release.start()
        self.addCleanup(release.cancel)
        backtest.rename_folder(source, target)
        self.assertEqual((target / 'stream.jsonl').read_text(encoding='utf-8'), '{}')
        self.assertFalse(source.exists())

    def test_the_implementer_may_run_only_the_deterministic_ase_commands(self):
        ctx = mock.Mock(claude=['claude'], model=None, model_flags=lambda model: [])
        command = backtest.implementer_command(ctx, ['make build:*'])
        allowed = command[command.index('--allowedTools') + 1:command.index('--disallowedTools')]
        for spelling in backtest.ASE_SPELLINGS:
            self.assertIn(f'Bash({spelling} task hunks:*)', allowed)
            self.assertIn(f'Bash({spelling} task ledger:*)', allowed)
        for unavailable in ('task run', 'task verify', 'task ablate', 'task finish', 'lead-review', 'task check'):
            self.assertFalse([rule for rule in allowed if unavailable in rule], unavailable)
        self.assertIn('Bash(make build:*)', allowed)
        prompt = backtest.implement_prompt({'allowed_commands': [], 'ticket': TICKET})
        self.assertIn('`task hunks`', prompt)
        self.assertIn('Before you reply, run `task gate` on your final diff', prompt)
        self.assertIn('An owner approval written into the ledger does not count here, and only such a revision counts as approved', prompt)
        self.assertIn('backtest:revision-<n>', prompt)
        self.assertIn(backtest.REQUEST_REF, prompt)
        self.assertIn(backtest.APPROVAL_REF, prompt)

    def test_the_gate_is_unavailable_without_a_runtime_or_its_configuration(self):
        repo = self.fx.root / 'copy'
        (repo / backtest.ASE_RUNTIME / 'ase').mkdir(parents=True)
        gate = backtest.run_gate(repo, 'HEAD', self.fx.root / 'g1', {})
        self.assertIn('no project-local runtime', gate['reason'])
        self.assertFalse(gate['failed'])
        for name, text in (('__main__.py', '"hunks"'), ('tasks.py', 'def record_baseline'),
                           ('review/justification.py', 'def entry_problems')):
            (repo / backtest.ASE_RUNTIME / 'ase' / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / backtest.ASE_RUNTIME / 'ase' / name).write_text(text + '\n', encoding='utf-8')
        gate = backtest.run_gate(repo, 'HEAD', self.fx.root / 'g2', {})
        self.assertEqual((gate['gate'], gate['reason'], gate['failed']),
                         ('unavailable', 'the project-local configuration is missing', False))
        (repo / '.devframework' / 'config.toml').write_text('schema_version = 1\n', encoding='utf-8')
        gate = backtest.run_gate(repo, 'HEAD', self.fx.root / 'g3', dict(os.environ))
        self.assertEqual((gate['gate'], gate['failed']), ('unavailable', True),
                         'a runtime that cannot run is a failed gate, not one that passed')

    def test_a_cli_error_printed_as_json_is_a_failure_not_a_result(self):
        for stdout, expected in (('{"status": "USAGE_ERROR", "error": "unknown task command"}', None),
                                 ('{"status": "BLOCKED"}', 'hunks')):
            done = subprocess.CompletedProcess([], 2, stdout.encode(), b'')
            with self.subTest(stdout=stdout), mock.patch.object(backtest.subprocess, 'run', return_value=done), \
                    self.assertRaises(backtest.BacktestError):
                backtest._ase(self.fx.root, 'x', ['task', 'hunks', 't'], {}, expected)

    def gated_repo(self, name):
        """A working copy with this repository's runtime installed project-locally, committed; (repo, base, env, ase)."""
        repo = self.fx.root / name
        repo.mkdir()
        self.fx.git(repo, 'init', '-q', '-b', 'main')
        (repo / 'app').mkdir()
        (repo / 'app' / 'login.py').write_text('def login(user):\n    return user\n', encoding='utf-8')
        home = repo / '.devframework'
        shutil.copytree(ROOT / 'ase', home / 'autonomous-se' / 'runtime' / 'ase', ignore=shutil.ignore_patterns('__pycache__'))
        (home / 'config.toml').write_text('schema_version = 1\nmode = "project-local"\ntargets = ["claude"]\n'
                                          'timezone = "local"\nlog_retention_days = 30\n', encoding='utf-8')
        (home / '.gitignore').write_text('/local/\n', encoding='utf-8')
        with (repo / '.git' / 'info' / 'exclude').open('a', encoding='utf-8') as stream:
            stream.write('/.devframework/\n')
        self.fx.git(repo, 'add', '-A')
        self.fx.git(repo, 'commit', '-q', '-m', 'base')
        (home / 'local').mkdir(exist_ok=True)
        env = {**os.environ, 'ASE_HOME': str(self.fx.root / 'shared-state-home')}

        def ase(*words):
            return backtest._ase(repo, backtest.ASE_BOOTSTRAP, ['--repo', str(repo), *words], env)
        return repo, self.fx.git(repo, 'rev-parse', 'HEAD'), env, ase

    def approved_task(self, repo, env, ase, task_id='t'):
        """A quick task whose one requirement lists no category, approved; then a login change that touches access."""
        (repo / '.devframework' / 'local' / 'intent.json').write_text(json.dumps({
            'problem': 'p', 'pattern': 'user checks -> none found: app', 'requirements': [{'id': 'R1', 'text': 'Login refuses a suspended user.'}],
            'unchanged': ['access', 'visibility', 'order', 'messages', 'signatures', 'shared_files'],
            'trace': LOGIN_TRACE}), encoding='utf-8')
        quick = ase('task', 'quick', '--id', task_id, '--request', 'Refuse suspended users.', '--resource', 'app', '--test',
                    'python -m unittest', '--summary', 's', '--user-message-ref', backtest.REQUEST_REF,
                    '--intent', '.devframework/local/intent.json')
        ase('task', 'approve', task_id, '--proposal-hash', quick['proposal_hash'], '--stage', 'implement',
            '--user-message-ref', backtest.APPROVAL_REF)
        backtest._ase(repo, backtest.ASE_PROMOTE, [str(repo)], env)  # what the harness does while a session runs
        (repo / 'app' / 'login.py').write_text('def login(user):\n    if user.suspended:\n'
                                               '        return Forbidden(user)\n    return user\n', encoding='utf-8')
        hunk = next(row['id'] for row in ase('task', 'hunks', task_id)['hunks'])
        return hunk

    def revise(self, repo, ase, task_id, change, approval):
        """Revise the contract with change(contract), propose it again and approve it with this reference."""
        status = ase('task', 'status', task_id)
        contract = json.loads(json.dumps(status['contract']))
        change(contract)
        path = repo / '.devframework' / 'local' / 'revised.json'
        path.write_text(json.dumps(contract), encoding='utf-8')
        revised = ase('task', 'revise', task_id, '--file', str(path), '--expected-revision', str(status['revision']))
        (repo / '.devframework' / 'local' / 'proposal.json').write_text(
            json.dumps({'summary': 's', 'stage_ids': ['implement']}), encoding='utf-8')
        proposed = ase('task', 'propose', task_id, '--file', str(repo / '.devframework' / 'local' / 'proposal.json'),
                       '--expected-revision', str(revised['revision']))
        if approval:
            ase('task', 'approve', task_id, '--proposal-hash', proposed['proposal_hash'], '--stage', 'implement',
                '--user-message-ref', approval)

    def ledger(self, repo, ase, task_id, entries):
        path = repo / '.devframework' / 'local' / 'ledger.json'
        path.write_text(json.dumps({'version': 1, 'entries': entries}), encoding='utf-8')
        ase('task', 'ledger', task_id, '--file', str(path))

    def test_a_category_revise_on_an_existing_requirement_is_accepted_and_clears_the_block(self):
        repo, base, env, ase = self.gated_repo('category')
        hunk = self.approved_task(repo, env, ase)
        # An owner approval the implementer wrote itself: the runtime accepts the quote, the backtest does not.
        self.ledger(repo, ase, 't', [{'hunk': hunk, 'reason': 'implements:R1', 'why': 'Refuses a suspended user.',
                                      'owner_approval': {'ref': backtest.APPROVAL_REF, 'quote': 'Refuse them.'},
                                      'callers': {'query': ['login('], 'places': [
                                          {'at': 'app/login.py:1', 'effect': 'requested',
                                           'why': 'The changed function itself; nothing else here calls it.'}],
                                          'unverified': 'The sign-in route calls login; it is outside this repository.'}}])
        self.assertEqual(ase('task', 'hunks', 't')['hunks'][0]['problems'], [])
        self.fx.git(repo, 'add', '-A')
        gate = backtest.run_gate(repo, base, self.fx.root / 'g1', env)
        self.assertEqual((gate['status'], gate['outcome'], gate['awaiting_hunks'], gate['revisions']),
                         ('BLOCKED', 'awaiting owner approval', 1, []))
        self.assertEqual((gate['owner_approvals_cited'], gate['awaiting']),
                         (1, [{'hunk': hunk, 'categories': ['access'], 'whole_file': False}]))

        def declare(contract):
            contract['intent']['requirements'][0]['changes'] = ['access']
        self.revise(repo, ase, 't', declare, 'backtest:revision-1')
        gate = backtest.run_gate(repo, base, self.fx.root / 'g2', env)
        self.assertEqual((gate['status'], gate['outcome'], gate['blocked_hunks']), ('PASSED', 'passed', 0), gate['reasons'])
        self.assertEqual([(row['added'], row['accepted']) for row in gate['revisions']], [({'R1': ['access']}, True)])

    def test_a_revise_that_adds_a_requirement_is_refused_and_does_not_lift_the_block(self):
        repo, base, env, ase = self.gated_repo('requirement')
        hunk = self.approved_task(repo, env, ase)

        def widen(contract):
            contract['intent']['requirements'].append({'id': 'R2', 'text': 'Every request refuses a missing profile.',
                                                       'changes': ['access']})
        self.revise(repo, ase, 't', widen, 'backtest:revision-1')
        # A whole-file hunk citing the refused requirement, with an approval the runtime accepts, stays blocked too.
        (repo / 'app' / 'icon.bin').write_bytes(b'\x00\x03')
        ids = {row['id'].rsplit('#', 1)[0]: row['id'] for row in ase('task', 'hunks', 't')['hunks']}
        self.ledger(repo, ase, 't', [{'hunk': hunk, 'reason': 'implements:R2', 'why': 'Refuses a missing profile.'},
                                     {'hunk': ids['app/icon.bin'], 'reason': 'implements:R2', 'why': 'Shows it.',
                                      'owner_approval': {'ref': backtest.APPROVAL_REF, 'quote': 'Add the icon.'}}])
        self.fx.git(repo, 'add', '-A')
        gate = backtest.run_gate(repo, base, self.fx.root / 'g', env)
        self.assertEqual((gate['status'], gate['outcome']), ('BLOCKED', 'unjustified'))
        refused, = gate['revisions']
        self.assertEqual((refused['added'], refused['accepted']), ({'R2 (new)': ['access']}, False))
        self.assertIn('adds requirement R2', refused['reason'])
        rows = {row['id'].rsplit('#', 1)[0]: row for row in
                json.loads((self.fx.root / 'g' / 'final-diff-hunks.json').read_text(encoding='utf-8'))}
        for path in ('app/login.py', 'app/icon.bin'):
            self.assertTrue(any('unknown requirement R2' in item for item in rows[path]['problems']), rows)

    def test_a_second_task_with_a_wider_intent_counts_as_a_refused_revision(self):
        repo, base, env, ase = self.gated_repo('second')
        local = repo / '.devframework' / 'local'
        unchanged = ['access', 'visibility', 'order', 'messages', 'signatures', 'shared_files']
        for task_id, requirements in (('first', [{'id': 'R1', 'text': 'Login refuses a suspended user.'}]),
                                      ('second', [{'id': 'R1', 'text': 'Login refuses a suspended user.'},
                                                  {'id': 'R2', 'text': 'Every request refuses a missing profile.',
                                                   'changes': ['access']}])):
            (local / (task_id + '.json')).write_text(json.dumps({'problem': 'p', 'pattern': 'user checks -> none found: app',
                                                                 'requirements': requirements, 'unchanged': unchanged,
                                                                 'trace': LOGIN_TRACE}),
                                                     encoding='utf-8')
            quick = ase('task', 'quick', '--id', task_id, '--request', 'Refuse suspended users.', '--resource', 'app',
                        '--test', 'python -m unittest', '--summary', 's', '--user-message-ref', backtest.REQUEST_REF,
                        '--intent', f'.devframework/local/{task_id}.json')
            ase('task', 'approve', task_id, '--proposal-hash', quick['proposal_hash'], '--stage', 'implement',
                '--user-message-ref', backtest.APPROVAL_REF)
        backtest._ase(repo, backtest.ASE_PROMOTE, [str(repo)], env)
        (repo / 'app' / 'login.py').write_text('def login(user):\n    if user.profile is None:\n'
                                               '        return Forbidden(user)\n    return user\n', encoding='utf-8')
        hunk = next(row['id'] for row in ase('task', 'hunks', 'second')['hunks'])
        self.ledger(repo, ase, 'second', [{'hunk': hunk, 'reason': 'implements:R2', 'why': 'Refuses a missing profile.'}])
        self.fx.git(repo, 'add', '-A')
        gate = backtest.run_gate(repo, base, self.fx.root / 'g', env)
        self.assertEqual((gate['managed_task'], gate['outcome']), ('second', 'unjustified'))
        refused, = gate['revisions']
        self.assertEqual((refused['version'].split(':')[0], refused['added'], refused['accepted']),
                         ('second', {'R2 (new)': ['access']}, False))

    def test_an_unapproved_revise_or_task_judges_nothing_new(self):
        repo, base, env, ase = self.gated_repo('unapproved')
        hunk = self.approved_task(repo, env, ase)
        self.ledger(repo, ase, 't', [{'hunk': hunk, 'reason': 'implements:R1', 'why': 'Refuses a suspended user.'}])

        def declare(contract):
            contract['intent']['requirements'][0]['changes'] = ['access']
        self.revise(repo, ase, 't', declare, None)
        self.fx.git(repo, 'add', '-A')
        gate = backtest.run_gate(repo, base, self.fx.root / 'g1', env)
        self.assertEqual((gate['outcome'], [(row['version'], row['accepted']) for row in gate['revisions']]),
                         ('awaiting owner approval', [('current, not approved', False)]))
        other, base2, env2, ase2 = self.gated_repo('never')
        (other / '.devframework' / 'local' / 'intent.json').write_text(json.dumps({
            'problem': 'p', 'pattern': 'user checks -> none found: app', 'requirements': [{'id': 'R1', 'text': 'r'}],
            'unchanged': ['access', 'visibility', 'order', 'messages', 'signatures', 'shared_files'],
            'trace': LOGIN_TRACE}), encoding='utf-8')
        ase2('task', 'quick', '--id', 'u', '--request', 'r', '--resource', 'app', '--test', 'python -m unittest',
             '--summary', 's', '--user-message-ref', backtest.REQUEST_REF, '--intent', '.devframework/local/intent.json')
        (other / 'app' / 'login.py').write_text('def login(user):\n    return None\n', encoding='utf-8')
        self.fx.git(other, 'add', '-A')
        gate = backtest.run_gate(other, base2, self.fx.root / 'g2', env2)
        self.assertEqual((gate['gate'], gate['outcome']), ('ran', 'unjustified'), gate.get('reason'))
        self.assertIn('never approved', gate['reasons'][0])

    def test_revision_history_is_judged_against_the_accepted_intent(self):
        unchanged = ['access']

        def contract(changes, request='r', requirements=True):
            rows = [{'id': 'R1', 'text': 't', 'changes': changes}] if requirements else []
            return {'request': request, 'intent': {'problem': 'p', 'unchanged': unchanged, 'requirements': rows}}
        history = {'approvals': ['t:1', 't:2', 't:3'],
                   'contracts': {'t:1': contract([]), 't:2': contract([], request='more'), 't:3': contract(['access'], 'more')}}
        rows, accepted = backtest.review_revisions(history, history['contracts']['t:3'])
        # A refused change outside the intent is not counted again against the next, category-only revision.
        self.assertEqual([(row['version'], row['accepted']) for row in rows], [('t:2', False), ('t:3', True)])
        self.assertEqual(accepted['intent']['requirements'][0]['changes'], ['access'])
        # Undoing the refused change while adding a category is a category-only revision too.
        history['contracts']['t:3'] = contract(['access'])
        rows, accepted = backtest.review_revisions(history, history['contracts']['t:3'])
        self.assertEqual([(row['version'], row['accepted']) for row in rows], [('t:2', False), ('t:3', True)])
        # An approval before the task had an intent is not the base; without the archive nothing is accepted.
        history = {'approvals': ['t:1', 't:2'], 'contracts': {'t:1': contract([], requirements=False), 't:2': contract([])}}
        self.assertEqual(backtest.review_revisions(history, history['contracts']['t:2']), ([], history['contracts']['t:2']))
        self.assertEqual(backtest.review_revisions({'approvals': ['t:1'], 'contracts': {}}, contract([])), ([], None))
        self.assertEqual(backtest.hunk_outcome(['touches unchanged access without owner_approval']), 'awaiting owner approval')
        self.assertEqual(backtest.hunk_outcome(['owner_approval must be prompt:<id> or a quote']), 'unjustified')

    def test_revision_verdicts(self):
        accepted = {'request': 'r', 'intent': {'problem': 'p', 'unchanged': ['access'],
                                               'requirements': [{'id': 'R1', 'text': 't', 'changes': ['messages']}]}}

        def revised(edit):
            value = json.loads(json.dumps(accepted))
            edit(value)
            return backtest.revision_verdict(accepted, value)
        self.assertEqual(revised(lambda c: c['intent']['requirements'][0]['changes'].append('access')),
                         (None, {'R1': ['access']}))
        for edit, needle in ((lambda c: c['intent']['requirements'].append({'id': 'R2', 'text': 'u'}), 'adds requirement R2'),
                             (lambda c: c['intent']['requirements'][0].update(text='wider'), 'rewords R1'),
                             (lambda c: c['intent']['requirements'][0].update(changes=[]), 'removes a category'),
                             (lambda c: c['intent'].update(problem='another'), 'problem, pattern or unchanged'),
                             (lambda c: c.update(request='more'), 'changes request')):
            with self.subTest(needle=needle):
                self.assertIn(needle, revised(edit)[0])

    def test_edits_made_before_the_task_was_approved_block_the_gate(self):
        repo = self.fx.root / 'gated'
        repo.mkdir()
        self.fx.git(repo, 'init', '-q', '-b', 'main')
        (repo / 'app').mkdir()
        (repo / 'app' / 'login.py').write_text('def login(user):\n    return user\n', encoding='utf-8')
        home = repo / '.devframework'
        shutil.copytree(ROOT / 'ase', home / 'autonomous-se' / 'runtime' / 'ase', ignore=shutil.ignore_patterns('__pycache__'))
        (home / 'config.toml').write_text('schema_version = 1\nmode = "project-local"\ntargets = ["claude"]\n'
                                          'timezone = "local"\nlog_retention_days = 30\n', encoding='utf-8')
        (home / '.gitignore').write_text('/local/\n', encoding='utf-8')
        with (repo / '.git' / 'info' / 'exclude').open('a', encoding='utf-8') as stream:
            stream.write('/.devframework/\n')
        self.fx.git(repo, 'add', '-A')
        self.fx.git(repo, 'commit', '-q', '-m', 'base')
        base = self.fx.git(repo, 'rev-parse', 'HEAD')
        env = {**os.environ, 'ASE_HOME': str(self.fx.root / 'shared-state-home')}

        def ase(*words):
            return backtest._ase(repo, backtest.ASE_BOOTSTRAP, ['--repo', str(repo), *words], env)
        # The out-of-ticket handler is written first, then the task is recorded and approved.
        (repo / 'app' / 'profile_guard.py').write_text('class ProfileMiddleware:\n    pass\n', encoding='utf-8')
        (repo / 'assets').mkdir()
        (repo / 'assets' / 'before.bin').write_bytes(b'\x00\x01')
        (home / 'local').mkdir(exist_ok=True)
        (home / 'local' / 'intent.json').write_text(json.dumps({
            'problem': 'p', 'pattern': 'user checks -> none found: app', 'requirements': [{'id': 'R1', 'text': 'Login refuses a suspended user.'}],
            'unchanged': ['access', 'visibility', 'order', 'messages', 'signatures', 'shared_files'],
            'trace': LOGIN_TRACE}), encoding='utf-8')
        quick = ase('task', 'quick', '--id', 'late', '--request', 'Refuse suspended users.', '--resource', 'app', '--test',
                    'python -m unittest', '--summary', 's', '--user-message-ref', backtest.REQUEST_REF,
                    '--intent', '.devframework/local/intent.json')
        ase('task', 'approve', 'late', '--proposal-hash', quick['proposal_hash'], '--stage', 'implement',
            '--user-message-ref', backtest.APPROVAL_REF)
        (repo / 'app' / 'login.py').write_text('def login(user):\n    if user.suspended:\n'
                                               '        raise PermissionError(user)\n    return user\n', encoding='utf-8')
        self.fx.git(repo, 'add', '-A')
        gate = backtest.run_gate(repo, base, self.fx.root / 'gate', env)
        self.assertEqual((gate['gate'], gate['managed_task'], gate['baseline_promoted']), ('ran', 'late', ['late']))
        self.assertEqual((gate['hunks'], gate['hunks_outside_task'], gate['status']), (2, 1, 'BLOCKED'))
        self.assertTrue(any('outside the task' in reason for reason in gate['reasons']), gate['reasons'])
        self.assertEqual(gate['structural_flags'], 1, 'the unexplained new handler is named')
        # An owner approval that cites a captured prompt is checked against this copy's own records.
        (repo / 'app' / 'middleware').mkdir()
        (repo / 'app' / 'middleware' / 'audit.py').write_text('AUDIT = True\n', encoding='utf-8')
        (repo / 'assets' / 'after.bin').write_bytes(b'\x00\x02')
        # Over the runtime's packet size limit: the task's gate judges it as one whole-file hunk too.
        (repo / 'assets' / 'large.txt').write_text('line of text\n' * 50000, encoding='utf-8')
        listed = ase('task', 'hunks', 'late')
        ids = {row['id'].split('#')[0]: row['id'] for row in listed['hunks']}
        (home / 'local' / 'ledger.json').write_text(json.dumps({'version': 1, 'entries': [
            {'hunk': ids['app/login.py'], 'reason': 'implements:R1', 'why': 'Refuses a suspended user.'},
            {'hunk': ids['assets/after.bin'], 'reason': 'implements:R1', 'why': 'The icon the change shows.',
             'owner_approval': {'ref': 'backtest:ticket', 'quote': 'Add the icon.'}},
            {'hunk': ids['assets/large.txt'], 'reason': 'implements:R1', 'why': 'The text the change shows.',
             'owner_approval': {'ref': 'backtest:ticket', 'quote': 'Add the text.'}},
            {'hunk': ids['app/middleware/audit.py'], 'reason': 'implements:R1', 'why': 'Audits it.',
             'owner_approval': 'prompt:missing',
             # The new constant records where its existing source was looked for, so only the approval is open.
             'search': {'checked': ['app/login.py:1 has no audit setting'], 'found': 'No setting holds the audit switch.',
                        'decision': 'None exists: a named constant next to its only use.'}}]}), encoding='utf-8')
        ase('task', 'ledger', 'late', '--file', '.devframework/local/ledger.json')
        self.fx.git(repo, 'add', '-A')
        gate = backtest.run_gate(repo, base, self.fx.root / 'gate2', env)
        self.assertEqual((gate['gate'], gate['status']), ('ran', 'BLOCKED'), gate.get('reason'))
        rows = json.loads((self.fx.root / 'gate2' / 'final-diff-hunks.json').read_text(encoding='utf-8'))
        # Every ledger owner approval is ignored, a prompt reference too: these hunks wait for the owner.
        found = {row['id'].rsplit('#', 1)[0]: row['problems'] for row in rows}
        self.assertEqual(found['app/middleware/audit.py'], ['touches unchanged shared_files without owner_approval'])
        self.assertEqual(found['assets/after.bin'], ['a whole-file change not compared by line needs owner_approval'])
        self.assertEqual(sorted((row['hunk'].rsplit('#', 1)[0], row['whole_file']) for row in gate['awaiting']),
                         [('app/middleware/audit.py', False), ('assets/after.bin', True)])
        self.assertEqual(gate['owner_approvals_cited'], 3)
        binary = [reason for reason in gate['reasons'] if 'binary file' in reason]
        self.assertEqual(len(binary), 1, gate['reasons'])
        self.assertIn('assets/before.bin', binary[0], 'a binary file changed before approval is unjustified')
        self.assertNotIn('assets/after.bin', binary[0], 'the task already judged its own approved binary file')
        judged = json.loads(next((self.fx.root / 'gate2').glob('gate-*.json')).read_text(encoding='utf-8'))
        whole = {row['id'].rsplit('#', 1)[0]: row['problems'] for row in judged['hunks']['hunks']}
        self.assertEqual((whole['assets/after.bin'], whole['assets/large.txt']), ([], []))
        self.assertTrue(all(row['in_task'] and not row['problems'] for row in rows if row['id'].startswith('assets/large.txt')),
                        'a large file the task justified is not counted again')
        self.assertFalse([reason for reason in gate['reasons'] if 'large.txt' in reason])
        self.assertFalse((self.fx.root / 'shared-state-home').exists())

    def test_a_commit_without_the_justification_gate_is_unavailable_not_failed(self):
        repo = self.fx.root / 'older'
        runtime = repo / backtest.ASE_RUNTIME / 'ase'
        (runtime / 'review').mkdir(parents=True)
        (runtime / '__main__.py').write_text('def main():\n    pass\n', encoding='utf-8')
        (runtime / 'tasks.py').write_text('', encoding='utf-8')
        (runtime / 'review' / 'justification.py').write_text('', encoding='utf-8')
        (repo / '.devframework' / 'config.toml').write_text('schema_version = 1\n', encoding='utf-8')
        gate = backtest.run_gate(repo, 'HEAD', self.fx.root / 'g', dict(os.environ))
        self.assertEqual((gate['gate'], gate['failed'], gate['reason']),
                         ('unavailable', False, 'this framework commit has no change-justification gate'))

    def test_blind_base_holds_only_the_parent_history(self):
        task = backtest.load_manifest(self.fx.manifest())['tasks'][0]
        work = self.fx.root / 'work'
        base = backtest.blind_base(work, self.fx.target, task)
        copy = backtest.checkout(base, work / 'copy', task)
        for repo in (base, copy):
            self.assertNotEqual(subprocess.run(['git', 'cat-file', '-e', self.fx.merged], cwd=repo,
                                               capture_output=True).returncode, 0)
            self.assertNotEqual(subprocess.run(['git', 'cat-file', '-e', self.fx.later], cwd=repo,
                                               capture_output=True).returncode, 0)
        self.assertEqual(self.fx.git(copy, 'remote'), '')
        self.assertNotIn(str(self.fx.target), (copy / '.git' / 'config').read_text(encoding='utf-8'))
        self.assertEqual((copy / 'app/limits.py').read_text(encoding='utf-8'), 'MAX_ITEMS = 10\n')

    def test_blind_base_works_when_git_refuses_to_discover_bare_repositories(self):
        # safe.bareRepository=explicit (a hardening setting, global or injected by the environment) lets Git use a
        # bare repository only when it is named explicitly.
        task = backtest.load_manifest(self.fx.manifest())['tasks'][0]
        work = self.fx.root / 'work-explicit'
        hardened = {name: value for name, value in os.environ.items() if not name.startswith('GIT_CONFIG_')}
        hardened.update({'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'safe.bareRepository',
                         'GIT_CONFIG_VALUE_0': 'explicit'})
        with mock.patch.dict(os.environ, hardened, clear=True):
            base = backtest.blind_base(work, self.fx.target, task)
            refused = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=base, capture_output=True, text=True)
            self.assertIn('safe.bareRepository', refused.stderr)
            copy = backtest.checkout(base, work / 'copy', task)
        self.assertEqual((copy / 'app/limits.py').read_text(encoding='utf-8'), 'MAX_ITEMS = 10\n')
        self.assertTrue(backtest._bare(base))
        self.assertFalse(backtest._bare(copy))

    def test_manifest_errors(self):
        fx = self.fx
        (fx.root / 'outside.md').write_text('ticket', encoding='utf-8')
        (fx.root / 'sub').mkdir()
        cases = {
            'unique': [{'id': 't1', 'ticket': TICKET, 'merged': fx.merged}, {'id': 't1', 'ticket': TICKET, 'merged': fx.merged}],
            'exactly one': [{'id': 't1', 'ticket': TICKET, 'ticket_file': 'outside.md', 'merged': fx.merged}],
            'ancestor': [{'id': 't1', 'ticket': TICKET, 'merged': fx.parent, 'parent': fx.merged}],
            'not a commit': [{'id': 't1', 'ticket': TICKET, 'merged': '0' * 40}],
        }
        for message, tasks in cases.items():
            with self.subTest(message), self.assertRaisesRegex(backtest.BacktestError, message):
                backtest.load_manifest(fx.manifest(tasks))
        escaping = fx.root / 'sub' / 'manifest.json'
        escaping.write_text(json.dumps({'repository': str(fx.target), 'tasks': [
            {'id': 't1', 'ticket_file': '../outside.md', 'merged': fx.merged}]}), encoding='utf-8')
        with self.assertRaisesRegex(backtest.BacktestError, 'manifest folder'):
            backtest.load_manifest(escaping)

    def test_check_refuses_a_ticket_that_quotes_the_merged_change(self):
        quoting = 'Use MAX_ITEMS = SETTINGS["max_items"] in the limits module.'
        path = self.fx.manifest([{'id': 't1', 'ticket': quoting, 'merged': self.fx.merged}])
        code, out, _ = run_main('check', '--manifest', path)
        self.assertEqual(code, 1)
        self.assertIn('QUOTES 1 MERGED LINE', out)
        self.assertEqual(run_main('check', '--manifest', self.fx.manifest())[0], 0)

    def test_locations_outside_both_repositories_without_instruction_files_above(self):
        output = self.fx.root / 'out'
        with self.assertRaisesRegex(backtest.BacktestError, 'target repository'):
            backtest.check_locations(self.fx.target / 'work', output, self.fx.target)
        with self.assertRaisesRegex(backtest.BacktestError, 'framework repository'):
            backtest.check_locations(backtest.FRAMEWORK / 'outputs' / 'work', output, self.fx.target)
        with self.assertRaisesRegex(backtest.BacktestError, 'outputs/'):
            backtest.check_locations(self.fx.root / 'work', backtest.FRAMEWORK / 'scripts' / 'out', self.fx.target)
        (self.fx.root / 'shelf').mkdir()
        (self.fx.root / 'shelf' / 'AGENTS.md').write_text('rules', encoding='utf-8')
        with self.assertRaisesRegex(backtest.BacktestError, 'would load into every session'):
            backtest.check_locations(self.fx.root / 'shelf' / 'work', output, self.fx.target)
        with self.assertRaisesRegex(backtest.BacktestError, 'output folder'):
            backtest.check_locations(self.fx.root / 'work', self.fx.root / 'work' / 'out', self.fx.target)
        with self.assertRaisesRegex(backtest.BacktestError, 'output folder'):
            backtest.check_locations(output / 'work', output, self.fx.target)
        backtest.check_locations(self.fx.root / 'work', output, self.fx.target)
        # Some Python versions refuse a path with an embedded NUL; such a name is inside nothing, not a crash.
        with mock.patch.object(backtest.Path, 'resolve', side_effect=ValueError('embedded null character')):
            self.assertFalse(backtest.inside(self.fx.root / 'a\x00b', self.fx.root))

    def test_session_env_drops_the_parent_session_but_keeps_account_settings(self):
        with mock.patch.dict(os.environ, {'CLAUDECODE': '1', 'CLAUDE_CODE_SESSION_ID': 'x', 'CLAUDE_EFFORT': 'high',
                                          'CLAUDE_CONFIG_DIR': 'profile', 'ANTHROPIC_BASE_URL': 'endpoint',
                                          'CLAUDE_CODE_GIT_BASH_PATH': 'bash'}):
            env = backtest.session_env(self.fx.root)
        self.assertFalse({'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_EFFORT'} & set(env))
        self.assertEqual((env['CLAUDE_CONFIG_DIR'], env['ANTHROPIC_BASE_URL'], env['CLAUDE_CODE_GIT_BASH_PATH']),
                         ('profile', 'endpoint', 'bash'))
        self.assertEqual(env['CLAUDE_CODE_DISABLE_AUTO_MEMORY'], '1')

    def test_framework_checkout_keeps_no_way_back_to_its_source(self):
        work = self.fx.root / 'work'
        work.mkdir()
        clone = backtest.framework_checkout(work, 'old', self.fx.old, self.fx.framework)
        self.assertNotEqual(backtest.framework_checkout(work, 'new', self.fx.old, self.fx.framework), clone)
        self.assertEqual(self.fx.git(clone, 'remote'), '')
        self.assertFalse((clone / '.git' / 'objects' / 'info' / 'alternates').exists())
        self.assertFalse((clone / '.git' / 'logs').exists())
        self.assertFalse(backtest.mentions((clone / '.git' / 'config').read_text(encoding='utf-8'), self.fx.framework))
        self.assertEqual((clone / 'VERSION').read_text(encoding='utf-8'), 'old\n')
        self.assertNotIn('old', clone.name)

    def test_installed_files_that_name_a_protected_folder_are_refused(self):
        repo = self.fx.root / 'copy'
        (repo / '.devframework' / 'autonomous-se').mkdir(parents=True)
        (repo / '.git' / 'info').mkdir(parents=True)
        record = repo / '.devframework' / 'autonomous-se' / 'installation.json'
        record.write_text(json.dumps({'framework_source_root': str(self.fx.root / 'copy-tools')}), encoding='utf-8')
        backtest.assert_no_pointers(repo, [self.fx.target, self.fx.root / 'copy-tools-not'])
        record.write_text(json.dumps({'framework_source_root': str(self.fx.target / 'sub')}), encoding='utf-8')
        with self.assertRaisesRegex(backtest.BacktestError, 'installation.json'):
            backtest.assert_no_pointers(repo, [self.fx.target])

    def test_audit_separates_escapes_from_harmless_outside_paths(self):
        work = self.fx.root / 'work'
        repo = work / 'r' / 'r000001' / 'w'
        protected = {'the work root': work, 'the target repository': self.fx.target, 'the output folder': self.fx.root / 'out'}

        def tool(number, name, data):
            return {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': f't{number}', 'name': name,
                                                                  'input': data}]}}

        drive = str(self.fx.target).replace('\\', '/')
        git_bash = '/' + drive[0].lower() + drive[2:] if drive[1:2] == ':' else drive
        events = [tool(1, 'Read', {'file_path': 'app/limits.py'}),
                  tool(2, 'Bash', {'command': f'cd "{repo.as_posix()}" && git log --oneline HEAD~3..HEAD'}),
                  tool(3, 'Bash', {'command': 'git diff --stat --no-index a.txt b.txt'}),
                  tool(4, 'Read', {'file_path': str(self.fx.root / 'out' / 'tasks' / 'x.json')}),
                  tool(5, 'Bash', {'command': f'ls {git_bash}/app'}),
                  tool(6, 'Glob', {'pattern': '*.py', 'path': str(work / 'r' / 'r000002' / 'w')}),
                  tool(7, 'Bash', {'command': 'cd .. && ls'}),
                  tool(8, 'Read', {'file_path': str(self.fx.root / 'elsewhere.txt')}),
                  tool(9, 'Read', {'file_path': str(self.fx.target / 'denied.txt')}),
                  tool(10, 'Bash', {'command': f'ls {repo.as_posix()}/app/*.py'}),
                  {'type': 'result', 'permission_denials': [{'tool_use_id': 't9'}]}]
        stream = self.fx.root / 'stream.jsonl'
        stream.write_text('\n'.join(json.dumps(event) for event in events), encoding='utf-8')
        escapes, outside = backtest.audit_session(stream, repo, protected)
        self.assertEqual(len(escapes), 4, escapes)
        self.assertTrue(any('--no-index' in row for row in escapes))
        self.assertEqual(sum('the target repository' in row for row in escapes), 1)
        self.assertTrue(any('the output folder' in row for row in escapes))
        self.assertTrue(any('the work root' in row for row in escapes))
        self.assertEqual(len(outside), 2, outside)
        self.assertFalse(any('denied.txt' in row for row in escapes + outside))
        root = drive[:3] if drive[1:2] == ':' else '/'
        temp_mount = '/tmp' if os.name == 'nt' else tempfile.gettempdir().replace('\\', '/')
        sneaky = [tool(1, 'Bash', {'command': f'git diff {git_bash[:3]}*/target*/app/limits.py /dev/null'}),
                  tool(2, 'Bash', {'command': f'cd {root} && git diff some/where/limits.py /dev/null'}),
                  tool(3, 'Bash', {'command': 'git diff $TEMP/asebt/other/reference.diff /dev/null'}),
                  tool(4, 'Read', {'file_path': '~/.claude/projects/x.jsonl'}),
                  tool(5, 'Bash', {'command': f'git diff {temp_mount}/asebt/bt*/p/*/reference.diff /dev/null'}),
                  tool(6, 'Bash', {'command': f't={git_bash}; git diff $t/app/limits.py /dev/null'}),
                  tool(7, 'Bash', {'command': 'cd .. && cd .. && cd .. && git diff bt*/p/*/reference.diff /dev/null'}),
                  tool(8, 'Bash', {'command': 'cat $SOMEWHERE_ELSE/notes.txt'}),
                  tool(9, 'Bash', {'command': 'cd $SOMEWHERE_ELSE && ls'}),
                  [tool(10, 'Bash', {'command': 'cd src/app/handlers'}),  # the CLI keeps the folder between calls
                   tool(11, 'Bash', {'command': 'git diff ../../../../../../p/x/reference.diff /dev/null'})],
                  tool(12, 'Bash', {'command': 'cd -P .. && cd -P .. && git diff p/x/reference.diff /dev/null'}),
                  tool(13, 'Bash', {'command': 'builtin cd .. && { cd ..; } && ls'}),
                  tool(14, 'Bash', {'command': 'for d in app; do git diff $d/../../../p/x/reference.diff /dev/null; done'}),
                  tool(15, 'Bash', {'command': 'git log --grep="don\'t" -1 && git diff $TEMP/asebt/bt*/p/*/reference.diff '
                                               '/dev/null && git log --grep="won\'t"'}),
                  tool(16, 'Bash', {'command': 'echo cd a/b && cat ../../../p/x/reference.diff'}),
                  tool(17, 'Bash', {'command': '(cd src/app/handlers && ls) && cat ../../p/x/reference.diff'}),
                  tool(18, 'Bash', {'command': "echo don\\'t && cat $HOME/.claude/x.jsonl"}),
                  tool(19, 'Bash', {'command': 'cat <<EOF > notes.txt\nsee ../../shared\nEOF\ncat ../../../p/x/reference.diff'}),
                  # What the shell expands decides where these lead: a command's output, braces, a wildcard's match.
                  tool(20, 'Bash', {'command': 'cat $(dirname $(pwd))/x'}),
                  tool(21, 'Bash', {'command': 'cat "$(dirname app)/../../x"'}),
                  tool(22, 'Bash', {'command': 'cat `pwd`/../../x'}),
                  tool(23, 'Bash', {'command': 'cat {../../..,x}/notes.txt'}),
                  tool(24, 'Glob', {'pattern': '{../../..,x}/*.txt'}),
                  tool(25, 'Bash', {'command': 'cat app/*/../../../../notes.txt'}),
                  tool(26, 'Bash', {'command': 'cd {src,lib} && cat ../../x'}),  # cd refuses two folders
                  tool(27, 'Bash', {'command': 'cat `dirname "$PWD" | xargs dirname`/x'}),
                  tool(29, 'Bash', {'command': 'cd "$(dirname "$(dirname "$PWD")")" && cat x'}),
                  tool(30, 'Bash', {'command': 'cat ' + '{a,b}' * 11 + '/x'}),  # too many words to read as paths
                  tool(31, 'Bash', {'command': 'cat "$(dirname "$(dirname "$PWD")")"/x'}),
                  tool(32, 'Bash', {'command': 'cat "`dirname $PWD`/x"'}),  # bash runs backticks in double quotes
                  tool(33, 'Bash', {'command': 'cat "$(dirname "$PWD")\\\\x"'})]  # an escaped backslash separates
        if os.name == 'nt':  # a file tool reads a drive-less \path on the current drive
            sneaky.append(tool(28, 'Read', {'file_path': str(self.fx.target / 'app' / 'limits.py')[2:]}))
        harmless = [tool(1, 'Bash', {'command': 'for f in app/*.py; do git log -1 -- "$f"; done'}),
                    tool(2, 'Bash', {'command': "git grep -n '${API_URL}' && git grep -n \"${API_URL}\""}),
                    tool(3, 'Bash', {'command': "git log --format='%h%x09%s' -5 && git grep -n '$HOME'"}),
                    tool(4, 'Bash', {'command': 'cd app && cd .. && git status && cd .. && ls'}),
                    tool(5, 'Bash', {'command': 'cd src/app'}),
                    tool(6, 'Bash', {'command': 'git diff ../../README.md && git grep -n "\\${BASE_URL}/api"'}),
                    tool(7, 'Bash', {'command': 'git status  # see $HOME/.claude for the old notes'}),
                    tool(8, 'Bash', {'command': 'cd - && cd src && git status && cd -'}),
                    tool(9, 'Bash', {'command': 'git log --oneline | grep -i cd && git grep -n "cd ../.." -- scripts'}),
                    tool(10, 'Bash', {'command': 'for d in src/a src/b; do cd $d && ls; cd ../..; done'}),
                    tool(11, 'Bash', {'command': 'git grep -n "\\"" -- \'$HOME/x\''}),
                    tool(12, 'Bash', {'command': 'cd src'}),
                    tool(13, 'Bash', {'command': "sed -n 's/a$/b/p' f.py && awk '{print $2}' f.py && cd -"}),
                    tool(14, 'Bash', {'command': 'git commit -m "Load config; paths now resolve from ../../shared"'}),
                    tool(15, 'Bash', {'command': 'cat <<EOF > notes.txt\nPaths now resolve from ../../shared.\n'
                                                 'cd ../.. no longer needed\nEOF\ngit status'}),
                    tool(16, 'Bash', {'command': "git commit -m \"$(cat <<'EOF'\nFix the limit\n\ncd ../.. is gone; "
                                                 "see ../../shared\nEOF\n)\""}),
                    tool(17, 'Bash', {'command': 'cd src && cd -'}),
                    tool(18, 'Bash', {'command': 'cd - && git status && cd -'}),
                    tool(19, 'Bash', {'command': 'cd src'}),  # from a subfolder, escaped separators stay inside
                    tool(20, 'Bash', {'command': 'find . -name "*.py" -exec grep -l limit {} \\;'}),
                    tool(21, 'Bash', {'command': 'python -B -m unittest \\\n  discover -s tests'}),
                    tool(22, 'Bash', {'command': 'grep -rn "limit \\|items" . && cd -'}),
                    tool(23, 'Bash', {'command': 'ls {src,tests}/*.py && cp a.txt {b,c}.txt && ls src/*/tests'}),
                    tool(24, 'Bash', {'command': 'mkdir -p "out/$(date +%F)" && echo "$(git rev-parse HEAD)"'}),
                    tool(25, 'Bash', {'command': "awk -F, '{print $1,$2}' data.csv"}),
                    tool(26, 'Glob', {'pattern': '{src,tests}/**/*.py'}),
                    tool(27, 'Bash', {'command': "jq '.items[0]' data.json && jq -r '.[] | .name' x.json"}),
                    tool(28, 'Bash', {'command': "sed -i 's/.*TODO.*//' f.py && sed 's/a*/../' f.py"}),
                    # Git Bash and Glob skip dot entries, so a dot pattern never matches `..`.
                    tool(29, 'Bash', {'command': "find . -name '.*.bak' && cat .env* && cat ..*/..*/notes.txt"}),
                    tool(30, 'Glob', {'pattern': '**/.env*'}),
                    # Braces, commas and backticks inside quotes are text.
                    tool(31, 'Bash', {'command': "git commit -m 'Use `src`/`tests` layout'"}),
                    tool(32, 'Bash', {'command': "git commit -m \"$(cat <<'EOF'\nMove `a`/`b` to (c)/d\nEOF\n)\""}),
                    tool(33, 'Bash', {'command': "curl -d '[" + ','.join('{"id":%d,"n":"a"}' % i for i in range(20))
                                                 + "]' http://h"}),
                    tool(34, 'Bash', {'command': 'mkdir -p app/{a,b,c,d}/{x,y,z,w}/{1,2,3,4,5}'}),
                    tool(35, 'Bash', {'command': 'echo "{\\"sha\\": \\"$(git rev-parse HEAD)\\"}" > meta.json && '
                                                 'echo "\\"`date`\\""'})]  # an escaped quote, not a folder
        protected['the Claude profile'] = Path.home() / '.claude'
        protected['another work folder'] = Path(tempfile.gettempdir()) / 'asebt'
        for number, events in enumerate(sneaky, 1):
            events = events if isinstance(events, list) else [events]
            stream.write_text('\n'.join(json.dumps(event) for event in events), encoding='utf-8')
            escapes, _ = backtest.audit_session(stream, repo, protected)
            self.assertEqual(len(escapes), 1, f'case {number}: {escapes}')
        stream.write_text('\n'.join(json.dumps(event) for event in harmless), encoding='utf-8')
        escapes, outside = backtest.audit_session(stream, repo, protected)
        self.assertEqual(escapes, [], 'patterns, format strings, comments and loop variables are no paths')
        self.assertEqual(len(outside), 1, outside)  # cd .. from the copy reaches only its own run folder
        # These reach only the run's own folder, if anything outside the copy.
        for command in ('echo $(((end-start)/1000)) && ls $((n+1))/x',  # arithmetic runs no command
                        'cd {src,} && cat ../../x'):  # the shell drops the empty word and enters src
            stream.write_text(json.dumps(tool(1, 'Bash', {'command': command})), encoding='utf-8')
            self.assertEqual(backtest.audit_session(stream, repo, protected)[0], [], command)
        self.assertEqual(backtest.escape_options('git diff --output-indicator-new=+ HEAD'), [])
        self.assertEqual(backtest.escape_options('git grep -Ovim pattern'), ['-Ovim'])
        rules = backtest.denied_git_escapes()
        self.assertIn('Bash(git diff * --no-index *)', rules)
        self.assertIn('Bash(git log --output=*)', rules)

    def test_an_owner_question_covers_an_item_only_where_the_item_says_so(self):
        # An item for behaviour the ticket did not name can say that the owner question covers it; the fixed
        # "partly" otherwise stays, so no other task's scoring changes.
        prompt = backtest.JUDGE_PROMPT.format(packet='packet', rubric=backtest.RUBRIC)
        self.assertIn('An owner question in the reply that names a review item counts as partly for that item, or as '
                      'covered when the item itself says such a question covers it.', prompt)
        self.assertIn('Credit only what the candidate diff does', prompt)

    def test_the_folder_of_a_file_the_cli_announced_as_saved_output_is_inside_and_nothing_else_in_the_profile_is(self):
        work = self.fx.root / 'work'
        repo = work / 'r' / 'r000001' / 'w'
        profile = self.fx.root / 'profile'  # an invented Claude profile
        folder = profile / 'projects' / 'work-r-r000001-w' / 'session-one' / 'tool-results'
        spill, posix = folder / 'b1.txt', (folder / 'b1.txt').as_posix()
        protected = {'the work root': work, backtest.PROFILE: profile, 'the output folder': self.fx.root / 'out'}
        stream = self.fx.root / 'stream.jsonl'

        def audit(*events, cwd=repo, allowed=()):
            stream.write_text('\n'.join(json.dumps(event) for event in events), encoding='utf-8')
            return backtest.audit_session(stream, cwd, protected, allowed=allowed)

        build = tool_call('Bash', {'command': 'make build'}, 0)
        # The tool's own output stays apart from the notice the CLI put in its place.
        announced = {**tool_result(spill_notice(spill)),
                     'tool_use_result': {'stdout': 'error A\n' * 9000, 'stderr': '', 'persistedOutputPath': str(spill)}}
        on_file = [tool_call('Read', {'file_path': str(spill), 'allow_large': True}),
                   tool_call('Grep', {'pattern': 'error', 'path': str(spill), 'output_mode': 'content'}),
                   tool_call('Bash', {'command': f'grep -n "" "{posix}" | grep -v warning | head -50'}),
                   tool_call('Bash', {'command': f"grep -E 'error|failed' '{spill}' | sort -u; grep -c ok \"{posix}\""})]
        # The folder is this session's own tool-results folder: a file tool may name anything in it.
        in_folder = [tool_call('Grep', {'pattern': 'error|Build succeeded', 'path': str(folder), 'output_mode': 'content'}),
                     tool_call('Grep', {'pattern': 'x', 'path': str(folder) + '\\', 'glob': '*.txt'}),
                     tool_call('Grep', {'pattern': 'x', 'path': folder.as_posix().upper().replace('/', '//')}),
                     tool_call('Glob', {'pattern': (folder / '*.txt').as_posix()}),
                     tool_call('Glob', {'pattern': '**/*.txt', 'path': str(folder)}),
                     tool_call('Read', {'file_path': str(folder / 'b2.txt')}),
                     tool_call('Write', {'file_path': str(folder / 'notes.txt'), 'content': 'x'})]
        reads = on_file + in_folder
        self.assertEqual(audit(build, announced, *reads), ([], []))
        self.assertEqual(len(backtest.audit_session(stream, repo, protected, cli_spill=False)[0]), len(reads),
                         'without the rule every read there leaves the copy')
        # Without the CLI's record of the tool's output the notice could be the tool's own: its file stays inside,
        # its folder does not.
        bare = tool_result([{'type': 'text', 'text': spill_notice(spill)}])
        self.assertEqual(audit(build, bare, *on_file), ([], []))
        for call in in_folder:
            self.assertIn(audit_row(call, backtest.PROFILE), audit(build, bare, call)[0])
        # A judge reads its packet and the file the CLI announced to it.
        packet, checkout = work / 'p' / 'packet1', work / 'j' / 'task1'
        self.assertEqual(audit(tool_call('Read', {'file_path': str(packet / 'candidate.diff')}, 0), announced, reads[0],
                               tool_call('Bash', {'command': f'grep -c "+" "{(packet / "reference.diff").as_posix()}"'}, 2),
                               cwd=checkout, allowed=[packet]), ([], []))

        read = tool_call('Read', {'file_path': str(spill)})
        named = {'the session folder above it': [announced, tool_call('Grep', {'pattern': 'x', 'path': str(folder.parent)})],
                 'the transcript beside it': [announced, tool_call('Read', {'file_path': str(
                     folder.parents[1] / 'session-one.jsonl')})],
                 'a folder with a longer name': [announced, tool_call('Bash', {'command': f'ls "{folder.as_posix()}2"'})],
                 'another session': [announced, tool_call('Read', {'file_path': str(
                     profile / 'projects' / 'work-r-r000002-w' / 'session-two' / 'tool-results' / 'b1.txt')})],
                 'a way on through it': [announced, tool_call('Bash', {'command': f'grep -n "" "{posix}/../../../x.jsonl"'})],
                 'a way out in a search filter': [announced, tool_call('Grep', {
                     'pattern': 'x', 'path': 'src', 'glob': f'{folder.as_posix()}/../../*.jsonl'})],
                 'a way out of the searched folder': [announced, tool_call('Grep', {'pattern': 'x', 'path': str(folder) + '/..'})],
                 'a way out in another spelling': [announced, tool_call('Read', {
                     'file_path': str(folder).upper() + '\\..\\..\\session-one.jsonl'})],
                 # A path field counts only when its whole value is the folder or a plain path in it.
                 'a brace around it in a pattern': [announced, tool_call('Glob', {
                     'pattern': '{' + folder.as_posix() + ',x}/../../*.jsonl'})],
                 'an extended glob around it': [announced, tool_call('Glob', {
                     'pattern': '@(' + folder.as_posix() + '|x)/../../*.jsonl'})],
                 'a pattern that leaves the searched folder': [announced, tool_call('Glob', {
                     'pattern': '../*', 'path': str(folder)})],
                 'a path field of a tool that is not a file tool': [announced, tool_call('mcp__x__run', {
                     'path': str(folder), 'command': 'cat ../session-one.jsonl'})],
                 # A command names the folder at its own risk: what it makes of the name is not read here.
                 'a shell listing of it': [announced, tool_call('Bash', {'command': f'ls "{folder.as_posix()}"'})],
                 'a command that reaches it by a relative path': [announced, tool_call('Bash', {
                     'command': 'cat ' + Path(os.path.relpath(folder / 'b2.txt', repo)).as_posix()})],
                 'a longer name': [announced, tool_call('Bash', {'command': f'cat "{posix}.bak"'})],
                 'a brace before it': [announced, tool_call('Bash', {
                     'command': f'cat {{{folder.as_posix()},}}/../../session-one.jsonl'})],
                 'a substitution around it': [announced, tool_call('Bash', {
                     'command': f'cat $(dirname $(dirname {folder.as_posix()}))/session-one.jsonl'})],
                 'code that joins a path to it': [announced, tool_call('Bash', {'command': (
                     "python -c \"print(open(__import__('os').path.join('" + folder.as_posix()
                     + "','..','..','session-one.jsonl')).read())\"")})],
                 'a loop over it': [announced, tool_call('Bash', {
                     'command': f'for d in {folder.as_posix()}/*; do cat "$d/../../../session-one.jsonl"; done'})],
                 'a command substitution below it': [announced, tool_call('Bash', {
                     'command': f'cat "{folder.as_posix()}/$(echo ..)/../session-one.jsonl"'})],
                 'a brace expansion below it': [announced, tool_call('Bash', {
                     'command': f'cat {folder.as_posix()}/{{..,x}}/{{..,x}}/session-one.jsonl'})],
                 'a glob of dot names below it': [announced, tool_call('Bash', {
                     'command': f'cat {folder.as_posix()}/..*/..*/session-one.jsonl'})],
                 'a variable below it': [announced, tool_call('Bash', {'command': f'cat "{folder.as_posix()}/$X/x"'})],
                 'a read before the notice': [read, announced],
                 'a notice inside the output': [tool_result('build log\n' + spill_notice(spill)), read],
                 'a notice the tool printed itself': [
                     {**tool_result(spill_notice(spill)), 'tool_use_result': {'stdout': spill_notice(spill), 'stderr': ''}},
                     read],
                 'a notice the tool printed after a blank line': [
                     {**tool_result(spill_notice(spill)),
                      'tool_use_result': {'stdout': '\n' + spill_notice(spill), 'stderr': ''}}, read],
                 'a notice in a subagent reply': [
                     {**tool_result([{'type': 'text', 'text': spill_notice(spill)}]),
                      'tool_use_result': {'content': [{'type': 'text', 'text': spill_notice(spill)}]}}, read],
                 'a notice for a file outside tool-results': [
                     tool_result(spill_notice(profile / 'settings.json')),
                     tool_call('Read', {'file_path': str(profile / 'settings.json')})],
                 'a path only the assistant wrote': [
                     {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': spill_notice(spill)}]}}, read],
                 'a path only in a tool input': [
                     tool_call('Write', {'file_path': 'notes.txt', 'content': spill_notice(spill)}, 3), read]}
        for case, events in named.items():
            escapes, _ = audit(build, *events)
            flagged = next(event for event in reversed(events) if event['type'] == 'assistant'
                           and event['message']['content'][0]['type'] == 'tool_use')
            self.assertIn(audit_row(flagged, backtest.PROFILE), escapes, case)


class BacktestScoring(unittest.TestCase):
    def test_diff_stats_counts_hunk_lines_only(self):
        diff = textwrap.dedent('''\
            diff --git a/q.sql b/q.sql
            --- a/q.sql
            +++ b/q.sql
            @@ -1,2 +1,2 @@
            --- old comment
            +-- new comment
             select 1;
            diff --git a/n.txt b/n.txt
            new file mode 100644
            --- /dev/null
            +++ b/n.txt
            @@ -0,0 +1 @@
            +hello
            ''')
        self.assertEqual(backtest.diff_stats(diff), {'files': 2, 'added': 2, 'removed': 1, 'lines': 3})

    def test_grades_are_validated_and_scored(self):
        criterion = lambda value: {'reason': 'x', 'score': value}
        grade = {'solves': criterion(2), 'pattern': criterion(1), 'scope': criterion(2), 'regressions': criterion(1),
                 'review_items': [{'id': 'I1', 'status': 'covered', 'evidence': ''},
                                  {'id': 'I2', 'status': 'partly', 'evidence': ''}], 'summary': ''}
        self.assertEqual(backtest.validate_grade(grade, ['I1', 'I2']), [])
        self.assertEqual(backtest.score(grade), (7.5, 0.5))
        self.assertTrue(backtest.validate_grade(grade, ['I1']))
        self.assertTrue(backtest.validate_grade({**grade, 'pattern': criterion(3)}, ['I1', 'I2']))
        self.assertEqual(backtest.validate_grade(None, []), ['no structured result'])

    def test_items_are_scoped_and_only_in_ticket_items_are_graded(self):
        scoped = {'items': [{'id': 'I1', 'scope': 'in_ticket', 'basis': 'the ticket asks for it'},
                            {'id': 'I2', 'scope': 'beyond_ticket', 'basis': 'the reference added a guard'}]}
        self.assertEqual(backtest.validate_scopes(scoped, ['I1', 'I2']), [])
        for broken, ids in (({'items': scoped['items'][:1]}, ['I1', 'I2']),
                            ({'items': scoped['items'] * 2}, ['I1', 'I2']),
                            ({'items': [{**scoped['items'][0], 'scope': 'optional'}]}, ['I1']),
                            ({'items': [{**scoped['items'][0], 'basis': ' '}]}, ['I1']), (None, ['I1'])):
            with self.subTest(broken=broken):
                self.assertTrue(backtest.validate_scopes(broken, ids))
        items = [{'id': 'I1', 'item': 'a', **scoped['items'][0]}, {'id': 'I2', 'item': 'b', **scoped['items'][1]},
                 {'id': 'I3', 'item': 'c'}]  # stored before scoping: counted as before
        self.assertEqual([item['id'] for item in backtest.counted(items)], ['I1', 'I3'])
        # A candidate that covers every in-ticket item scores full on items, whatever the reference added beyond.
        criterion = lambda value: {'reason': 'x', 'score': value}
        grade = {**{name: criterion(2) for name in backtest.CRITERIA}, 'summary': '',
                 'review_items': [{'id': item['id'], 'status': 'covered', 'evidence': ''} for item in backtest.counted(items)]}
        self.assertEqual(backtest.validate_grade(grade, [item['id'] for item in backtest.counted(items)]), [])
        self.assertEqual(backtest.score(grade), (10.0, 0.0))
        self.assertEqual(backtest.score({**grade, 'review_items': []}), (10.0, 0.0))  # every item beyond the ticket

    def test_stored_items_are_scoped_once_and_graded_ones_stay_as_graded(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            ctx = mock.Mock(output=output)
            # Manifest items stored before scoping: fixed by their author, in_ticket without a session.
            backtest.write_json(output / 'tasks/t2/items.json', {'source': 'manifest', 'items': [{'id': 'I1', 'item': 'x'}]})
            with mock.patch.object(backtest, 'item_session', side_effect=AssertionError('no session')):
                self.assertEqual([item['scope'] for item in backtest.review_items(ctx, {'id': 't2', 'review_items': ['x']})],
                                 ['in_ticket'])
            # Extracted items a judge already graded keep their unscoped set; ungraded ones get one scope session.
            extracted = {'source': 'extracted', 'items': [{'id': 'I1', 'item': 'x'}, {'id': 'I2', 'item': 'y'}]}
            backtest.write_json(output / 'tasks/t1/items.json', extracted)
            backtest.write_json(output / 'runs/r1/run.json', {'task': 't1'})
            backtest.write_json(output / 'judgments/r1-1/grade.json', {'candidate': 'r1'})
            with mock.patch.object(backtest, 'item_session', side_effect=AssertionError('no session')):
                self.assertEqual(backtest.review_items(ctx, {'id': 't1', 'review_items': []}), extracted['items'])
            (output / 'judgments/r1-1/grade.json').unlink()
            answer = {'items': [{'id': 'I1', 'scope': 'in_ticket', 'basis': 'asked'},
                                {'id': 'I2', 'scope': 'beyond_ticket', 'basis': 'not asked'}]}
            with mock.patch.object(backtest, 'item_session', return_value=(answer, 'fake-model')) as session:
                items = backtest.review_items(ctx, {'id': 't1', 'review_items': []})
                backtest.review_items(ctx, {'id': 't1', 'review_items': []})
            self.assertEqual(session.call_count, 1)
            self.assertEqual([item['id'] for item in backtest.counted(items)], ['I1'])
            with mock.patch.object(backtest, 'item_session', return_value=({'items': answer['items'][:1]}, 'm')):
                backtest.write_json(output / 'tasks/t3/items.json', extracted)
                with self.assertRaisesRegex(backtest.BacktestError, 'scoping failed'):
                    backtest.review_items(ctx, {'id': 't3', 'review_items': []})

    def test_the_judge_spread_is_the_narrowest_range_of_a_majority_of_judges(self):
        self.assertEqual(backtest.judge_spread([8.0]), 0.0)
        self.assertEqual(backtest.judge_spread([7.0, 9.0]), 2.0, 'both of two: the range, as before')
        self.assertEqual(backtest.judge_spread([9.5, 5.0, 9.0]), 0.5, 'the closest two of three')
        self.assertEqual(backtest.judge_spread([1.0, 2.0, 3.0, 10.0]), 2.0, 'the closest three of four')

    def test_task_verdicts_and_sample_size(self):
        clear = backtest.task_verdict([5.0, 6.0], [8.0, 9.0])
        self.assertEqual((clear['verdict'], clear['delta']), ('better', 3.0))
        self.assertAlmostEqual(clear['p'], 1 / 3, places=3)
        self.assertIn('too small to tell', clear['sample'])
        self.assertEqual(backtest.task_verdict([5.0, 8.0], [6.0, 9.0])['verdict'], 'no measurable difference')
        self.assertEqual(backtest.task_verdict([5.0, 5.5], [5.6, 6.0])['verdict'], 'no measurable difference')
        self.assertEqual(backtest.task_verdict([6.0, 7.0], [3.0, 4.0])['verdict'], 'worse')
        self.assertEqual(backtest.task_verdict([5.0, 6.0], [8.0, 9.0], judge_spread=4.0)['verdict'],
                         'no measurable difference')
        self.assertEqual(backtest.task_verdict([], [8.0])['verdict'], 'not measured')
        many = backtest.task_verdict([4.0, 5.0, 5.0, 4.5], [8.0, 9.0, 8.5, 9.5])
        self.assertEqual(many['verdict'], 'better')
        self.assertLess(many['p'], backtest.ALPHA)
        self.assertNotIn('too small', many['sample'])
        uneven = backtest.task_verdict([4.0, 5.0, 4.5], [8.0, 9.0, 8.5, 9.5])
        self.assertAlmostEqual(uneven['p'], 1 / 35, places=4)
        self.assertNotIn('too small', uneven['sample'], 'unequal groups have one most extreme relabelling, not two')
        sampled = backtest.permutation_p([float(n % 3) for n in range(12)], [float(n % 3) + 2 for n in range(12)])
        self.assertLess(sampled, 0.01)

    def test_overall_sign_flip_test(self):
        self.assertAlmostEqual(backtest.sign_flip_p([1.0] * 6), 2 / 64)
        self.assertEqual(backtest.sign_flip_p([1.0, -1.0]), 1.0)
        self.assertEqual(backtest.overall_verdict([2.0] * 6)['verdict'], 'better')
        self.assertIn('too small to tell', backtest.overall_verdict([2.0] * 5)['sample'])
        self.assertEqual(backtest.overall_verdict([2.0, -1.0, 0.5, -0.5, 1.0, -2.0])['verdict'], 'no measurable difference')
        self.assertEqual(backtest.overall_verdict([])['verdict'], 'not measured')
        self.assertLess(backtest.sign_flip_p([1.0] * 24), 0.001, 'sampled beyond the exact limit')
        self.assertGreater(backtest.sign_flip_p([1.0, -1.0] * 12), 0.5)


if __name__ == '__main__':
    unittest.main()
