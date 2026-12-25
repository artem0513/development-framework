import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ase import hook_status
from ase.__main__ import parser
from scripts import install_agent_hooks as installer
from test_readiness_hooks import stop_guard

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('second_look_hook', ROOT / 'templates/hooks/second_look.py')
hook = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hook)
GIT = ('git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false', '-c', 'core.autocrlf=false')
CODE = ''.join(f'def step_{number}():\n    return {number}\n\n' for number in range(6))
ADVICE = 'I recommend a new background worker that checks the stock every five minutes. ' * 4
ASK = {'tool_name': 'AskUserQuestion', 'tool_input': {'questions': [{'question': 'Which date format?'}]}}
NOTICE = '<task-notification>\n<task-id>one</task-id>\n</task-notification>'
QUESTION = 'Which table holds the rounding mode? Please ask the business, I could not tell. ' * 4


class SessionCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.repo = self.base / 'shop'
        self.repo.mkdir()
        self.transcript = self.base / 'transcript.jsonl'
        self.transcript.write_text('', encoding='utf-8')
        (self.base / 'temp').mkdir()
        for change in (patch.object(hook.tempfile, 'gettempdir', return_value=str(self.base / 'temp')),
                       patch.dict(os.environ, {hook.SWITCH: ''})):
            change.start()
            self.addCleanup(change.stop)

    def git(self, *args, repo=None):
        subprocess.run([*GIT, *args], cwd=repo or self.repo, check=True, capture_output=True)

    def commit(self, name='shop.py', text='VALUE = 1\n', repo=None):
        repo = repo or self.repo
        if not (repo / '.git').exists():
            repo.mkdir(exist_ok=True)
            self.git('init', '-q', '-b', 'main', repo=repo)
        (repo / name).write_text(text, encoding='utf-8', newline='\n')
        self.git('add', '-A', repo=repo)
        self.git('commit', '-q', '-m', 'change', repo=repo)

    def say(self, *tools, text='Working on it.'):
        content = [{'type': 'tool_use', 'name': name, 'input': value} for name, value in tools]
        with open(self.transcript, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({'type': 'assistant', 'message': {'content': [*content, {'type': 'text', 'text': text}]}}) + '\n')

    def run_hook(self, name, kinds=(), **event):
        kinds = kinds if kinds is None else list(kinds)
        event = {'hook_event_name': name, 'session_id': 'one', 'transcript_path': str(self.transcript), **event}
        out = io.StringIO()
        with patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(event).encode('utf-8')))), redirect_stdout(out), \
                patch.object(hook, 'kinds', return_value=kinds) as asked:
            self.assertEqual(hook.main(['--repo', str(self.repo)]), 0)
        self.asked = asked.call_count
        return json.loads(out.getvalue()) if out.getvalue() else None

    def prompt(self, **event):
        return self.run_hook('UserPromptSubmit', prompt='Go on', **event)

    def stop(self, message='The change is in.', kinds=(), **event):
        return self.run_hook('Stop', kinds, last_assistant_message=message, **event)


class OwnCodeTests(SessionCase):
    def setUp(self):
        super().setUp()
        self.commit()
        self.prompt()

    def test_new_code_is_read_again_until_a_pass_adds_nothing(self):
        (self.repo / 'steps.py').write_text(CODE, encoding='utf-8')
        first = self.stop()
        self.assertEqual(first['decision'], 'block')
        self.assertIn('steps.py', first['reason'])
        self.assertIn('what would fail without it', first['reason'])
        self.say(('Grep', {'pattern': 'step'}))
        (self.repo / 'other.py').write_text(CODE, encoding='utf-8')
        second = self.stop()
        self.assertIn('other.py', second['reason'])
        self.assertNotIn('steps.py', second['reason'])
        self.say(('Read', {'file_path': 'other.py'}))
        self.assertIsNone(self.stop())
        self.assertIsNone(self.stop())

    def test_the_loop_ends_after_its_rounds(self):
        for number in range(hook.CODE_ROUNDS):
            (self.repo / f'steps{number}.py').write_text(CODE, encoding='utf-8')
            self.assertEqual(self.stop()['decision'], 'block')
            self.say(('Read', {}))
        (self.repo / 'last.py').write_text(CODE, encoding='utf-8')
        self.assertIsNone(self.stop())

    def test_a_pass_without_any_look_is_sent_back_once(self):
        (self.repo / 'steps.py').write_text(CODE, encoding='utf-8')
        self.stop()
        self.say(text='Nothing had to change.')
        self.assertEqual(self.stop()['reason'], hook.NOTHING_OPENED)
        self.say(text='Still nothing.')
        self.assertIsNone(self.stop())

    def test_committed_code_counts_and_texts_or_small_edits_do_not(self):
        (self.repo / 'notes.md').write_text('line\n' * 40, encoding='utf-8')
        (self.repo / 'shop.py').write_text('VALUE = 2\n', encoding='utf-8')
        self.assertIsNone(self.stop())
        self.commit('steps.py', CODE)
        self.assertIn('steps.py', self.stop()['reason'])

    def test_a_message_in_the_middle_of_a_turn_does_not_drop_the_code_written_before_it(self):
        for number, message in enumerate((NOTICE, 'Also rename it')):
            with self.subTest(message=message):
                self.assertIsNone(self.stop())
                self.prompt()
                (self.repo / f'steps{number}.py').write_text(CODE, encoding='utf-8')
                self.run_hook('UserPromptSubmit', prompt=message)
                self.assertIn(f'steps{number}.py', self.stop()['reason'])
                self.say(('Read', {}))
                self.assertIsNone(self.stop())

    def test_changes_from_before_the_message_are_not_the_bots(self):
        self.assertIsNone(self.stop())
        (self.repo / 'steps.py').write_text(CODE, encoding='utf-8')
        self.prompt()
        self.assertIsNone(self.stop())
        (self.repo / 'steps.py').write_text(CODE + CODE.replace('step', 'more'), encoding='utf-8')
        self.assertEqual(self.stop()['decision'], 'block')

    def test_waiting_for_running_work_defers_the_pass_once(self):
        (self.repo / 'steps.py').write_text(CODE, encoding='utf-8')
        self.assertIsNone(self.stop(background_tasks=[{'id': 'tests'}]))
        self.prompt()
        self.assertEqual(self.stop()['decision'], 'block')

    def test_a_pass_made_while_work_runs_is_not_asked_again_with_the_next_message(self):
        running = {'background_tasks': [{'id': 'tests'}]}
        (self.repo / 'steps.py').write_text(CODE, encoding='utf-8')
        self.assertIsNone(self.stop(**running))
        self.prompt()
        self.assertEqual(self.stop(**running)['decision'], 'block')
        self.say(('Grep', {'pattern': 'step'}))
        self.assertIsNone(self.stop(**running))
        self.prompt()
        self.assertIsNone(self.stop(**running))
        self.assertIsNone(self.stop(**running))

    def test_a_repository_the_bot_edited_elsewhere_counts(self):
        other = self.base / 'elsewhere'
        self.commit(repo=other)
        (other / 'steps.py').write_text(CODE, encoding='utf-8')
        (other / 'draft.py').write_text(CODE, encoding='utf-8')
        self.say(('Write', {'file_path': str(other / 'steps.py')}))
        reason = self.stop()['reason']
        self.assertIn('steps.py', reason)
        self.assertNotIn('draft.py', reason)

    def test_code_of_another_branch_is_not_the_bots(self):
        with patch.dict(os.environ, {'GIT_AUTHOR_DATE': '2026-01-05T10:00:00Z', 'GIT_COMMITTER_DATE': '2026-01-05T10:00:00Z'}):
            self.git('checkout', '-q', '-b', 'team')
            self.commit('team.py', CODE)
        self.git('checkout', '-q', 'main')
        self.prompt()
        self.git('merge', '-q', '--no-ff', '-m', 'merge', 'team')
        self.assertIsNone(self.stop())
        self.git('checkout', '-q', 'team')
        self.assertIsNone(self.stop())
        self.commit('steps.py', CODE)
        reason = self.stop()['reason']
        self.assertIn('steps.py', reason)
        self.assertNotIn('team.py', reason)

    def test_rewritten_lines_count_whatever_the_diff_settings(self):
        text = CODE + CODE.replace('step', 'more_step')
        self.commit('steps.py', text)
        for setting in ('diff.noprefix', 'diff.mnemonicPrefix'):
            self.git('config', setting, 'true')
        self.prompt()
        (self.repo / 'steps.py').write_text('++ counter\n' + text.replace('step', 'stage'), encoding='utf-8')
        self.assertIn('steps.py', self.stop()['reason'])
        self.say(('Read', {}))
        (self.repo / 'steps.py').write_text(text.replace('step', 'phase'), encoding='utf-8')
        self.assertIn('steps.py', self.stop()['reason'])

    def test_lock_files_are_no_code(self):
        (self.repo / 'package-lock.json').write_text(CODE, encoding='utf-8')
        self.assertIsNone(self.stop())


class NestedWorktreeTests(SessionCase):
    def setUp(self):
        super().setUp()
        self.commit()
        self.nested = self.repo / 'outputs' / 'wt-prices'
        self.git('worktree', 'add', '-q', '-b', 'prices', str(self.nested))
        self.prompt()

    def test_the_work_of_another_session_is_not_the_bots(self):
        self.commit('steps.py', CODE, self.nested)
        (self.nested / 'other.py').write_text(CODE, encoding='utf-8')
        self.assertIsNone(self.stop())

    def test_a_worktree_named_in_a_command_or_worked_in_counts(self):
        self.commit('steps.py', CODE, self.nested)
        self.assertIn('steps.py', self.stop(cwd=str(self.nested))['reason'])
        self.prompt()
        self.commit('later.py', CODE, self.nested)
        self.say(('Bash', {'command': 'python fix.py outputs/wt-prices'}))
        self.assertIn('later.py', self.stop()['reason'])

    def test_a_script_edit_in_the_folder_the_session_works_in_counts(self):
        for place in (self.repo / '.claude' / 'worktrees' / 'fees', self.base / 'shop-fix'):
            with self.subTest(place=place.name):
                self.git('worktree', 'add', '-q', '-b', place.name, str(place))
                self.stop()
                self.prompt(cwd=str(place))
                self.commit('steps.py', CODE, place)
                (place / 'other.py').write_text(CODE, encoding='utf-8')
                self.assertIn('other.py, steps.py', self.stop(cwd=str(place))['reason'])
                self.prompt(cwd=str(place))
                self.commit('later.py', CODE, place)
                self.assertIn('later.py', self.stop(cwd=str(self.repo))['reason'])

    def test_work_committed_in_a_worktree_made_in_this_turn_counts(self):
        place = self.repo / '.claude' / 'worktrees' / 'fees'
        self.git('worktree', 'add', '-q', '-b', 'fees', str(place))
        self.say(('Write', {'file_path': str(place / 'steps.py')}))
        self.commit('steps.py', CODE, place)
        self.assertIn('steps.py', self.stop(cwd=str(place))['reason'])

    def test_what_lay_in_a_worktree_the_session_moved_to_is_not_the_bots(self):
        place = self.base / 'shop-fix'
        self.git('worktree', 'add', '-q', '-b', 'fix', str(place))
        (place / 'neighbour.py').write_text(CODE, encoding='utf-8')
        (self.repo / 'steps.py').write_text(CODE, encoding='utf-8')
        self.assertNotIn('neighbour.py', self.stop(cwd=str(place))['reason'])
        self.say(('Read', {'file_path': 'steps.py'}))
        self.assertIsNone(self.stop(cwd=str(place)))
        self.assertIsNone(self.stop(cwd=str(place)))

    def test_a_script_edit_in_a_worktree_of_the_app_counts_when_a_command_names_it(self):
        place = self.repo / '.claude' / 'worktrees' / 'fees'
        self.git('worktree', 'add', '-q', '-b', 'fees', str(place))
        self.assertIsNone(self.stop())
        self.prompt()
        self.commit('steps.py', CODE, place)
        self.assertIsNone(self.stop())
        self.say(('Bash', {'command': 'python fix.py .claude/worktrees/fees'}))
        self.assertIn('steps.py', self.stop()['reason'])

    def test_a_longer_word_does_not_name_a_worktree(self):
        self.commit('steps.py', CODE, self.nested)
        self.say(('Grep', {'pattern': 'swt-prices-old'}))
        self.assertIsNone(self.stop())
        self.say(('Bash', {'command': 'cd Outputs/WT-Prices && python fix.py'}))
        self.assertIn('steps.py', self.stop()['reason'])

    def test_a_command_from_before_a_wait_still_counts(self):
        self.say(('Bash', {'command': 'python fix.py outputs/wt-prices'}))
        self.commit('steps.py', CODE, self.nested)
        self.assertIsNone(self.stop(background_tasks=[{'id': 'tests'}]))
        self.prompt()
        self.assertIn('steps.py', self.stop()['reason'])

    def test_the_state_of_an_older_hook_is_read(self):
        for wait in (False, True):
            with self.subTest(wait=wait):
                self.prompt()
                state = hook.load(hook.state_file('one'))
                del state['since']
                hook.save(hook.state_file('one'), state)
                self.say(('Bash', {'command': 'python fix.py outputs/wt-prices'}))
                self.commit(f'steps_{wait}.py', CODE, self.nested)
                if wait:
                    self.assertIsNone(self.stop(background_tasks=[{'id': 'tests'}]))
                    self.prompt()
                self.assertIn(f'steps_{wait}.py', self.stop()['reason'])


class WorkspaceTests(SessionCase):
    def test_clones_below_a_folder_without_git_are_read(self):
        self.commit(repo=self.repo / 'orders')
        self.prompt()
        (self.repo / 'orders' / 'steps.py').write_text(CODE, encoding='utf-8')
        self.assertIn('steps.py', self.stop()['reason'])

    def test_clones_are_read_when_a_folder_above_is_in_git(self):
        self.git('init', '-q', repo=self.base)
        self.test_clones_below_a_folder_without_git_are_read()


class AnswerTests(SessionCase):
    def test_the_steps_come_with_every_message(self):
        context = self.prompt()['hookSpecificOutput']
        self.assertEqual(context['hookEventName'], 'UserPromptSubmit')
        self.assertIn('how this project already handles that need', context['additionalContext'])

    def test_advice_given_without_a_look_goes_back_once(self):
        self.prompt()
        self.say(('Read', {}), text=ADVICE)
        first = self.stop(ADVICE, ('advice', 'question'))
        self.assertIn('after opening one thing', first['reason'])
        self.assertIn(hook.LOOK['advice'], first['reason'])
        self.assertIn(hook.LOOK['question'], first['reason'])
        self.assertNotIn(hook.LOOK['no_way'], first['reason'])
        self.say(('Grep', {'pattern': 'stock'}), text=ADVICE)
        self.assertIsNone(self.stop(ADVICE, ('advice',)))

    def test_an_answer_that_rests_on_looks_or_is_short_is_left_alone(self):
        self.prompt()
        self.assertIsNone(self.stop('Yes, it is there.', ('advice',)))
        self.assertIsNone(self.stop(ADVICE, ()))
        self.say(*[('Grep', {'pattern': 'stock'})] * hook.FEWEST_LOOKUPS, text=ADVICE)
        self.assertIsNone(self.stop(ADVICE, ('advice',)))
        self.assertEqual(self.asked, 0)

    def test_a_question_after_many_tool_calls_is_read_and_only_a_question_counts(self):
        many = [('Bash', {'command': f'git {name}'}) for name in ('status', 'commit -m x', 'push')]
        for found, sent_back in ((('question', 'advice'), True), (('advice',), False), ((), False), (None, False)):
            with self.subTest(found=found):
                self.prompt()
                self.say(*many, text=QUESTION)
                answer = self.stop(QUESTION, found)
                self.assertEqual((answer is not None, self.asked), (sent_back, 1))
                if sent_back:
                    self.assertIn(hook.LOOK['question'], answer['reason'])
                    self.assertNotIn(hook.LOOK['advice'], answer['reason'])

    def test_a_look_that_is_only_claimed_does_not_count(self):
        for opened, sent_back in ((0, True), (1, False), (hook.FEWEST_LOOKUPS, False)):
            with self.subTest(opened=opened):
                self.prompt()
                self.say(*[('Read', {})] * opened, text=QUESTION)
                answer = self.stop(QUESTION, ('searched',))
                self.assertEqual((answer is not None, self.asked), (sent_back, 1))
        self.prompt()
        reason = self.stop(QUESTION, ('searched', 'question', 'advice'))['reason']
        self.assertEqual([reason.count(hook.LOOK[kind]) for kind in hook.LOOK], [1, 1, 0])

    def test_the_look_of_a_helper_that_ended_in_the_background_counts(self):
        for place in ('a folder without Git', 'a repository'):
            if place == 'a repository':
                self.commit()
            for helper in ([('Agent', {})], []):
                with self.subTest(place=place, helper=len(helper)):
                    self.prompt()
                    self.say(*helper)
                    self.assertIsNone(self.stop(background_tasks=[{'id': 'helper'}]))
                    self.prompt()
                    self.assertEqual(self.stop(QUESTION, ('searched',)) is None, bool(helper))

    def test_the_looks_of_several_helpers_and_those_before_a_notice_count(self):
        waiting = {'background_tasks': [{'id': 'server'}]}
        self.prompt()
        self.say(('Agent', {}), ('Agent', {}))
        self.assertIsNone(self.stop(**waiting))
        for _ in range(3):
            self.run_hook('UserPromptSubmit', prompt=NOTICE)
            self.assertIsNone(self.stop(QUESTION, ('searched',), **waiting))
        self.prompt()
        self.say(('Read', {}))
        self.run_hook('UserPromptSubmit', prompt=NOTICE)
        self.assertIsNone(self.stop(QUESTION, ('searched',)))
        self.prompt()
        self.assertIsNotNone(self.stop(QUESTION, ('searched',)))

    def test_without_the_classifier_a_question_mark_decides_after_few_looks(self):
        self.prompt()
        self.assertIsNone(self.stop(ADVICE, None))
        self.assertIn(hook.LOOK['question'], self.stop(QUESTION, None)['reason'])

    def test_edits_and_plans_are_no_look(self):
        blocks = [{'type': 'tool_use', 'name': name} for name in ('Edit', 'TodoWrite', 'mcp__app__update_plan', 'Grep')]
        self.assertEqual(hook.lookups(blocks), 1)
        self.assertEqual(hook.lookups([{'type': 'tool_use', 'name': 'Agent'}]), hook.FEWEST_LOOKUPS)

    def test_an_answer_that_names_its_earlier_look_is_not_sent_back_again(self):
        self.prompt()
        self.say(text=ADVICE)
        self.assertEqual(self.stop(ADVICE, ('advice',))['decision'], 'block')
        self.say(text=ADVICE + ' It rests on the search of the last answer.')
        self.assertIsNone(self.stop(ADVICE, ('advice',)))

    def test_a_live_meeting_is_not_held_up(self):
        self.say(('Skill', {'skill': 'meeting-copilot'}))
        self.transcript.write_text(self.transcript.read_text('utf-8').replace('": "', '":"'), encoding='utf-8')
        self.prompt()
        self.assertIsNone(self.stop(ADVICE, ('advice',)))
        self.assertIsNone(self.run_hook('PreToolUse', **ASK))
        self.say(('Read', {}), ('Grep', {}), ('Bash', {}))
        self.assertIsNone(self.run_hook('PreToolUse', ('question',), **ASK))

    def test_the_question_tool_is_held_once_per_message(self):
        self.prompt()
        first = self.run_hook('PreToolUse', **ASK)['hookSpecificOutput']
        self.assertEqual(first['permissionDecision'], 'deny')
        self.assertIn('Which date format?', first['permissionDecisionReason'])
        self.assertIn('plain chat text', first['permissionDecisionReason'])
        self.assertIsNone(self.run_hook('PreToolUse', **ASK))
        self.prompt()
        self.assertIsNotNone(self.run_hook('PreToolUse', **ASK))
        self.prompt()
        self.say(('Read', {}), ('Grep', {}), ('Bash', {}))
        for found in (None, (), ('advice',)):
            self.assertIsNone(self.run_hook('PreToolUse', found, **ASK))
        self.assertIsNotNone(self.run_hook('PreToolUse', ('question', 'advice'), **ASK))
        self.assertIsNone(self.run_hook('PreToolUse', ('question',), **ASK))

    def test_the_steps_return_after_a_compaction_and_not_at_an_ordinary_start(self):
        self.assertIsNone(self.run_hook('SessionStart', source='startup'))
        context = self.run_hook('SessionStart', source='compact')['hookSpecificOutput']
        self.assertEqual(context['hookEventName'], 'SessionStart')
        self.assertIn('A summary is no source', context['additionalContext'])
        named = re.findall(r'`ase ([^`]+)`', hook.AFTER_A_GAP)
        self.assertEqual(named, ['restore TASK'])
        self.assertIn('task of this chat', context['additionalContext'])
        for command in named:
            parser().parse_args(command.split())
        self.assertIn(hook.BEFORE, context['additionalContext'])

    def test_a_session_that_began_before_the_hook_is_left_alone(self):
        self.assertIsNone(self.stop(ADVICE, ('advice',)))


class ClassifierTests(unittest.TestCase):
    def ask(self, stdout=b'', error=None, message='Shall we round the total?'):
        done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b'')
        with patch.object(hook.subprocess, 'run', return_value=done, side_effect=error) as run, \
                patch.dict(os.environ, {'CLAUDE_CODE_EXECPATH': '/opt/example/claude'}):
            found = hook.kinds(message)
        return found, run

    def test_known_kinds_are_taken_from_the_reply(self):
        reply = json.dumps({'result': '```json\n{"kinds": ["no_way", "advice", "other"]}\n```'}).encode()
        found, run = self.ask(reply)
        self.assertEqual(found, ['advice', 'no_way'])
        self.assertEqual(run.call_args.args[0][0], '/opt/example/claude')
        self.assertEqual(run.call_args.kwargs['env'][hook.SWITCH], 'off')

    def test_no_answer_is_told_apart_from_no_kind(self):
        for error in (OSError('missing'), subprocess.TimeoutExpired('claude', 1)):
            self.assertIsNone(self.ask(error=error)[0])
        self.assertIsNone(self.ask(b'not json')[0])
        self.assertEqual(self.ask(json.dumps({'result': '{"kinds": []}'}).encode())[0], [])

    def test_a_question_that_names_where_its_answer_was_looked_for_is_told_apart(self):
        found, run = self.ask(json.dumps({'result': '{"kinds": ["searched", "no_question"]}'}).encode())
        self.assertEqual(found, ['searched'])
        self.assertIn('names where the answer was looked for. Report this instead of "question"', run.call_args.kwargs['input'].decode())


class BothStopHooksTests(SessionCase):
    def setUp(self):
        super().setUp()
        self.commit()
        self.turn()

    def write(self, content, **fields):
        with open(self.transcript, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({'type': 'user', **fields, 'message': {'role': 'user', 'content': content}}) + '\n')

    def turn(self):
        self.write('Go on')
        self.prompt()
        self.active = False

    def end(self, message):
        self.write([{'type': 'tool_result', 'content': 'x'}])
        self.write([{'type': 'text', 'text': 'The text of a skill'}], isMeta=True)
        self.say(('Read', {}), text=message)
        event = {'last_assistant_message': message, 'stop_hook_active': self.active}
        sent = json.dumps({**event, 'session_id': 'one', 'transcript_path': str(self.transcript)}).encode()
        with patch.object(stop_guard, 'open_items', return_value=stop_guard.OWN_BLOCK + ', but S2 is open') as check, \
                patch('sys.stdin', io.TextIOWrapper(io.BytesIO(sent))), redirect_stdout(io.StringIO()) as out:
            stop_guard.main(['--repo', str(self.repo)])
        look, claim = self.run_hook('Stop', **event), json.loads(out.getvalue()) if out.getvalue() else None
        for block in filter(None, (look, claim)):
            self.active = True
            self.write('Stop hook feedback:\n' + block['reason'], isMeta=True)
        return bool(look), bool(claim), check.call_count

    def test_the_final_answer_after_the_second_look_is_checked_once(self):
        for draft, first, second in (('The export is changed.', (True, False, 0), (False, True, 1)),
                                     ('Done.', (True, True, 1), (False, False, 0))):
            with self.subTest(draft=draft):
                self.turn()
                (self.repo / f'steps{len(draft)}.py').write_text(CODE, encoding='utf-8')
                self.assertEqual(self.end(draft), first)
                self.assertEqual(self.end('Done, everything is finished.'), second)
                self.assertEqual(self.end('Done, everything is finished.'), (False, False, 0))

    def test_the_guard_blocks_once_per_message_however_often_the_second_look_speaks(self):
        for number, expected in enumerate(((True, True, 1), (True, False, 0), (True, False, 0))):
            (self.repo / f'steps{number}.py').write_text(CODE, encoding='utf-8')
            self.assertEqual(self.end('The code is done, step S2 is still open.'), expected)
        self.assertEqual(self.end('The code is done, step S2 is still open.'), (False, False, 0))
        self.turn()
        self.assertEqual(self.end('Done.'), (False, True, 1))

    def test_an_honest_final_answer_and_a_turn_with_the_second_look_off_end_as_before(self):
        (self.repo / 'steps.py').write_text(CODE, encoding='utf-8')
        self.assertEqual(self.end('The export is changed.'), (True, False, 0))
        self.assertEqual(self.end('S2 still needs your OK.'), (False, False, 0))
        self.turn()
        (self.repo / 'more.py').write_text(CODE, encoding='utf-8')
        with patch.dict(os.environ, {hook.SWITCH: 'off'}):
            self.assertEqual(self.end('Done.'), (False, True, 1))
            self.assertEqual(self.end('Done.'), (False, False, 0))


class HookProcessTests(SessionCase):
    def test_a_broken_event_or_the_switch_stays_silent(self):
        for data, env in ((b'not json', {}), (b'[]', {}), (json.dumps({'hook_event_name': 'Stop'}).encode(), {}),
                          (json.dumps({'hook_event_name': 'UserPromptSubmit', 'session_id': 'x'}).encode(), {hook.SWITCH: 'off'})):
            with self.subTest(data=data), patch.dict(os.environ, env), redirect_stdout(io.StringIO()) as out, \
                    patch('sys.stdin', io.TextIOWrapper(io.BytesIO(data))):
                self.assertEqual(hook.main(['--repo', str(self.repo)]), 0)
                self.assertEqual(out.getvalue(), '')

    def test_old_state_is_removed(self):
        self.prompt()
        old = hook.state_file('older')
        old.write_text('{}', encoding='utf-8')
        long_ago = time.time() - (hook.STATE_DAYS + 1) * 86400
        os.utime(old, (long_ago, long_ago))
        self.prompt()
        self.assertFalse(old.exists())
        self.assertTrue(hook.state_file('one').exists())


class InstallTests(SessionCase):
    def test_the_three_moments_are_installed_once_and_can_be_left_out(self):
        self.commit()
        names = ['SessionStart (second look)', 'UserPromptSubmit (second look)', 'Stop (second look)', 'PreToolUse(AskUserQuestion)']
        self.assertEqual(installer.install(self.repo)['added'][-4:], names)
        self.assertEqual(installer.install(self.repo)['added'], [])
        self.assertIn('second look', ' '.join(hook_status.report(self.repo)))
        other = self.base / 'other'
        self.commit(repo=other)
        self.assertFalse(set(names) & set(installer.install(other, second_look=False)['added']))
        self.assertEqual(installer.install(other, renew=True)['absent'], names)


if __name__ == '__main__':
    unittest.main()
