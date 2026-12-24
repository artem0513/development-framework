import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ase import ci_check
from ase.review import existing_code as search, justification_sessions as sessions, service
from ase.review.complexity import count
from ase.review.existing_code import IDIOM_PLACES, existing_code
from ase.review.hunks import diff_hunks, patterns_from
from ase.runner import verify_receipt
from ase.state import read_record
from test_change_justification import PROVIDER, GateFixture
import test_review_packet
from test_review_packet import PacketFixture
from test_runner import patched_verify_receipt

PATTERNS = patterns_from('')
WORKING_DAYS = '''def working_days(start, end, holidays):
    days = [start + timedelta(offset) for offset in range((end - start).days)]
    if not holidays:
        return len([day for day in days if day.weekday() < SATURDAY])
    return len([day for day in days if day.weekday() < SATURDAY and day not in holidays])
'''
COPIED = WORKING_DAYS.replace('working_days', 'delivery_time')
RENAMED = '''def delivery_time(ordered, due, closed):
    dates = [ordered + timedelta(step) for step in range((due - ordered).days)]
    if not closed:
        return len([date for date in dates if date.weekday() < SATURDAY])
    return len([date for date in dates if date.weekday() < SATURDAY and date not in closed])
'''
SHARED = 'src/shared/dates.py'
ORDERS = 'src/orders/export.py'
ANSWERING_PROVIDER = PROVIDER + (
    " if purpose == 'complexity_review':\n"
    "  payload['hit_answers'] = [{'item': n + 1, 'at': hit['at'], 'fits': pathlib.Path('fits').exists(),\n"
    "   'why': 'Scripted answer.'} for n, thing in enumerate(request['handoff']['new_things']) for hit in thing.get('hits', [])]\n")


def searched(before, after):
    files = [(path, before.get(path), after.get(path)) for path in sorted({*before, *after})
             if before.get(path) != after.get(path)]
    hunks = diff_hunks(files, PATTERNS)
    return existing_code(count(hunks, PATTERNS)[0], hunks, after, PATTERNS)


def hits(before, after, kind='functions'):
    return [hit for thing in searched(before, after) if thing['kind'] == kind for hit in thing.get('hits', [])]


class SearchTests(unittest.TestCase):
    before = {SHARED: 'SATURDAY = 5\n\n\n' + WORKING_DAYS, ORDERS: 'ROWS = []\n'}

    def added(self, code, path=ORDERS, before=None):
        before = self.before if before is None else before
        return before, {**before, path: before.get(path, '') + '\n\n' + code}

    def test_a_copied_helper_is_found_anywhere_in_the_repository_also_with_other_variable_names(self):
        for name, code in (('copied', COPIED), ('renamed', RENAMED)):
            with self.subTest(name):
                found, = hits(*self.added(code))
                self.assertEqual(found['at'], SHARED + ':4')
                self.assertEqual(found['excerpt'][0], '4: def working_days(start, end, holidays):')
                self.assertIn('8: return len([day for day in days if day.weekday() < SATURDAY and day not in holidays])',
                              found['excerpt'])

    def test_the_lines_of_a_repeated_function_are_reported_once(self):
        found = searched(*self.added(COPIED))
        self.assertEqual({thing['kind'] for thing in found}, {'functions', 'conditions'})
        self.assertEqual([thing['kind'] for thing in found if 'hits' in thing], ['functions'])

    def test_two_new_copies_name_each_other_once(self):
        before = {ORDERS: 'ROWS = []\n'}
        after = {ORDERS: 'ROWS = []\n\n\n' + COPIED, SHARED: WORKING_DAYS}
        self.assertEqual([hit['at'] for hit in hits(before, after)], [SHARED + ':1'])

    def test_a_hit_names_the_function_around_it_also_after_a_nested_one_and_a_wrapped_heading(self):
        nested = '    def shifted(day):\n        return day + timedelta(1)\n'
        heading, body = WORKING_DAYS.split('\n', 1)
        for name, code in (('nested', heading + '\n' + nested + body),
                           ('wrapped', 'def working_days(\n    start, end, holidays\n):\n' + body)):
            with self.subTest(name):
                before = {SHARED: 'SATURDAY = 5\n\n\n' + code, ORDERS: 'ROWS = []\n'}
                self.assertEqual([hit['at'] for hit in hits(*self.added(COPIED, before=before))], [SHARED + ':4'])

    def test_a_long_unbroken_word_in_the_repository_does_not_stall_the_search(self):
        before, after = self.added(COPIED)
        blob = {'src/shared/blob.py': 'A' * 200000 + '\n'}
        started = time.monotonic()
        self.assertEqual(len(hits({**before, **blob}, {**after, **blob})), 1)
        self.assertLess(time.monotonic() - started, 30)

    def test_shared_literals_and_calls_are_found_when_no_line_is_repeated(self):
        before = {'src/shared/codes.py': "def clean(value):\n    text = normalize('NFKC', value)\n"
                                         "    return text.translate(INVISIBLE)\n", ORDERS: 'ROWS = []\n'}
        code = "def order_code(row):\n    return normalize('NFKC', row.code).translate(HIDDEN_MARKS).upper()\n"
        self.assertEqual([hit['at'] for hit in hits(*self.added(code, before=before))], ['src/shared/codes.py:1'])

    def test_a_similar_name_is_a_hint_and_no_hit(self):
        code = 'def working_days_left(order):\n    return order.promised - order.spent\n'
        thing, = searched(*self.added(code))
        self.assertNotIn('hits', thing)
        self.assertEqual(thing['similar_names'], [SHARED + ':4 def working_days(start, end, holidays):'])

    def test_a_moved_function_repeats_nothing(self):
        after = {SHARED: 'SATURDAY = 5\n', ORDERS: 'ROWS = []\n\n\n' + WORKING_DAYS}
        self.assertEqual([thing for thing in searched(self.before, after) if 'hits' in thing], [])

    def test_test_files_neither_ask_nor_answer(self):
        before, after = self.added(COPIED, path='tests/test_export.py')
        self.assertEqual([thing for thing in searched(before, after) if 'hits' in thing], [])
        only_in_tests = {'tests/test_dates.py': WORKING_DAYS, ORDERS: 'ROWS = []\n'}
        self.assertEqual(hits(*self.added(COPIED, before=only_in_tests)), [])

    def test_only_code_is_searched_and_a_commented_line_is_no_code(self):
        for path, expected in (('src/orders/export.py', True), ('src/orders/export.cs', True), ('src/orders/export.lua', True),
                               ('src/logo.png', False), ('lib/pdf.dll', False), ('docs/export.md', False),
                               ('src/settings.json', False), ('src/api_pb2.py', False)):
            with self.subTest(path):
                self.assertEqual(search.searched(path), expected)
        for path, text in ((SHARED, ''.join('#' + line.strip() + '\n' for line in WORKING_DAYS.splitlines())),
                           ('src/shared/dates.js', '/*\n' + WORKING_DAYS + '*/\n')):
            with self.subTest(path):
                self.assertEqual(hits(*self.added(COPIED, before={path: text, ORDERS: 'ROWS = []\n'})), [])

    def test_a_clean_change_adds_nothing_to_the_list(self):
        code = "def total(rows):\n    return sum(row.price * row.amount for row in rows)\n"
        before, after = self.added(code)
        hunks = diff_hunks([(ORDERS, before[ORDERS], after[ORDERS])], PATTERNS)
        things = count(hunks, PATTERNS)[0]
        self.assertTrue(things)
        self.assertEqual(existing_code(things, hunks, after, PATTERNS), things)

    def test_an_idiom_of_the_project_is_no_hit(self):
        line = '    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=COMPACT)\n'
        for places, expected in ((IDIOM_PLACES, 3), (IDIOM_PLACES + 1, 0)):
            before = {'src/part%d.py' % index: 'def encode%d(payload):\n' % index + line for index in range(places)}
            with self.subTest(places=places):
                self.assertEqual(len(hits(*self.added('def packed(payload):\n' + line, before=before))), expected)

    def test_a_block_copied_to_many_places_is_still_found(self):
        before = {'src/part%d.py' % index: WORKING_DAYS for index in range(IDIOM_PLACES + 1)}
        self.assertEqual(len(hits(*self.added(RENAMED, before=before))), search.MAX_HITS)

    def test_shared_literals_come_before_shared_calls(self):
        before = {'src/a.py': 'def first(row):\n    return trimmed(padded(row))\n',
                  'src/b.py': "def second():\n    return 'order-export', 'utf-8-sig'\n", ORDERS: 'ROWS = []\n'}
        code = "def order_file(rows):\n    return trimmed(padded(rows.head)), 'order-export', 'utf-8-sig', rows.tail\n"
        self.assertEqual([hit['at'] for hit in hits(*self.added(code, before=before))], ['src/b.py:1', 'src/a.py:1'])

    def test_repeated_lines_come_before_shared_literals(self):
        before = {'src/a.py': "def labels():\n    return 'net-amount', 'half-even', 'order-total'\n",
                  'src/b.py': "def order_total(rows):\n    total = summed(rows, 'net-amount', scale)\n"
                              "    return rounded(total, 'half-even')\n", ORDERS: 'ROWS = []\n'}
        code = ("def invoice_total(rows):\n    total = summed(rows, 'net-amount', scale)\n"
                "    checked(total, 'half-even')\n    return total, 'order-total'\n")
        self.assertEqual([hit['at'] for hit in hits(*self.added(code, before=before))][:1], ['src/b.py:1'])

    def test_error_handling_in_many_places_is_no_hit(self):
        steps = '    err = %s(order)\n    if err is not None:\n        return err\n'
        before = {'src/part%d.py' % index: 'def step%d(order):\n' % index + steps % ('one%d' % index) + steps % ('two%d' % index)
                  for index in range(IDIOM_PLACES)}
        self.assertEqual(hits(*self.added('def save(order):\n' + steps % 'validate' + steps % 'store', before=before)), [])

    def test_a_line_that_starts_like_a_comment_of_another_language_is_code(self):
        price = ('def net_price(order):\n    return (order.amount\n            * order.rate_for(order.region)\n'
                 '            * order.discount_for(order.month))\n')
        found, = hits(*self.added(price.replace('net_price', 'invoice_price'), before={SHARED: price, ORDERS: 'ROWS = []\n'}))
        self.assertIn('3: * order.rate_for(order.region)', found['excerpt'])

    def test_only_code_files_are_read(self):
        before, after = self.added(COPIED)
        hunks = diff_hunks([(ORDERS, before[ORDERS], after[ORDERS])], PATTERNS)
        with patch.object(search, 'read_corpus', return_value=SimpleNamespace(texts=after)) as read:
            things, _ = search.things_with_hits(Path('.'), hunks, [*after, 'src/logo.png', 'docs/export.md'], PATTERNS)
        self.assertEqual(list(read.call_args.args[1]), sorted(after))
        self.assertTrue([thing for thing in things if 'hits' in thing])


class GateTests(unittest.TestCase):
    places = [SHARED + ':4', 'src/shared/calendar.py:9']

    def gate(self, answers, existing='none found', owner=None):
        thing = {'hunk': ORDERS + '#1', 'kind': 'functions', 'line': 'def delivery_time(ordered, due, closed):',
                 'hits': [{'at': at, 'excerpt': []} for at in self.places]}
        plain = {'hunk': ORDERS + '#1', 'kind': 'conditions', 'line': 'if closed:'}
        payload = {'existing_mechanisms': [{'item': 1, 'existing': existing, 'reason': 'searched'},
                                           {'item': 2, 'existing': 'none found', 'reason': 'searched'}],
                   'hit_answers': answers}
        entries = {ORDERS + '#1': {'owner_approval': owner}} if owner else {}
        with patch.object(sessions, '_payload', return_value=payload):
            return sessions.complexity_gate({}, [thing, plain], entries)

    def answer(self, at, fits=False, why='It counts calendar days for invoices.', item=1):
        return {'item': item, 'at': at, 'fits': fits, 'why': why}

    def test_none_found_needs_the_reason_for_every_hit(self):
        settled = [self.answer(at) for at in self.places]
        self.assertEqual(self.gate(settled), ([], []))
        for name, answers in (('no answers', []), ('one hit left out', settled[:1]),
                              ('another item', [settled[0], self.answer(self.places[1], item=2)]),
                              ('blank reason', [settled[0], self.answer(self.places[1], why=' ')])):
            with self.subTest(name):
                found, _ = self.gate(answers)
                self.assertEqual(len(found), 2 if name == 'no answers' else 1)
                self.assertIn('repeats ' + self.places[1] + ': the check does not say why that place does not fit', found[-1])

    def test_a_hit_that_fits_is_a_finding_the_owner_can_decide(self):
        answers = [self.answer(self.places[0], fits=True, why='Same count, other names.'), self.answer(self.places[1])]
        found, _ = self.gate(answers)
        self.assertEqual(found, ['Complexity check: new functions in ' + ORDERS + '#1 repeats ' + self.places[0]
                                 + ': Same count, other names.'])
        quoted = {'ref': 'chat:owner-reply', 'quote': 'Keep both counts.'}
        self.assertEqual(self.gate(answers, owner=quoted), ([], found))

    def test_a_cited_mechanism_is_one_finding_without_its_hits(self):
        found, _ = self.gate([], existing=SHARED + ':4 working_days')
        self.assertEqual(len(found), 1)
        self.assertIn('could use the existing ' + SHARED + ':4', found[0])

    def test_the_session_must_answer_each_hit_and_nothing_more_without_hits(self):
        base = {'type': 'object', 'properties': {}, 'required': []}
        thing = {'hunk': 'a#1', 'kind': 'functions', 'line': 'def f():'}
        self.assertNotIn('hit_answers', sessions.schema(base, sessions.COMPLEXITY, ['a#1'], ['R1'], [thing])['properties'])
        repeated = {**thing, 'hits': [{'at': at, 'excerpt': []} for at in self.places]}
        schema = sessions.schema(base, sessions.COMPLEXITY, ['a#1'], ['R1'], [thing, repeated, repeated])
        self.assertIn('hit_answers', schema['required'])
        rows = schema['properties']['hit_answers']
        self.assertEqual((rows['minItems'], rows['maxItems']), (4, 4))
        self.assertEqual(rows['items']['properties']['at']['enum'], sorted(self.places))


@unittest.skipUnless(shutil.which('git'), 'git required')
class MergeCheckTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ase-existing-code-')
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'ci@example.invalid')
        self.git('config', 'user.name', 'ci')
        self.commit({SHARED: WORKING_DAYS, ORDERS: 'ROWS = []\n'})
        self.git('checkout', '-q', '-b', 'feature')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.repo), *args], check=True, capture_output=True)

    def commit(self, files):
        for path, text in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text, encoding='utf-8', newline='\n')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'Change')

    def repeated(self):
        result = ci_check.run(self.repo, 'main')
        self.assertEqual(result['status'], 'PASS', result)
        return [row for row in result['findings'] if row['check'].startswith('repeated_code')]

    def test_the_merge_check_names_the_repeated_code_without_a_task_and_does_not_fail(self):
        self.commit({ORDERS: 'ROWS = []\n\n\n' + RENAMED})
        finding, = self.repeated()
        self.assertEqual(finding['level'], 'INFO')
        self.assertEqual(finding['paths'], [ORDERS + ': def delivery_time(ordered, due, closed): repeats ' + SHARED
                                            + ':1 def working_days(start, end, holidays):'])

    def test_a_clean_change_and_a_moved_function_are_not_mentioned(self):
        self.commit({ORDERS: 'ROWS = []\n\n\ndef total(rows):\n    return sum(row.price * row.amount for row in rows)\n'})
        self.assertEqual(self.repeated(), [])
        self.commit({SHARED: 'SATURDAY = 5\n', 'src/shared/calendar.py': WORKING_DAYS})
        self.assertEqual(self.repeated(), [])

    def test_a_change_without_new_things_does_not_read_the_repository(self):
        self.commit({ORDERS: 'ROWS = [1]\n'})
        with patch('ase.review.existing_code.existing_code', side_effect=AssertionError('searched')):
            self.assertEqual(self.repeated(), [])

    def test_a_list_that_was_cut_is_said(self):
        self.commit({ORDERS: 'ROWS = []\n\n\n' + RENAMED})
        with patch('ase.review.complexity.MAX_ITEMS', 1):
            cut = self.repeated()[-1]
        self.assertEqual((cut['level'], cut['check']), ('INFO', 'repeated_code_not_checked'))
        self.assertIn('the first 1 of 2 new things', cut['message'])

    def test_a_search_that_cannot_run_is_said_and_does_not_fail(self):
        self.commit({ORDERS: 'ROWS = []\n\n\n' + RENAMED})
        with patch.object(ci_check, 'repeated_code', side_effect=IndexError('unreadable tree')):
            finding, = self.repeated()
        self.assertEqual((finding['level'], finding['check']), ('INFO', 'repeated_code_not_checked'))
        self.assertIn('unreadable tree', finding['message'])


class ManagedTaskTests(GateFixture):
    helper, copy = 'shared/dates.py', 'alpha/delivery.py'

    def setUp(self):
        super().setUp()
        self.run_git(self.repo, 'checkout', '-q', 'master')
        (self.repo / 'shared').mkdir()
        (self.repo / self.helper).write_text(WORKING_DAYS, encoding='utf-8', newline='\n')
        self.run_git(self.repo, 'add', '-A')
        self.run_git(self.repo, 'commit', '-q', '-m', 'Count working days')
        self.run_git(self.repo, 'push', '-q', 'origin', 'master')
        self.run_git(self.repo, 'checkout', '-q', 'feature/rename')
        self.run_git(self.repo, 'rebase', '-q', 'master')

    def add_copy(self):
        (self.repo / self.copy).write_text(RENAMED, encoding='utf-8', newline='\n')

    def verify(self, task_id, *, fits=False):
        def seam(receipt, **kwargs):
            return {**verify_receipt(receipt, **kwargs), 'evidence_kind': 'independent_cli'}

        def started(context, task, planned, timeout):
            self.sessions += [label for label, _, _ in planned]
            return run_sessions(context, task, planned, timeout)
        self.sessions, run_sessions = [], service._run_sessions
        (self.base / 'provider').mkdir(exist_ok=True)
        if fits:
            (self.base / 'provider' / 'fits').write_text('', encoding='utf-8')
        with patch.object(test_review_packet, 'PROVIDER', ANSWERING_PROVIDER), \
                patch.object(service, '_run_sessions', new=started), \
                patch('ase.gates.verify_receipt', side_effect=seam), patched_verify_receipt(side_effect=seam):
            return PacketFixture.controller(self, task_id).verify(task_id)

    def test_the_hunk_list_and_the_session_request_show_the_code_a_new_function_repeats(self):
        self.approve('rp')
        self.add_copy()
        listed = {row['id'].split('#')[0]: row['existing_code'] for row in self.command('hunks', 'rp')['hunks']}
        thing, = listed.pop('src/svc/' + self.copy)
        self.assertEqual([hit['at'] for hit in thing['hits']], ['src/svc/' + self.helper + ':1'])
        self.assertEqual(set(map(len, listed.values())), {0})
        verdict = self.verify('rp')
        receipt = read_record(self.store.db, 'verification_justification', sessions.key('rp', None, sessions.COMPLEXITY))['payload']
        request = json.loads(Path(receipt['artifacts']['request']['path']).read_text(encoding='utf-8'))
        self.assertIn(thing, request['handoff']['new_things'])
        self.assertEqual(request['schema']['properties']['hit_answers']['minItems'], 1)
        self.assertEqual(verdict['change_justification']['open_findings'], [])
        self.assertTrue([reason for reason in verdict['reasons'] if reason.startswith('Ticket-author view: question 1')])
        self.assertEqual(self.sessions, [*sessions.LABELS.values(), 'ac', 'review'])

    def test_the_session_and_the_hunk_list_say_when_the_list_was_cut(self):
        self.approve('ct')
        self.add_copy()
        with patch('ase.review.complexity.MAX_ITEMS', 1):
            listed = self.command('hunks', 'ct')
            self.verify('ct')
        receipt = read_record(self.store.db, 'verification_justification', sessions.key('ct', None, sessions.COMPLEXITY))['payload']
        handoff = json.loads(Path(receipt['artifacts']['request']['path']).read_text(encoding='utf-8'))['handoff']
        self.assertEqual(len(handoff['new_things']), 1)
        self.assertRegex(listed['existing_code_cut'], r'^Only the first 1 of \d+ new things')
        self.assertTrue(handoff['new_things_cut'].startswith(listed['existing_code_cut']))

    def test_open_justification_findings_stop_before_the_other_sessions_start(self):
        self.approve('st')
        self.add_copy()
        verdict = self.verify('st', fits=True)
        self.assertEqual(verdict['status'], 'REJECTED')
        finding, = verdict['change_justification']['open_findings']
        self.assertIn('repeats src/svc/' + self.helper + ':1: Scripted answer.', finding)
        self.assertIn('ase task verify st', verdict['next_action'])
        with patch('ase.review.existing_code.existing_code', side_effect=AssertionError('the gate judges what the session saw')):
            self.assertIn(finding, self.gate_at_protocol_boundary('st')['rejected_reasons'])
        self.assertEqual(self.sessions, list(sessions.LABELS.values()))


if __name__ == '__main__':
    unittest.main()
