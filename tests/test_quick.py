"""Quick lane: one step to a proposed LOW-risk task the owner approves; misuse and growth go to the full path."""
import copy
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ase.quick import contract, start
from ase.store import Store
from ase.tasks import TaskService, validate_contract_v2


class QuickLaneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='ase-quick-')
        root = Path(self.temp.name) / 'repo'
        (root / 'src').mkdir(parents=True)
        (root / 'src' / 'app.py').write_text('X = 1\n', encoding='utf-8')
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        self.store = Store(root, Path(self.temp.name) / 'state')
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.store.close)

    def test_one_step_proposes_and_the_owner_approves_the_plan_with_a_reply(self):
        result = start(self.store, task_id='fix-x', request='X must be 2', resources=['src'],
                       test_command=f'"{sys.executable}" -m unittest discover -s tests', summary='Set X to 2',
                       user_message_ref='chat:owner-1')
        self.assertEqual(result['lane'], 'quick')
        self.assertNotEqual(result['state'], 'READY', 'nothing is approved before the owner sees the plan')
        tasks = TaskService(self.store)
        self.assertEqual(tasks.snapshot('fix-x')['approved_stage_ids'], [])
        with self.assertRaisesRegex(ValueError, 'Show the owner the implementation plan first'):
            tasks.approve('fix-x', proposal_hash=result['proposal_hash'], user_message_ref='chat:owner-1',
                          approved_stage_ids=['implement'])
        approved = tasks.approve('fix-x', proposal_hash=result['proposal_hash'], user_message_ref='chat:owner-1-plan-ok',
                                 approved_stage_ids=['implement'])
        self.assertEqual(approved['state'], 'READY')
        task = TaskService(self.store).snapshot('fix-x')
        c = task['contract']
        self.assertEqual((c['risk'], c['lead_review']['additional_passes'], c['review_format']), ('LOW', 1, {'version': 2}))
        self.assertNotIn('test_adequacy', c)
        self.assertEqual(c['evidence'][0]['parser'], 'unittest')
        self.assertEqual(c['execution_policy']['recovery_mode'], 'progress')
        self.assertTrue(TaskService(self.store).readiness('fix-x')['discovery_present'])

    def test_a_change_to_shared_code_names_the_smaller_change_before_the_task_exists(self):
        from ase.review.hunks import CATEGORIES
        places = [{'at': 'src/app.py:1', 'effect': 'requested', 'why': 'The value the request names.'}]
        listed = {'query': ['X = 1'], 'places': places}
        requirement = {'id': 'R1', 'text': 'X is 2.', 'changes': ['shared_files']}
        intent = {'problem': 'Readers see 1 where X is shown.', 'pattern': 'constants -> src/app.py:1', 'requirements': [requirement],
                  'unchanged': list(CATEGORIES), 'trace': {'path': ['src/app.py:1 holds the value'], 'entry_points': listed,
                                                           'consumers': listed, 'unverified': []}}
        begin = lambda task_id, value: start(
            self.store, task_id=task_id, request='X must be 2', resources=['src'], test_command='pytest',
            summary='Set X to 2', user_message_ref='chat:owner-1', intent=value)
        with self.assertRaisesRegex(ValueError, 'without in_place'):
            begin('shared', intent)
        with self.assertRaisesRegex(ValueError, 'Unknown task'):
            TaskService(self.store).snapshot('shared')
        subprocess.run(['git', '-C', str(self.store.repo), 'add', '-A'], check=True)
        with self.assertRaisesRegex(ValueError, 'correct the intent with'):
            begin('missing-line', {**intent, 'requirements': [{**requirement, 'in_place': 'src/app.py:90 is wrong.'}]})
        reason = 'src/app.py:1 is wrong for every reader of X.'
        result = begin('shared', {**intent, 'requirements': [{**requirement, 'in_place': reason}]})
        self.assertEqual(result['tell_owner_in_plan'], ['Nearest existing code: constants -> src/app.py:1',
                                                        'R1 changes shared_files; in place: ' + reason])

    def test_the_plan_names_the_nearest_existing_code_or_where_it_looked(self):
        import json
        from ase.review.hunks import CATEGORIES
        subprocess.run(['git', '-C', str(self.store.repo), 'add', '-A'], check=True)
        listed = {'query': ['X = 1'], 'places': [{'at': 'src/app.py:1', 'effect': 'requested', 'why': 'The value the request names.'}]}
        intent = {'problem': 'Nobody is reminded before an order expires.',
                  'requirements': [{'id': 'R1', 'text': 'The owner is reminded.'}], 'unchanged': list(CATEGORIES),
                  'trace': {'path': ['src/app.py:1 holds the value'], 'entry_points': listed, 'unverified': [],
                            'consumers': {'query': ['schedule_reminder('], 'places': [], 'unverified': 'A new function, no caller yet'}}}
        begin = lambda task_id, **extra: start(self.store, task_id=task_id, request='Remind the owner', resources=['src'],
                                               test_command='pytest', summary='Add a reminder', user_message_ref='chat:owner-1',
                                               intent={**intent, **extra})
        template = json.loads((Path(__file__).parents[1] / 'templates' / 'task.json').read_text(encoding='utf-8'))['intent']['pattern']
        for extra in ({}, {'pattern': template}, {'pattern': 'reminders -> none found'}):
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, 'intent.pattern is required: search'):
                begin('unnamed', **extra)
        with self.assertRaisesRegex(ValueError, r'(?s)do not exist: src/app.py:90; .*correct the intent with'):
            begin('invented', pattern='reminders -> src/app.py:90')
        for number, pattern in enumerate(('reminders -> src/app.py:1', 'none found: src and the settings')):
            with self.subTest(pattern=pattern):
                self.assertEqual(begin('named-' + str(number), pattern=pattern)['tell_owner_in_plan'],
                                 ['Nearest existing code: ' + pattern, 'Not checked: consumers: A new function, no caller yet'])

    def test_next_steps_are_parseable_commands_in_a_working_order(self):
        import re
        import shlex
        from ase.__main__ import parser
        result = start(self.store, task_id='n', request='X must be 2', resources=['src'], test_command='pytest',
                       summary='Set X to 2', user_message_ref='chat:owner-1')
        commands = [step.split('  # ')[0] for step in result['next'] if step.startswith('ase ')]
        order = [' '.join(shlex.split(c)[1:3]) for c in commands]
        self.assertEqual(order, ['task approve', 'events bind-local', 'task run', 'lead-review status',
                                 'lead-review prepare', 'lead-review record', 'task verify', 'task finish'])
        self.assertIn('implementation capture', result['next'][3])
        for command in commands:
            # A placeholder becomes its first listed choice, or a value valid for any argument type.
            argv = shlex.split(re.sub(r'<([^>]*)>', lambda m: m[1].split('|')[0] if '|' in m[1] else '1', command))
            with self.subTest(command=command):
                parser().parse_args(argv[1:])

    def test_the_repeated_code_is_listed_before_the_first_run_and_the_steps_say_so(self):
        import argparse
        from ase.__main__ import _justification_command
        from ase.quick import steps_after_approval
        from ase.review.hunks import CATEGORIES
        body = ('def order_total(rows):\n    total = 0\n    for row in rows:\n        total += row.price * row.count\n'
                '    return round(total, 2)\n')
        source = self.store.repo / 'src'
        (source / 'totals.py').write_text(body, encoding='utf-8')
        for args in (('add', '-A'), ('-c', 'user.email=q@example.invalid', '-c', 'user.name=q', 'commit', '-qm', 'base')):
            subprocess.run(['git', '-C', str(self.store.repo), *args], check=True)
        listed = {'query': ['X = 1'], 'places': [{'at': 'src/app.py:1', 'effect': 'requested', 'why': 'The page reads it.'}]}
        intent = {'problem': 'The page shows no sum.', 'pattern': 'sums -> none found: src',
                  'requirements': [{'id': 'R1', 'text': 'The page shows the sum.'}], 'unchanged': list(CATEGORIES),
                  'trace': {'path': ['src/app.py:1 the page'], 'entry_points': listed, 'consumers': listed, 'unverified': []}}
        result = start(self.store, task_id='sum', request='Show the sum', resources=['src'], test_command='pytest',
                       summary='Add the sum', user_message_ref='chat:1', intent=intent)
        tasks = TaskService(self.store)
        tasks.approve('sum', proposal_hash=result['proposal_hash'], user_message_ref='chat:2', approved_stage_ids=['implement'])
        (source / 'app.py').write_text('X = 1\n\n\n' + body.replace('order_total', 'sum_of_order'), encoding='utf-8')
        listing = _justification_command(self.store, tasks, tasks.snapshot('sum'), 'hunks', argparse.Namespace(task_id='sum'))
        self.assertEqual(listing['problems'], [])
        hunk, = listing['hunks']
        self.assertEqual(hunk['existing_code'][0]['hits'][0]['at'], 'src/totals.py:1')
        steps = steps_after_approval('sum', ['src'], 'claude', justified=True)
        order = [step.split('  # ')[0].split()[2] for step in steps]
        self.assertEqual(order[:6], ['bind-local', 'hunks', 'find', 'ledger', 'ablate', 'run'])
        for words in ('reread the whole diff', 'existing_code', 'reuse them and delete the new part'):
            self.assertIn(words, steps[1])

    def test_approval_guard_variants_preapproval_and_captured_prompts(self):
        from ase.prompts import capture
        tasks = TaskService(self.store)
        result = start(self.store, task_id='g', request='X must be 2', resources=['src'], test_command='pytest',
                       summary='Set X to 2', user_message_ref='chat:owner-7')
        approve = lambda ref, **kw: tasks.approve('g', proposal_hash=result['proposal_hash'], user_message_ref=ref,
                                                  approved_stage_ids=['implement'], **kw)
        with self.assertRaisesRegex(ValueError, 'plan first'):
            approve(' Chat:Owner-7 ')
        # The owner said in the request to follow the recommended plan without asking.
        with self.assertRaisesRegex(ValueError, 'boolean'):
            approve('chat:owner-7', owner_preapproved='yes')
        done = approve('chat:owner-7', owner_preapproved=True)
        self.assertEqual(done['state'], 'READY')
        from ase.state import read_record
        self.assertIs(read_record(self.store.db, 'approval', 'g')['payload']['owner_preapproved'], True)
        # A captured request needs a captured reply, not free text.
        request = capture(self.store, {'prompt': 'X must be 3', 'session_id': 's'})
        captured = start(self.store, task_id='p', request='X must be 3', resources=['src'], test_command='pytest',
                         summary='Set X to 3', user_message_ref=request['id'])
        approve_p = lambda ref: tasks.approve('p', proposal_hash=captured['proposal_hash'], user_message_ref=ref,
                                              approved_stage_ids=['implement'])
        earlier = capture(self.store, {'prompt': 'an older message', 'session_id': 'old'})
        from ase.state import read_record, write_record
        old = read_record(self.store.db, 'user_prompt', earlier['id'][len('prompt:'):])
        write_record(self.store.db, 'user_prompt', earlier['id'][len('prompt:'):],
                     {**old['payload'], 'captured': '2000-01-01T00:00:00+00:00'}, expected_revision=old['revision'])
        self.store.db.commit()
        for ref, message in ((request['id'], 'plan first'), ('chat:looks-fine', 'ase prompt list'),
                             (earlier['id'], 'given after it')):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, message):
                approve_p(ref)
        reply = capture(self.store, {'prompt': 'ok, go with the plan', 'session_id': 's'})
        self.assertEqual(approve_p(reply['id'])['state'], 'READY')
        self.assertEqual(read_record(self.store.db, 'approval', 'p')['payload']['provenance'], 'captured_prompt')
        self.assertEqual(read_record(self.store.db, 'approval', 'g')['payload']['provenance'], 'owner_asserted')

    def test_a_reply_captured_before_the_current_plan_does_not_approve_it(self):
        from ase.prompts import capture
        tasks = TaskService(self.store)
        request = capture(self.store, {'prompt': 'X must be 2', 'session_id': 's'})
        follow_up = capture(self.store, {'prompt': 'also check Y', 'session_id': 's'})
        task = start(self.store, task_id='r', request='X must be 2', resources=['src'], test_command='pytest',
                     summary='Set X to 2', user_message_ref=request['id'])
        approve = lambda ref: tasks.approve('r', proposal_hash=task['proposal_hash'], user_message_ref=ref,
                                            approved_stage_ids=['implement'])
        with self.assertRaisesRegex(ValueError, 'predates the current plan'):
            approve(follow_up['id'])
        # A revised quick task keeps both guards against the request and a reply to the older plan.
        reply_to_first_plan = capture(self.store, {'prompt': 'looks fine', 'session_id': 's'})
        task = tasks.snapshot('r')
        revised = copy.deepcopy(task['contract']); revised['acceptance'][0]['expected'] = 'X must be 2 and Y stays'
        task = tasks.revise('r', revised, expected_revision=task['revision'])
        self.assertEqual(task['contract']['lane'], 'quick')
        task = tasks.propose('r', {'summary': 'Set X to 2, keep Y', 'stage_ids': ['implement']}, expected_revision=task['revision'])
        for ref, message in ((request['id'], 'plan first'), (reply_to_first_plan['id'], 'predates the current plan')):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, message):
                approve(ref)
        # A coarse clock (about 15 ms on Windows before Python 3.13) could give the reply the plan's timestamp.
        from ase.store import now
        shown = now()
        while now() <= shown:
            pass
        reply = capture(self.store, {'prompt': 'ok, go with the plan', 'session_id': 's'})
        self.assertEqual(approve(reply['id'])['state'], 'READY')

    def test_approval_records_provenance_and_preapproval_cannot_cite_an_older_prompt(self):
        from ase.prompts import capture
        from ase.state import read_record, write_record
        tasks = TaskService(self.store)

        def backdate(prompt):
            key = prompt['id'][len('prompt:'):]
            old = read_record(self.store.db, 'user_prompt', key)
            write_record(self.store.db, 'user_prompt', key, {**old['payload'], 'captured': '2000-01-01T00:00:00+00:00'},
                         expected_revision=old['revision'])
            self.store.db.commit()
            return prompt['id']

        older = backdate(capture(self.store, {'prompt': 'an older message', 'session_id': 'old'}))
        request = capture(self.store, {'prompt': 'X must be 3, go ahead without asking', 'session_id': 's'})
        started = start(self.store, task_id='pre', request='X must be 3', resources=['src'], test_command='pytest',
                        summary='Set X to 3', user_message_ref=request['id'])
        approve = lambda ref, **kw: tasks.approve('pre', proposal_hash=started['proposal_hash'], user_message_ref=ref,
                                                  approved_stage_ids=['implement'], **kw)
        with self.assertRaisesRegex(ValueError, 'predates the task request'):
            approve(older, owner_preapproved=True)
        approve(request['id'], owner_preapproved=True)
        self.assertEqual(read_record(self.store.db, 'approval', 'pre')['payload']['provenance'], 'captured_prompt')
        # Full path: a captured prompt older than the proposal is recorded as asserted, not as a verified reply.
        start(self.store, task_id='full', request='X must be 2', resources=['src'], test_command='pytest',
              summary='Set X to 2', user_message_ref='chat:owner-9')
        remark = capture(self.store, {'prompt': 'X is in src', 'session_id': 's'})['id']
        task = tasks.snapshot('full')
        grown = copy.deepcopy(task['contract']); grown['test_adequacy'] = {'version': 1, 'required': True}
        task = tasks.revise('full', grown, expected_revision=task['revision'])
        task = tasks.propose('full', {'summary': 'Set X to 2', 'stage_ids': ['implement']}, expected_revision=task['revision'])
        tasks.approve('full', proposal_hash=task['proposal_hash'], user_message_ref=remark, approved_stage_ids=['implement'])
        self.assertEqual(read_record(self.store.db, 'approval', 'full')['payload']['provenance'], 'owner_asserted')

    def test_full_path_task_keeps_its_own_approval_rules(self):
        tasks = TaskService(self.store)
        start(self.store, task_id='f', request='X must be 2', resources=['src'], test_command='pytest',
              summary='Set X to 2', user_message_ref='chat:owner-8')
        task = tasks.snapshot('f')
        grown = copy.deepcopy(task['contract']); grown['test_adequacy'] = {'version': 1, 'required': True}
        task = tasks.revise('f', grown, expected_revision=task['revision'])
        task = tasks.propose('f', {'summary': 'Set X to 2', 'stage_ids': ['implement']}, expected_revision=task['revision'])
        approved = tasks.approve('f', proposal_hash=task['proposal_hash'], user_message_ref='chat:owner-8',
                                 approved_stage_ids=['implement'])
        self.assertEqual(approved['state'], 'READY')

    def test_a_recorded_decision_about_the_file_is_shown_on_the_quick_lane_too(self):
        from ase.knowledge import Knowledge
        Knowledge(self.store).record({'topic': 'limit', 'statement': 'X stays 1', 'observed_at': '2026-01-05T10:00:00+00:00',
                                      'source_refs': ['owner:reply'], 'scope': {'paths': ['src/app.py']}})
        result = start(self.store, task_id='k', request='X must be 2', resources=['src'], test_command='pytest',
                       summary='Set X to 2', user_message_ref='chat:1')
        self.assertEqual(result['already_recorded'], ['2026-01-05 limit: X stays 1'])

    def test_an_answer_kept_as_a_source_still_approves_the_plan(self):
        from ase.prompts import capture
        tasks = TaskService(self.store)
        request = capture(self.store, {'prompt': 'X must be 2', 'session_id': 's'})['id']
        start(self.store, task_id='a', request='X must be 2', resources=['src'], test_command='pytest',
              summary='Set X to 2', user_message_ref=request)
        answer = capture(self.store, {'prompt': 'Two is right, go ahead', 'session_id': 's'})['id']
        task = tasks.snapshot('a')
        grown = copy.deepcopy(task['contract'])
        grown['test_adequacy'] = {'version': 1, 'required': True}
        grown['sources'].append({'id': 'ANSWER', 'locator': answer})
        task = tasks.revise('a', grown, expected_revision=task['revision'])
        task = tasks.propose('a', {'summary': 'Set X to 2', 'stage_ids': ['implement']}, expected_revision=task['revision'])
        approved = tasks.approve('a', proposal_hash=task['proposal_hash'], user_message_ref=answer, approved_stage_ids=['implement'])
        self.assertEqual(approved['state'], 'READY')

    def test_a_message_older_than_the_task_is_no_approval_on_the_full_path_either(self):
        from ase.prompts import capture
        from ase.tasks import approval_words
        tasks = TaskService(self.store)
        for source, locator in (('REQUEST', None), ('TICKET', 'the ticket'), ('TICKET', None)):
            task_id = f'f{len(self.store.db.execute("SELECT id FROM tasks").fetchall())}'
            request = capture(self.store, {'prompt': 'X must be 2', 'session_id': 's'})['id']
            earlier = capture(self.store, {'prompt': 'Which file is it in?', 'session_id': 's'})['id']
            start(self.store, task_id=task_id, request='X must be 2', resources=['src'], test_command='pytest',
                  summary='Set X to 2 (a, recommended) or read it from a file (b)', user_message_ref=request)
            between = capture(self.store, {'prompt': 'What is this column for?', 'session_id': 's'})['id']
            task = tasks.snapshot(task_id)
            grown = copy.deepcopy(task['contract']); grown['test_adequacy'] = {'version': 1, 'required': True}
            grown['sources'] = [{'id': source, 'locator': locator or request}]
            task = tasks.revise(task_id, grown, expected_revision=task['revision'])
            task = tasks.propose(task_id, {'summary': 'Set X to 2', 'stage_ids': ['implement']}, expected_revision=task['revision'])
            approve = lambda ref, **how: tasks.approve(task_id, proposal_hash=task['proposal_hash'], user_message_ref=ref,
                                                       approved_stage_ids=['implement'], **how)
            with self.subTest(source=source, locator=locator):
                for ref in (request, earlier):
                    with self.assertRaisesRegex(ValueError, 'plan first; .*not the request message'):
                        approve(ref)
                with self.assertRaisesRegex(ValueError, 'ase prompt list'), patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 's'}):
                    approve('ok')
                approve(between)
                shown, = approval_words(self.store, tasks.snapshot(task_id))
                self.assertEqual(shown['words'], 'What is this column for?')
                self.assertIn('before the plan was recorded', shown['note'])
                self.assertEqual(shown['answered_plan'], 'Set X to 2 (a, recommended) or read it from a file (b)')

    def test_a_message_captured_in_another_chat_does_not_refuse_an_approval_given_in_words(self):
        from ase.prompts import capture
        tasks = TaskService(self.store)
        result = start(self.store, task_id='w', request='X must be 2', resources=['src'], test_command='pytest',
                       summary='Set X to 2', user_message_ref='chat:1')
        capture(self.store, {'prompt': 'What does the export cost?', 'session_id': 'other'})
        capture(self.store, {'prompt': 'Which file is it in?'})
        approve = lambda: tasks.approve('w', proposal_hash=result['proposal_hash'], user_message_ref='chat: yes, do it',
                                        approved_stage_ids=['implement'])
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'other'}), self.assertRaisesRegex(ValueError, 'uses prompt capture'):
            approve()
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': ''}):
            self.assertEqual(approve()['state'], 'READY')

    def traced_plans(self):
        from ase.prompts import capture
        from ase.review.hunks import CATEGORIES
        (self.store.repo / 'src' / 'page.py').write_text('from app import X\nprint(X)\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.store.repo), 'add', '-A'], check=True)
        place = lambda at, effect='unchanged': {'at': at, 'effect': effect, 'why': 'It shows the value.'}
        listed = {'query': ['X = 1'], 'places': [place('src/app.py:1', 'requested')]}
        intent = {'problem': 'Readers see 1.', 'pattern': 'constants -> src/app.py:1',
                  'requirements': [{'id': 'R1', 'text': 'X is 2.'}], 'unchanged': list(CATEGORIES),
                  'trace': {'path': ['src/app.py:1 holds the value'], 'entry_points': listed, 'consumers': listed, 'unverified': []}}
        tasks = TaskService(self.store)

        def approved(task_id, intent=intent, steps=None):
            result = start(self.store, task_id=task_id, request='X must be 2', resources=['src'], test_command='pytest',
                           summary='Set X to 2', user_message_ref='chat:owner-1', intent=intent)
            if steps:
                task = tasks.snapshot(task_id)
                full = {**copy.deepcopy(task['contract']), 'test_adequacy': {'version': 1, 'required': True}}
                full['stages'].append({**full['stages'][0], 'id': 'later'})
                task = tasks.revise(task_id, full, expected_revision=task['revision'])
                result = tasks.propose(task_id, {'summary': 'Set X to 2', 'stage_ids': ['implement', 'later'], 'steps': steps},
                                       expected_revision=task['revision'])
            reply = capture(self.store, {'prompt': 'yes', 'session_id': 's'})['id']
            tasks.approve(task_id, proposal_hash=result['proposal_hash'], user_message_ref=reply, approved_stage_ids=['implement'])
            return tasks.snapshot(task_id)

        def revised(task, add=(), **changes):
            value = copy.deepcopy(task['contract'])
            value['intent']['trace']['consumers']['places'] += add
            value['intent'].update(changes)
            return tasks.revise(task['task_id'], value, expected_revision=task['revision'])
        return tasks, intent, place, approved, revised

    def test_an_approved_plan_survives_places_added_to_its_trace_and_nothing_else(self):
        from ase.action_evidence import _original_authority, _superseded_stage
        from ase.lead_review import LeadReview
        from ase.state import read_record, transaction, write_record
        from ase.store import now
        tasks, intent, place, approved, revised = self.traced_plans()
        listed = intent['trace']['consumers']
        first = approved('kept')
        before = read_record(self.store.db, 'approval', 'kept')['payload']
        captured_at = now()
        with self.assertRaisesRegex(ValueError, 'do not exist: src/page.py:9'):
            revised(first, [place('src/page.py:9')])
        self.assertEqual(tasks.snapshot('kept'), first)
        kept = revised(first, [place('src/page.py:1'), place('src/page.py:2')])
        self.assertEqual((kept['state'], kept['approved_stage_ids'], kept['proposal']), ('READY', ['implement'], first['proposal']))
        searched = {**intent['trace'], 'consumers': {'query': [*listed['query'], 'print(X)'], 'places': [
            {**listed['places'][0], 'why': 'Said more clearly.'}, place('src/page.py:2')]}}
        plan = tasks.execution_plan(approved('searched')['task_id'])
        checks = [*plan['checks'], {**plan['checks'][0], 'id': 'added-later'}]
        tasks.update_execution_plan('searched', {'checks': checks}, expected_revision=plan['revision'])
        self.assertEqual(revised(tasks.snapshot('searched'), trace=searched)['state'], 'READY')
        self.assertEqual(tasks.execution_plan('searched')['checks'], checks)
        self.assertEqual(tasks.require_approval('kept', 'implement')['contract_hash'], kept['contract_hash'])
        self.assertEqual(read_record(self.store.db, 'approval', 'kept')['payload'],
                         {**before, 'contract_hash': kept['contract_hash'], 'proposal_hash': kept['proposal_hash'],
                          'carried_from': first['contract_hash']})
        self.assertTrue(LeadReview(self.store).requirements('kept')['eligible'])
        self.assertEqual(_original_authority(self.store, 'kept', 'implement', kept['proposal_hash'], before=now())[2]['approval_mode'],
                         'explicit')
        self.assertEqual(_superseded_stage(self.store, kept, 'implement', first['contract_hash'], first['proposal_hash'],
                                           captured_at=captured_at)[1]['superseded_by_contract_hash'], kept['contract_hash'])
        again = revised(kept, problem='Readers see an old number.')
        self.assertEqual((again['state'], again['approved_stage_ids']), ('DRAFT', []))
        trace = intent['trace']
        for name, add, changes in (('changed', [place('src/page.py:1', 'changed')], {}),
                                   ('removed', [], {'trace': {**trace, 'consumers': {**listed, 'places': [place('src/page.py:1')]}}}),
                                   ('effect', [], {'trace': {**trace, 'consumers': {**listed, 'places': [
                                       {**listed['places'][0], 'effect': 'unrelated'}]}}}),
                                   ('query', [], {'trace': {**trace, 'consumers': {**listed, 'query': ['print(X)'],
                                                                                   'places': [*listed['places'], place('src/page.py:2')]}}}),
                                   ('unverified', [], {'trace': {**trace, 'unverified': ['Who reads X elsewhere.']}}),
                                   ('requirement', [place('src/page.py:1')], {'requirements': [{'id': 'R1', 'text': 'X is 3.'}]})):
            with self.subTest(name=name):
                self.assertEqual(revised(approved(name), add, **changes)['state'], 'DRAFT')
        moved = {**listed, 'places': [*listed['places'], place('src/page.py:2', 'changed')]}
        told = approved('told', {**intent, 'trace': {**trace, 'consumers': moved}})
        moved = {**moved, 'places': [*listed['places'], {**moved['places'][1], 'why': 'The page shows more.'}]}
        self.assertEqual(revised(told, trace={**trace, 'consumers': moved})['state'], 'DRAFT')
        for number, (progress, state) in enumerate((({'phase': 'REJECTED'}, 'READY'), ({'phase': 'NEEDS_APPROVAL'}, 'DRAFT'),
                                                    ({'phase': 'CANDIDATE_BLOCKED'}, 'DRAFT'),
                                                    ({'phase': 'VERIFYING', 'diagnostic_blocker': 'stopped'}, 'DRAFT'))):
            task = approved('settled-' + str(number))
            with transaction(self.store.db) as db:
                write_record(db, 'cycle', task['task_id'] + ':implement', progress, expected_revision=0)
            with self.subTest(progress=progress):
                self.assertEqual(revised(task, [place('src/page.py:1')])['state'], state)
        paused = approved('paused')
        paused = tasks.transition('paused', 'PAUSED', expected_revision=paused['revision'], reason='The owner paused it')
        self.assertEqual(revised(paused, [place('src/page.py:1')])['state'], 'DRAFT')

    def test_a_plan_refined_only_in_how_it_is_done_keeps_the_yes_and_shows_the_difference(self):
        from ase.state import read_record
        from ase.tasks import approval_words, refined_since
        tasks, intent, place, approved, revised = self.traced_plans()
        plan = {'summary': 'Set X to 2', 'stage_ids': ['implement', 'later'], 'steps': ['Change X', 'Check the page']}

        def refine(task, **changes):
            value = {key: row for key, row in task['proposal'].items() if key != 'task_id'}
            return tasks.propose(task['task_id'], {**value, **changes}, expected_revision=task['revision'])
        first = approved('how', steps=plan['steps'])
        kept = refine(first, technical=['src/app.py: X = 2', 'pytest -q'])
        self.assertEqual((kept['state'], kept['approved_stage_ids']), ('READY', ['implement']))
        self.assertEqual(kept['approval_kept'][1:], ['+ technical: src/app.py: X = 2', '+ technical: pytest -q'])
        self.assertEqual(tasks.require_approval('how', 'implement')['proposal_hash'], kept['proposal_hash'])
        again = refine(kept, technical=['src/app.py: X = 2', 'pytest -q tests'], steps=[*plan['steps'], 'Update the guide'])
        self.assertEqual(again['approval_kept'][1:], ['+ steps: Update the guide', '- technical: pytest -q', '+ technical: pytest -q tests'])
        self.assertEqual(refined_since(self.store, again), [*kept['approval_kept'][1:], *again['approval_kept'][1:]])
        self.assertEqual(approval_words(self.store, again)[0]['refined_since'], refined_since(self.store, again))
        for name, changes in (('summary', {'summary': 'Set X to 3'}), ('reworded', {'steps': ['Change X and Y', 'Check the page']}),
                              ('dropped', {'steps': ['Change X']}), ('goal', {'non_goals': ['The page']}), ('limits', {'limitations': 'No test'}),
                              ('stage', {'stage_ids': ['implement']}), ('both', {'technical': 'Another way', 'assumptions': ['Nobody reads Y']})):
            with self.subTest(name):
                lost = refine(approved(name, steps=plan['steps']), **changes)
                self.assertEqual((lost['state'], lost['approved_stage_ids'], 'approval_kept' in lost), ('AWAITING_APPROVAL', [], False))
                self.assertIsNone(read_record(self.store.db, 'approval', name)['payload'])
        for name, changes in (('same', {'technical': []}), ('empty', {'verification': '', 'non_goals': [], 'assumptions': []})):
            with self.subTest(name):
                same = refine(approved(name, steps=plan['steps']), **changes)
                self.assertEqual((same['state'], 'approval_kept' in same, refined_since(self.store, same)), ('READY', False, []))
        with patch.object(tasks, '_kept_approval', side_effect=AssertionError('the same plan is no change')):
            self.assertEqual(refine(again)['proposal_hash'], again['proposal_hash'])
        from ase.prompts import capture
        asked = approved('asked', steps=plan['steps'])
        old = capture(self.store, {'prompt': 'How long will it take?', 'session_id': 's'})['id']
        refined = refine(asked, technical='A static cache')
        with self.assertRaisesRegex(ValueError, 'predates this proposal'):
            tasks.approve('asked', proposal_hash=refined['proposal_hash'], user_message_ref=old, approved_stage_ids=['implement'])
        from ase.obligations import step
        step(self.store, 'asked', 'S2', 'dropped-by-owner', note='Not wanted', user_message_ref=old)
        more = refine(refined, steps=[*plan['steps'], 'Write a test for equal dates'])
        with self.assertRaisesRegex(ValueError, 'predates the plan approval'):
            step(self.store, 'asked', 'S3', 'dropped-by-owner', note='Not wanted', user_message_ref=old)
        refined = refine(more, technical='A static cache')
        reply = capture(self.store, {'prompt': 'yes, the later stage too', 'session_id': 's'})['id']
        tasks.approve('asked', proposal_hash=refined['proposal_hash'], user_message_ref=reply, approved_stage_ids=['later'])
        self.assertEqual(refined_since(self.store, tasks.snapshot('asked')), ['+ technical: A static cache', '+ steps: Write a test for equal dates'])
        parent = approved('parent', steps=plan['steps'])
        with patch('ase.obligations._children', return_value=[('child', {'state': 'READY'})]):
            self.assertEqual(refine(parent, technical='Another way')['state'], 'AWAITING_APPROVAL')
        paused = approved('waits', steps=plan['steps'])
        paused = tasks.transition('waits', 'PAUSED', expected_revision=paused['revision'], reason='The owner paused it')
        self.assertEqual(refine(paused, technical='Another way')['state'], 'AWAITING_APPROVAL')

    def test_a_yes_in_advance_that_answered_an_earlier_plan_names_that_plan(self):
        from ase.prompts import capture
        from ase.tasks import approval_words
        tasks, _, place, approved, revised = self.traced_plans()
        for summary, answered in (('Read X from a file', 'Set X to 2'), ('Set X to 2', None)):
            with self.subTest(summary=summary):
                task = revised(approved('ahead-' + str(len(summary))), [place('src/page.py:1')])
                reply = capture(self.store, {'prompt': 'the second one, and do not ask again', 'session_id': 's'})['id']
                changed = revised(task, problem='Readers see an old number.')
                changed = tasks.propose(task['task_id'], {**task['proposal'], 'summary': summary}, expected_revision=changed['revision'])
                tasks.approve(task['task_id'], proposal_hash=changed['proposal_hash'], user_message_ref=reply,
                              approved_stage_ids=['implement'], owner_preapproved=True)
                self.assertEqual(approval_words(self.store, tasks.snapshot(task['task_id']))[0].get('answered_plan'), answered)

    def test_a_kept_approval_keeps_the_recorded_steps(self):
        from ase.obligations import _step_items, step
        from ase.prompts import capture
        from ase.store import now
        tasks, _, place, approved, revised = self.traced_plans()
        task = approved('steps', steps=['Edit the value', 'Test it', 'Tidy the page'])
        step(self.store, 'steps', 'S1', 'done', note='src/app.py:1')
        step(self.store, 'steps', 'S3', 'dropped-by-owner', note='Not needed',
             user_message_ref=capture(self.store, {'prompt': 'leave out step 3', 'session_id': 's'})['id'])
        self.assertEqual([item['id'] for item in _step_items(self.store, task)], ['S2'])
        kept = revised(task, [place('src/page.py:1')])
        self.assertEqual((kept['state'], [item['id'] for item in _step_items(self.store, kept)]), ('READY', ['S2']))
        changed = revised(kept, problem='Readers see an old number.')
        changed = tasks.propose('steps', kept['proposal'], expected_revision=changed['revision'])
        shown = now()
        while now() <= shown:
            pass
        reply = capture(self.store, {'prompt': 'yes, that too', 'session_id': 's'})['id']
        tasks.approve('steps', proposal_hash=changed['proposal_hash'], user_message_ref=reply, approved_stage_ids=['implement'])
        kept = revised(tasks.snapshot('steps'), [place('src/page.py:2')])
        self.assertEqual((kept['state'], [item['id'] for item in _step_items(self.store, kept)]), ('READY', ['S1', 'S2', 'S3']))

    def test_places_are_refused_while_the_task_is_run_or_verified_or_checked_and_keep_the_approval_after_it(self):
        from ase.state import read_record, transaction, write_record
        from ase.workflow import WorkflowController
        tasks, _, place, approved, revised = self.traced_plans()
        added, control = [place('src/page.py:1')], WorkflowController(self.store)

        def record(kind, key, value):
            with transaction(self.store.db) as db:
                write_record(db, kind, key, value, expected_revision=read_record(db, kind, key)['revision'])
        for name in ('run', 'verify', 'check'):
            tasks.transition(name, 'REVIEWING', expected_revision=approved(name)['revision'], reason='The stage is verified')

            def judged(*_, **__):
                record('cycle', name + ':implement', {'phase': 'IMPLEMENTING'})
                before = tasks.snapshot(name)
                with self.assertRaisesRegex(ValueError, 'Wait until it has ended, then do this again.* the approval stays'):
                    revised(before, added)
                self.assertEqual(tasks.snapshot(name), before)
                record('cycle', name + ':implement', {'phase': 'REJECTED'})
                return {'status': 'REJECTED', 'blocked_reasons': ['A consumer is missing']}
            with self.subTest(name=name), patch.object(control, '_' + name, side_effect=judged):
                self.assertEqual(getattr(control, name)(name)['status'], 'REJECTED')
                for left in ('active_workflow', 'active_call'):
                    record(left, name, {'task_id': name, 'session_id': 'cut-off'})
                kept = revised(tasks.snapshot(name), added)
                self.assertEqual((kept['state'], kept['approved_stage_ids']), ('READY', ['implement']))
                with control._ownership(name):
                    self.assertEqual(revised(kept, [place('src/page.py:2')], problem='Readers see an old number.')['state'], 'DRAFT')

    def test_a_plan_approved_before_a_field_was_required_keeps_its_approval(self):
        tasks, intent, place, approved, revised = self.traced_plans()
        shared = [{**intent['requirements'][0], 'changes': ['shared_files']}]
        for name, older, asked in (('pattern', {key: value for key, value in intent.items() if key != 'pattern'}, 'intent.pattern is required'),
                                   ('in_place', {**intent, 'requirements': shared}, 'without in_place')):
            with self.subTest(name=name):
                with patch('ase.review.justification.require_' + name):
                    task = approved(name, intent=older)
                kept = revised(task, [place('src/page.py:1')])
                self.assertEqual((kept['state'], kept['approved_stage_ids']), ('READY', ['implement']))
                changed = revised(kept, problem='Readers see an old number.')
                with self.assertRaisesRegex(ValueError, asked):
                    tasks.propose(name, {'summary': 'Set X to 2', 'stage_ids': ['implement']}, expected_revision=changed['revision'])

    def test_a_reply_to_the_plan_approves_a_further_stage_after_a_kept_revision(self):
        from ase.prompts import capture
        from ase.state import read_record
        tasks, _, place, approved, revised = self.traced_plans()
        approve = lambda task, ref: tasks.approve('two', proposal_hash=task['proposal_hash'], user_message_ref=ref,
                                                  approved_stage_ids=['later'])
        too_early = capture(self.store, {'prompt': 'sounds good', 'session_id': 's'})['id']
        task = approved('two', steps=['Edit the value'])
        reply = capture(self.store, {'prompt': 'the later one too', 'session_id': 's'})['id']
        kept = revised(task, [place('src/page.py:1')])
        self.assertEqual(kept['approved_stage_ids'], ['implement'])
        with self.assertRaisesRegex(ValueError, 'plan first'):
            approve(kept, too_early)
        self.assertEqual(approve(kept, reply)['approved_stage_ids'], ['implement', 'later'])
        self.assertEqual(read_record(self.store.db, 'approval', 'two')['payload']['provenance'], 'captured_prompt')

    def test_free_text_is_no_approval_while_messages_are_captured_also_as_a_yes_in_advance(self):
        from ase.prompts import capture
        tasks = TaskService(self.store)
        for lane in ('quick', 'full'):
            request = capture(self.store, {'prompt': 'X must be 2, go ahead without asking', 'session_id': 's'})['id']
            task = start(self.store, task_id=lane, request='X must be 2', resources=['src'], test_command='pytest',
                         summary='Set X to 2', user_message_ref=request)
            if lane == 'full':
                task = tasks.snapshot(lane)
                grown = {**copy.deepcopy(task['contract']), 'test_adequacy': {'version': 1, 'required': True}}
                task = tasks.revise(lane, grown, expected_revision=task['revision'])
                task = tasks.propose(lane, {'summary': 'Set X to 2', 'stage_ids': ['implement']}, expected_revision=task['revision'])
            approve = lambda ref, given: tasks.approve(lane, proposal_hash=task['proposal_hash'], user_message_ref=ref,
                                                       approved_stage_ids=['implement'], owner_preapproved=given)
            for given in (False, True):
                with self.subTest(lane=lane, given=given), self.assertRaisesRegex(
                        ValueError, 'ase prompt list.*click in the question tool is not captured.*plain chat text'):
                    approve('the owner said yes', given)
            self.assertEqual(approve(request, True)['state'], 'READY')

    def test_adding_test_adequacy_moves_the_task_to_the_full_path(self):
        start(self.store, task_id='grow', request='X must be 2', resources=['src'], test_command='pytest',
              summary='Set X to 2', user_message_ref='chat:owner-2')
        tasks = TaskService(self.store)
        task = tasks.snapshot('grow')
        kept = tasks.revise('grow', {**copy.deepcopy(task['contract']), 'request': 'X must be 2 everywhere'},
                            expected_revision=task['revision'])
        self.assertEqual(kept['contract']['lane'], 'quick')
        grown = copy.deepcopy(kept['contract']); grown['test_adequacy'] = {'version': 1, 'required': True}  # lane left in
        moved = tasks.revise('grow', grown, expected_revision=kept['revision'])
        self.assertNotIn('lane', moved['contract'])

    def test_parser_comes_from_executable_and_module_not_substrings(self):
        from ase.quick import _parser
        self.assertEqual(_parser(['python', '-m', 'unittest', 'tests.test_node_bridge']), {'parser': 'unittest'})
        self.assertEqual(_parser(['C:/Py/python.exe', '-m', 'pytest', '-q']), {'parser': 'pytest'})
        self.assertEqual(_parser(['npm.cmd', 'test']), {'parser': 'node'})
        self.assertEqual(_parser(['make', 'check']), {})
        self.assertEqual(_parser(['uv', 'run', 'pytest']), {'parser': 'pytest'})
        self.assertEqual(_parser(['yarn.ps1', 'test']), {'parser': 'node'})

    def test_a_change_before_the_approval_is_checked_or_named(self):
        import subprocess
        from ase.gates import source_snapshot
        from ase.state import read_record
        repo = self.store.repo
        for args in (('config', 'user.email', 'q@example.invalid'), ('config', 'user.name', 'q'), ('add', '-A'),
                     ('commit', '-qm', 'base'), ('branch', 'basebr')):
            subprocess.run(['git', '-C', str(repo), *args], check=True)
        tasks = TaskService(self.store)
        for task_id, base in (('with-base', 'basebr'), ('without-base', None)):
            result = start(self.store, task_id=task_id, request='r', resources=['src'], test_command='pytest', summary='s',
                           user_message_ref='chat:1', base=base)
            (repo / 'early.py').write_text('EARLY = 1\n', encoding='utf-8')
            (repo / 'src' / 'app.py').write_text('X = 9\n', encoding='utf-8')
            approved = tasks.approve(task_id, proposal_hash=result['proposal_hash'], user_message_ref='chat:2',
                                     approved_stage_ids=['implement'])
            before = read_record(self.store.db, 'approval_baseline', task_id)['payload']['files']['src/app.py']
            now = source_snapshot(self.store, tasks.snapshot(task_id)['contract'], task_id=task_id)['files']['src/app.py']
            with self.subTest(base=base):
                self.assertEqual(before != now, base is not None)
                self.assertIn('the gate will not check these changes: ' + ('early.py.' if base else 'src/app.py, early.py.'),
                              approved['baseline_warning'])
            (repo / 'early.py').unlink()
            subprocess.run(['git', '-C', str(repo), 'checkout', '-q', 'src/app.py'], check=True)

    def test_work_already_committed_on_either_branch_is_not_part_of_the_task(self):
        import subprocess
        from ase.gates import source_snapshot
        from ase.state import read_record
        repo = self.store.repo

        def commit(name):
            (repo / name).write_text('OTHER = 1\n', encoding='utf-8')
            for args in (('add', '-A'), ('commit', '-qm', name)):
                subprocess.run(['git', '-C', str(repo), *args], check=True)
        for args in (('config', 'user.email', 'q@example.invalid'), ('config', 'user.name', 'q')):
            subprocess.run(['git', '-C', str(repo), *args], check=True)
        commit('start.py')
        subprocess.run(['git', '-C', str(repo), 'checkout', '-qb', 'basebr'], check=True)
        commit('others.py')
        subprocess.run(['git', '-C', str(repo), 'checkout', '-q', '-b', 'feature', 'HEAD~1'], check=True)
        commit('earlier_task.py')
        for name in ('start.py', 'earlier_task.py'):
            (repo / name).write_bytes(b'OTHER = 1\r\n')
        tasks = TaskService(self.store)
        result = start(self.store, task_id='second', request='r', resources=['src', 'earlier_task.py'], test_command='pytest',
                       summary='s', user_message_ref='chat:1', base='basebr')
        self.assertEqual(result['tell_owner_in_plan'],
                         ['Committed on this branch before the task, so its checks do not cover it: earlier_task.py'])
        tasks.approve('second', proposal_hash=result['proposal_hash'], user_message_ref='chat:2', approved_stage_ids=['implement'])
        before = read_record(self.store.db, 'approval_baseline', 'second')['payload']['files']
        self.assertEqual(before, source_snapshot(self.store, tasks.snapshot('second')['contract'], task_id='second')['files'])

    def test_work_of_others_merged_after_the_start_is_explained(self):
        from ase.review.justification import merged_work
        from ase.state import read_record
        repo = self.store.repo

        def git(*args):
            subprocess.run(['git', '-C', str(repo), '-c', 'user.email=q@example.invalid', '-c', 'user.name=q', *args], check=True)
        git('add', '-A')
        git('commit', '-qm', 'base')
        git('branch', 'basebr')
        git('checkout', '-qb', 'feature')
        tasks = TaskService(self.store)
        result = start(self.store, task_id='m', request='r', resources=['src'], test_command='pytest', summary='s',
                       user_message_ref='chat:1', base='basebr')
        tasks.approve('m', proposal_hash=result['proposal_hash'], user_message_ref='chat:2', approved_stage_ids=['implement'])
        baseline, contract = read_record(self.store.db, 'approval_baseline', 'm')['payload'], tasks.snapshot('m')['contract']
        self.assertIsNone(merged_work(self.store, contract, baseline))
        git('checkout', '-q', 'basebr')
        (repo / 'others.py').write_text('OTHER = 1\n', encoding='utf-8')
        git('add', '-A')
        git('commit', '-qm', 'others')
        git('checkout', '-q', 'feature')
        git('merge', '-q', '--no-ff', '--no-edit', 'basebr')
        self.assertIn('come from that merge', merged_work(self.store, contract, baseline))

    def test_a_base_needs_a_repository_and_a_workspace_below_its_top_starts_from_the_approval(self):
        ask = {'request': 'r', 'resources': ['app.py'], 'test_command': 'pytest', 'summary': 's', 'user_message_ref': 'chat:1',
               'base': 'basebr'}
        plain = Path(self.temp.name) / 'plain'
        (plain / 'orders' / '.git').mkdir(parents=True)
        store = Store(plain, Path(self.temp.name) / 'plain-state')
        self.addCleanup(store.close)
        with self.assertRaisesRegex(ValueError, r'one of its clones \(orders\)'):
            start(store, task_id='p', **ask)
        repo = self.store.repo
        for args in (('add', '-A'), ('-c', 'user.email=q@example.invalid', '-c', 'user.name=q', 'commit', '-qm', 'base'),
                     ('branch', 'basebr')):
            subprocess.run(['git', '-C', str(repo), *args], check=True)
        below = Store(repo / 'src', Path(self.temp.name) / 'below-state')
        self.addCleanup(below.close)
        start(below, task_id='b', **ask)
        self.assertNotIn('repository', TaskService(below).snapshot('b')['contract'])

    def test_a_status_stored_by_an_earlier_version_names_the_whole_path(self):
        from ase.state import transaction, write_record
        from ase.tasks import changed_before_approval
        for stored, expected in (('M src/app.py\0 M b.py', ['src/app.py', 'b.py']), (' M src/app.py', ['src/app.py']),
                                 ('M  src/app.py', ['src/app.py']), ('MM src/app.py', ['src/app.py']), ('?? a b.py', ['a b.py'])):
            task_id = 'stored-' + stored
            with transaction(self.store.db) as db:
                write_record(db, 'approval_baseline', task_id, {'dirty': stored}, expected_revision=0)
            with self.subTest(stored=stored):
                self.assertEqual(changed_before_approval(self.store, task_id), expected)

    def test_quick_lane_refused_when_the_branch_is_already_too_big(self):
        import subprocess
        repo = self.store.repo
        for args in (('config', 'user.email', 'q@example.invalid'), ('config', 'user.name', 'q')):
            subprocess.run(['git', '-C', str(repo), *args], check=True)
        subprocess.run(['git', '-C', str(repo), 'add', '-A'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'base'], check=True)
        subprocess.run(['git', '-C', str(repo), 'branch', 'basebr'], check=True)
        (repo / 'src' / 'big.py').write_text(''.join(f'v{i} = {i}\n' for i in range(400)), encoding='utf-8')
        subprocess.run(['git', '-C', str(repo), 'add', '-A'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-qm', 'big'], check=True)
        with self.assertRaisesRegex(ValueError, 'quick lane cannot finish here'):
            start(self.store, task_id='late', request='r', resources=['src'], test_command='pytest', summary='s',
                  user_message_ref='chat:1', base='basebr')
        with patch('ase.ci_check._diff_files', side_effect=ValueError('numstat unreadable')), \
                self.assertRaisesRegex(ValueError, 'could not be measured against basebr: .*numstat unreadable'):
            start(self.store, task_id='unmeasured', request='r', resources=['src'], test_command='pytest', summary='s',
                  user_message_ref='chat:1', base='basebr')

    def test_required_adequacy_and_lane_cannot_coexist(self):
        base = contract(task_id='t', request='r', resources=['src'], test_command='pytest', source='chat:1', backend='claude')
        with self.assertRaisesRegex(ValueError, 'remove lane'):
            validate_contract_v2({**base, 'test_adequacy': {'version': 1, 'required': True}})

    def test_windows_paths_survive_argv_splitting(self):
        from ase import quick
        with patch.object(quick.os, 'name', 'nt'):
            self.assertEqual(quick._argv(r'"C:\Program Files\Python\python.exe" -m pytest tests'),
                             [r'C:\Program Files\Python\python.exe', '-m', 'pytest', 'tests'])
            self.assertEqual(quick._argv(r'C:\Py\python.exe -m pytest'), [r'C:\Py\python.exe', '-m', 'pytest'])

    def test_lane_is_refused_for_riskier_or_multi_stage_work(self):
        base = contract(task_id='t', request='r', resources=['src'], test_command='pytest', source='chat:1', backend='claude')
        validate_contract_v2(copy.deepcopy(base))
        for change in ({'risk': 'MEDIUM'}, {'stages': base['stages'] + [{'id': 'docs', 'acceptance_ids': ['AC1'], 'depends_on': []}]},
                       {'lane': 'fast'}):
            broken = {**copy.deepcopy(base), **change}
            with self.subTest(change=list(change)), self.assertRaises(ValueError):
                validate_contract_v2(broken)

    def test_unknown_prompt_reference_and_missing_resource_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'Unknown captured prompt'):
            start(self.store, task_id='a', request='r', resources=['src'], test_command='pytest', summary='s',
                  user_message_ref='prompt:0000000000000000')
        with self.assertRaisesRegex(ValueError, 'resource'):
            start(self.store, task_id='b', request='r', resources=[], test_command='pytest', summary='s',
                  user_message_ref='chat:1')



class EarlyRefusalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='ase-early-')
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        self.write('src/app.py', 'X = 1\n')
        self.write('src/table.py', ''.join(f'V{i} = {i}\n' for i in range(200)))
        self.git('init', '-q', '-b', 'main')
        self.commit('base')
        self.store = Store(self.repo, Path(self.temp.name) / 'state')
        self.addCleanup(self.store.close)
        self.tasks = TaskService(self.store)
        self.approve('fix-x')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.repo), '-c', 'user.email=q@example.invalid', '-c', 'user.name=q', *args], check=True)

    def write(self, name, text, newline='\n'):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8', newline=newline)

    def commit(self, message):
        self.git('add', '-A')
        self.git('commit', '-qm', message)

    def approve(self, task_id, **changes):
        plan = {'request': 'X must be 2', 'resources': ['.'], 'test_command': 'pytest', 'summary': 'Set X to 2',
                'user_message_ref': 'chat:1', 'base': 'main', **changes}
        result = start(self.store, task_id=task_id, **plan)
        self.tasks.approve(task_id, proposal_hash=result['proposal_hash'], user_message_ref='chat:2',
                           approved_stage_ids=['implement'])
        return result

    def refusal(self, task_id='fix-x'):
        from ase.workflow import WorkflowController
        messages = set()
        for stage in (None, 'implement'):
            with patch('ase.review.service._build_backend_chains', side_effect=RuntimeError('sessions follow')), \
                    patch('ase.review.service._refuse_early'), self.assertRaises((ValueError, RuntimeError)) as raised:
                WorkflowController(self.store, runner=None).verify(task_id, stage)
            messages.add(str(raised.exception))
        self.assertEqual(len(messages), 1, messages)
        return messages.pop()

    def test_the_list_of_hunks_names_the_same_problems(self):
        from argparse import Namespace
        from ase.__main__ import _justification_command
        self.write('src/app.py', 'X = 2  # the new value\n')

        def problems():
            return _justification_command(self.store, self.tasks, self.tasks.snapshot('fix-x'), 'hunks',
                                          Namespace(task_id='fix-x'))['problems']
        self.assertEqual(len(problems()), 2)
        self.assertTrue(self.refusal().startswith('; '.join(problems()) + '. '))
        self.write('src/app.py', 'X = 2\n')
        self.write('tests/test_app.py', 'def test_x():\n    assert True\n')
        self.assertEqual(problems(), [])

    def test_a_small_tested_change_reaches_its_sessions(self):
        self.write('src/app.py', 'X = 2\n')
        self.write('tests/test_app.py', 'def test_x():\n    assert True\n')
        self.assertEqual(self.refusal(), 'sessions follow')

    def test_a_change_over_the_quick_budget_is_refused_before_any_session(self):
        self.write('src/app.py', 'X = 2\n')
        self.write('tests/fixtures/big.json', ''.join(f'{i}\n' for i in range(299)))
        self.assertRegex(self.refusal(), r'Quick lane exceeded \(2 files / 301 lines > 15 / 300\).*No acceptance or review session was started')
        self.write('tests/fixtures/big.json', ''.join(f'{i}\n' for i in range(298)))
        self.assertEqual(self.refusal(), 'sessions follow')
        for i in range(14):
            self.write(f'tests/fixtures/{i}.txt', 'x\n')
        self.assertIn('Quick lane exceeded (16 files / ', self.refusal())

    def test_a_quick_change_without_a_test_is_refused_and_documents_alone_are_not(self):
        self.write('README.md', 'X is 2\n')
        self.assertEqual(self.refusal(), 'sessions follow')
        self.write('src/app.py', 'X = 2\n')
        self.assertIn('without adding or changing a test file: add a test', self.refusal())

    def test_a_new_comment_and_a_framework_name_are_refused_before_any_session(self):
        self.write('tests/test_app.py', 'def test_x():\n    assert True\n')
        self.write('src/app.py', 'X = 2  # the new value\n')
        self.assertIn('src/app.py:1', self.refusal())
        self.write('src/app.py', 'X = 2\nLOG = ".devframework/local/log"\n')
        self.assertIn('Added lines of src/app.py mention the framework (.devframework)', self.refusal())
        self.git('remote', 'add', 'origin', 'https://github.com/artem0513/DevelopmentFramework.git')
        self.assertEqual(self.refusal(), 'sessions follow')

    def test_an_added_key_is_refused_without_printing_it(self):
        key = 'ghp_' + 'a1B2c3D4e5F6g7H8i9J0k1L2'
        self.write('tests/test_app.py', 'def test_x():\n    assert True\n')
        self.write('src/app.py', f"X = '{key}'\n")
        refusal = self.refusal()
        self.assertIn('Added lines of src/app.py hold a key', refusal)
        self.assertNotIn(key, refusal)

    def test_work_that_was_there_before_the_task_leaves_the_quick_limits_to_finish(self):
        self.write('tests/test_first.py', 'def test_x():\n    assert False\n')
        self.approve('test-first')
        self.write('src/app.py', 'X = 2\n')
        self.assertEqual(self.refusal('test-first'), 'sessions follow')
        self.write('src/table.py', ''.join(f'T{i} = {i}\n' for i in range(200)))
        self.assertIn('Quick lane exceeded (2 files / 402 lines', self.refusal('test-first'))
        self.git('checkout', '-q', 'src/table.py')
        self.git('checkout', '-qb', 'feature')
        self.commit('first task with its test')
        self.approve('second')
        self.write('src/app.py', 'X = 3\n')
        self.assertEqual(self.refusal('second'), 'sessions follow')
        self.write('src/app.py', 'X = 3  # the new value\n')
        self.assertIn('src/app.py:1', self.refusal('second'))

    def test_the_quick_limits_follow_the_branch_the_owner_named(self):
        self.git('checkout', '-qb', 'develop')
        self.write('others.py', 'OTHER = 1\n')
        self.commit('work of the team')
        self.git('checkout', '-qb', 'feature')
        for task_id, base in (('named', 'develop'), ('elsewhere', 'main'), ('unnamed', None)):
            self.approve(task_id, base=base)
        self.write('src/app.py', 'X = 2\n')
        self.assertIn('without adding or changing a test file', self.refusal('named'))
        self.assertEqual(self.refusal('elsewhere'), 'sessions follow')
        self.assertEqual(self.refusal('unnamed'), 'sessions follow')
        self.commit('left to finish')
        self.assertEqual(self.refusal('named'), 'sessions follow')

    def test_what_git_does_not_count_as_lines_or_does_not_commit_is_not_measured(self):
        self.write('.gitattributes', '*.lock -diff\n*.snap binary\n*.csv filter=pointer\n')
        self.write('.gitignore', '.env.local\n')
        self.commit('attributes')
        self.approve('generated', resources=['src', 'tests', '.env.local'])
        self.write('tests/test_app.py', 'def test_x():\n    assert True\n')
        many = ''.join(f'{i}\n' for i in range(400))
        self.write('.env.local', many + 'LOG=.devframework/local/log\n')
        for name in ('deps.lock', 'page.snap', 'rows.csv'):
            self.write('src/' + name, many)
        key = 'ghp_' + 'a1B2c3D4e5F6g7H8i9J0k1L2\n'
        self.write('src/key.csv', key + 'development framework\n')
        self.write('src/words.lock', 'development framework\n')
        self.assertEqual(self.refusal('generated'), 'sessions follow')
        self.write('src/rows.txt', many)
        self.assertIn('Quick lane exceeded (7 files / 402 lines', self.refusal('generated'))
        (self.repo / 'src/rows.txt').unlink()
        self.write('src/words.lock', key)
        self.assertIn('Added lines of src/words.lock hold a key', self.refusal('generated'))

    def test_a_moved_file_and_a_reordered_test_are_no_new_text(self):
        self.write('setup/ignore.txt', '.devframework/\n')
        self.write('tests/test_order.py', 'ORDER = [\n    1,\n    2,\n]\n')
        self.commit('tracked before')
        self.approve('move')
        self.write('config/ignore.txt', '.devframework/\n')
        (self.repo / 'setup' / 'ignore.txt').unlink()
        self.write('tests/test_order.py', 'ORDER = [\n    2,\n    1,\n]\n')
        self.assertEqual(self.refusal('move'), 'sessions follow')

    def test_a_repository_of_another_user_is_read_like_the_rest_of_the_verification(self):
        from ase import inspection
        self.write('src/app.py', 'X = 2\n')
        self.write('tests/test_app.py', 'def test_x():\n    assert True\n')
        plain = inspection._environment
        with patch.object(inspection, '_environment', lambda *args: {**plain(*args), 'GIT_TEST_ASSUME_DIFFERENT_OWNER': '1'}), \
                patch.dict(os.environ, {'GIT_TEST_ASSUME_DIFFERENT_OWNER': '1'}):
            self.assertEqual(self.refusal(), 'sessions follow')

    def test_line_endings_and_lines_that_were_there_before_do_not_count(self):
        self.write('src/table.py', 'V7 = 70\n' + ''.join(f'V{i} = {i}\n' for i in range(200) if i != 7), newline='\r\n')
        self.write('src/app.py', 'X = 1\n', newline='\r\n')
        self.write('tests/test_app.py', ''.join(f'T{i} = {i}\n' for i in range(298)))
        self.assertEqual(self.refusal(), 'sessions follow')

    def test_after_a_commit_only_finish_measures_the_branch(self):
        self.write('others.py', ''.join(f'O{i} = {i}\n' for i in range(400)))
        self.commit('work of others')
        self.write('src/app.py', 'X = 2\n')
        self.assertEqual(self.refusal(), 'sessions follow')

    def test_the_full_path_has_no_size_or_test_limit_here(self):
        task = self.tasks.snapshot('fix-x')
        full = {**copy.deepcopy(task['contract']), 'test_adequacy': {'version': 1, 'required': True}}
        full.pop('lane')
        task = self.tasks.revise('fix-x', full, expected_revision=task['revision'])
        self.write('src/app.py', ''.join(f'X{i} = {i}\n' for i in range(400)))
        from ase.finish import unfinishable
        from ase.gates import source_snapshot
        from ase.state import read_record
        self.assertTrue(read_record(self.store.db, 'approval_baseline', 'fix-x')['payload'])
        self.assertEqual(unfinishable(self.store, task, source_snapshot(self.store, task['contract'], task_id='fix-x')), [])

    def test_a_plan_that_names_the_framework_is_reported_with_the_proposal(self):
        result = self.approve('log', summary='Write each decision to .devframework/local/decisions')
        self.assertEqual(len(result['warnings']), 1)
        self.assertIn('The plan mentions the framework (.devframework)', result['warnings'][0])
        self.assertNotIn('warnings', self.approve('plain', summary='Write each decision with the quick lane'))
        self.git('remote', 'add', 'origin', 'https://github.com/artem0513/DevelopmentFramework.git')
        self.assertNotIn('warnings', self.approve('own', summary='Move .devframework/local/decisions'))


if __name__ == '__main__':
    unittest.main()
