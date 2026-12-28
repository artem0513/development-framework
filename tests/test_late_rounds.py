import json
from pathlib import Path
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ase.evidence.check_inputs import MANIFEST_PATH
from ase.evidence.representation import REQUESTED_PREFIX, requested_answer
from ase.findings import LATE_ROUND, Findings, late_round_schema, listed
from ase.gates import source_snapshot
from ase.obligations import handed_over
from ase.protocol import validate_payload
from ase.review import blind, service
from ase.review.schema import REVIEW_SCHEMA_V2
from ase.state import hash_value, read_record, write_record
from ase.tasks import record_baseline
from ase.usage import task_usage
from ase.workflow import WorkflowController
import test_review_packet
from test_review_packet import FOLDERS, PacketFixture, contract

AC_REPLY = test_review_packet.PROVIDER.split('else:\n')[0]
PROVIDER = AC_REPLY + """else:
 handoff = request['handoff']
 script = json.loads(pathlib.Path('script.json').read_text(encoding='utf-8'))
 name = handoff.get('purpose') or (handoff.get('review_part') or {}).get('id') or 'review'
 reply = script.get(name + ' again' if 'requested' in handoff else name, {})
 if reply.get('crash'):
  sys.exit(3)
 fields = request['schema']['properties']['findings']['items']['properties']
 opened = {row['finding']['message']: row['id'] for row in handoff.get('finding_history', []) if row['status'] == 'OPEN'}
 findings = [{'line': 1, 'evidence': 'fixture', 'consequence': 'fixture', 'fix': 'fixture', 'occurrence_reason': 'fixture reason',
   'same_finding_id': opened.get(row['message'], ''), **row} for row in reply.get('findings', [])]
 payload = {'summary': 'Protocol fixture', 'inspected': ['src/svc'], 'limits': [], 'unverified_material': reply.get('doubts', []),
   'findings': [{field: value for field, value in row.items() if field in fields} for row in findings]}
 if opened:
  payload['finding_followup'] = [{'id': key, 'outcome': 'STILL_OPEN', 'source': '', 'evidence': 'fixture',
    **reply.get('closed', {}).get(message, {})} for message, key in opened.items()]
 if handoff.get('blind_findings'):
  payload['blind_requirement_conflicts'] = []
"""
ALPHA, BETA, LIBRARY = 'src/svc/alpha/m000.py', 'src/svc/beta/m000.py', 'src/svc/lib/u0000.py'
FIXTURE_LIMITS = {'No required executable tests configured', 'Stage incomplete: change'}
DOUBT = 'The new call depends on lib/u0000.py, which was not supplied.'
NOTED = 'Independent review could not verify material change: ' + DOUBT


def problems(verdict):
    return [reason for reason in verdict['reasons'] if reason not in FIXTURE_LIMITS]


def finding(message, occurrence='rare', severity='P2', path=ALPHA):
    return {'severity': severity, 'path': path, 'message': message, 'occurrence': occurrence}


def messages(verdict):
    return [row['message'] for row in verdict['owner_findings']]


@unittest.skipUnless(shutil.which('git'), 'git required')
class RoundFixture(PacketFixture):
    FILES_PER_FOLDER = 1
    LINES_PER_FILE = 20
    UNCHANGED_FILES = 1

    def start(self, **fields):
        self.tasks.create({**contract('late'), 'review_format': {'version': 2}, **fields})
        self.approve_current()
        record_baseline(self.store, 'late', self.tasks.snapshot('late')['contract'])

    def approve_current(self):
        task = self.tasks.snapshot('late')
        task = self.tasks.propose('late', {'summary': 'Rename', 'stage_ids': ['change']}, expected_revision=task['revision'])
        self.tasks.approve('late', proposal_hash=task['proposal_hash'], user_message_ref='test:owner-approved',
                           approved_stage_ids=['change'])

    def reach_the_third_round(self, stage_id=None):
        for name in ('first', 'second'):
            Findings(self.store).count_round(self.tasks.snapshot('late'), stage_id, name)

    def edit(self, path, text):
        target = self.root / path
        target.write_text(target.read_text(encoding='utf-8') + text + '\n', encoding='utf-8', newline='\n')

    def verify(self, stage_id=None, *, check=True, **script):
        from ase.adapters.codex import CodexAdapter
        real_probe = CodexAdapter.probe
        with patch.object(test_review_packet, 'PROVIDER', PROVIDER):
            controller = self.controller('late')
        (self.base / 'provider' / 'script.json').write_text(json.dumps(script), encoding='utf-8')
        if check:
            controller.check('late')
        with patch.object(CodexAdapter, 'probe', new=lambda adapter, *args, **kwargs: {
                **real_probe(adapter, *args, **kwargs), 'protocol_only': False}):
            return controller.verify('late', stage_id)

    def receipt(self, kind='verification', key='late:review'):
        return read_record(self.store.db, kind, key)['payload']

    def request(self, receipt=None):
        return json.loads(Path((receipt or self.receipt())['artifacts']['request']['path']).read_text(encoding='utf-8'))

    def reviews(self):
        found = [json.loads(path.read_text(encoding='utf-8'))
                 for path in (self.store.root / 'tasks/late/sessions').glob('*/request.json')]
        return sum(request['role'] == 'review' for request in found)


class LateRoundTests(RoundFixture):
    def test_a_rare_p2_blocks_two_rounds_and_is_listed_from_the_third(self):
        self.start()
        self.assertEqual(problems(self.verify(review={'findings': [finding('A remark', severity='P3')]})), [])
        rare = finding('Two runs at one moment lose a line')
        for change in ('first = 1', None, None, 'second = 2'):
            if change:
                self.edit(ALPHA, change)
            verdict = self.verify(review={'findings': [rare]})
            self.assertEqual(problems(verdict), ['P2: ' + rare['message']])
            self.assertNotIn('occurrence', json.dumps(self.request()['schema']))
            self.assertEqual(verdict['owner_findings'], [])
        self.edit(ALPHA, 'third = 3')
        verdict = self.verify(review={'findings': [rare]})
        self.assertIn(LATE_ROUND, self.request()['handoff']['instruction'])
        self.assertEqual(problems(verdict), [])
        self.assertEqual([(row['message'], row['occurrence'], row['occurrence_reason']) for row in verdict['owner_findings']],
                         [(rare['message'], 'rare', 'fixture reason')])
        self.assertEqual([row['blocking'] for row in Findings(self.store).list('late')['findings']], [False])
        self.edit(ALPHA, 'fourth = 4')
        verdict = self.verify(review={})
        self.assertEqual((problems(verdict), messages(verdict)), ([], [rare['message']]))
        self.edit(ALPHA, 'fifth = 5')
        fixed = {'outcome': 'FIXED', 'source': ALPHA}
        self.assertEqual(self.verify(review={'closed': {rare['message']: fixed}})['owner_findings'], [])

    def test_only_a_listed_p2_stops_blocking_in_a_late_round(self):
        self.start()
        self.reach_the_third_round()
        verdict = self.verify(review={'findings': [finding('No test names the flag', 'proof'), finding('Two names for one thing', 'style'),
                                                   finding('A daily run loses a line', 'ordinary')]})
        self.assertEqual(problems(verdict), ['P2: A daily run loses a line'])
        self.assertEqual({row['occurrence'] for row in verdict['owner_findings']}, {'proof', 'style'})
        self.assertEqual([listed(finding('x', severity=name)) for name in ('P0', 'P1', 'P2')], [False, False, True])
        crash = 'A crash in the middle loses the file'
        self.assertIn('P1: ' + crash, problems(self.verify(review={'findings': [finding(crash, severity='P1')]})))
        key = next(row['id'] for row in Findings(self.store).journal('late') if row['finding']['message'] == crash)
        for occurrence in ('ordinary', 'rare'):
            verdict = self.verify(review={'findings': [{**finding(crash, occurrence), 'same_finding_id': key}]})
            self.assertIn(key, verdict['open_review_findings'])
        self.assertIn(crash, messages(verdict))

    def test_a_rare_rest_of_a_fixed_or_disproved_p1_is_listed(self):
        self.start()
        self.reach_the_third_round()
        twice, rest = 'The payment is taken twice', 'Two runs at one moment still take it twice'
        self.verify(review={'findings': [finding(twice, severity='P1')]})
        key = Findings(self.store).journal('late')[0]['id']
        self.edit(ALPHA, 'fixed = 1')
        verdict = self.verify(review={'findings': [{**finding(rest), 'same_finding_id': key}],
                                      'closed': {twice: {'outcome': 'FIXED', 'source': ALPHA}}})
        self.assertEqual((problems(verdict), messages(verdict)), ([], [rest]))
        self.assertEqual({row['finding']['message']: row['status'] for row in Findings(self.store).journal('late')},
                         {twice: 'RESOLVED', rest: 'OPEN'})

    def test_only_a_reviewer_who_was_shown_a_finding_may_class_it_down(self):
        self.start(blind_review=dict(blind.POLICY))
        self.reach_the_third_round()
        overlap = 'Two runs at one moment lose a line'
        verdict = self.verify(blind_review={'findings': [finding(overlap)]}, review={
            'findings': [finding(overlap, 'ordinary')], 'doubts': [DOUBT]}, **{'review again': {'findings': [finding(overlap)]}})
        self.assertEqual((problems(verdict), messages(verdict)), (['P2: ' + overlap], []))
        self.edit(BETA, 'other = 1')
        self.assertEqual(len(problems(self.verify(blind_review={'findings': [finding(overlap)]}))), 1)

    def test_an_earlier_finding_stays_blocking_until_a_late_review_classifies_it(self):
        self.start()
        early = finding('An odd reply repeats the line')
        self.assertEqual(problems(self.verify(review={'findings': [early]})), ['P2: ' + early['message']])
        self.reach_the_third_round()
        self.assertEqual(len(problems(self.verify(review={}))), 1)
        verdict = self.verify(review={'findings': [early]})
        self.assertEqual((problems(verdict), messages(verdict)), ([], [early['message']]))
        verdict = self.verify(review={'findings': [{**early, 'occurrence': 'ordinary'}]})
        self.assertEqual((problems(verdict), messages(verdict)), (['P2: ' + early['message']], []))

    def test_a_listed_blind_finding_stays_until_a_review_closes_it_with_evidence(self):
        self.start(blind_review=dict(blind.POLICY))
        jump = 'A clock jump skips the line'
        crashed = self.verify(blind_review={'findings': [finding(jump)]}, review={'crash': True})
        self.assertIn('Blind review: P2: ' + jump, problems(crashed))
        journal, task = Findings(self.store), self.tasks.snapshot('late')
        self.assertEqual(journal.earlier_rounds(task, None, 'next'), 0)
        self.assertEqual(problems(self.verify(blind_review={'findings': [finding(jump)]})), ['Blind review: P2: ' + jump])
        self.assertEqual(journal.earlier_rounds(task, None, 'next'), 1)
        self.reach_the_third_round()
        self.edit(BETA, 'second = 2')
        verdict = self.verify(blind_review={'findings': [finding(jump), finding('A daily run fails', 'ordinary', path=BETA)]})
        self.assertEqual((problems(verdict), messages(verdict)), (['Blind review: P2: A daily run fails'], [jump]))
        self.assertEqual([row['message'] for row in self.request()['handoff']['blind_findings']], ['A daily run fails'])
        self.edit(ALPHA, 'other = 1')
        verdict = self.verify()
        self.assertEqual((problems(verdict), messages(verdict)), ([], [jump]))
        verdict = self.verify(review={'closed': {jump: {'outcome': 'DISPROVED', 'source': '_ase_context/contract.json'}}})
        self.assertEqual((problems(verdict), messages(verdict)), ([], [jump]))
        self.edit(ALPHA, 'fixed = 1')
        verdict = self.verify(review={'closed': {jump: {'outcome': 'FIXED', 'source': ALPHA}}})
        self.assertEqual((problems(verdict), messages(verdict)), ([], []))

    def test_the_blind_packet_names_the_check_inputs_so_both_reviews_hash_one_source(self):
        packet = {'files': [{'path': MANIFEST_PATH}, {'path': '_ase_context/contract.json'}], 'coverage': {}}
        self.assertEqual(blind.blind_packet(packet)['files'], [{'path': MANIFEST_PATH}])

    def test_a_listed_blind_finding_survives_an_early_end_and_a_refused_record(self):
        self.start(blind_review=dict(blind.POLICY))
        self.reach_the_third_round()
        script = {'blind_review': {'findings': [finding('A clock jump skips the line')]}}
        with patch.object(service, '_justification_passes', side_effect=lambda context, task, *rest: service.GateService(
                context.store).gate(task['task_id'])):
            self.assertEqual(messages(self.verify(**script)), ['A clock jump skips the line'])
        self.edit(ALPHA, 'killed = 1')
        killed = {'blind_review': {'findings': [finding('A full disk loses the line')]}}
        with patch.object(service, '_ask_with_requested_files', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.verify(**killed)
        self.assertEqual(len(messages(service.GateService(self.store).gate('late'))), 2)
        self.edit(ALPHA, 'second = 2')
        with patch.object(service, '_review_inputs_current', return_value=False):
            self.assertTrue(any('Review finding journal' in reason for reason in problems(self.verify(**script))))
        verdict = self.verify(check=False, **script)
        self.assertEqual((problems(verdict), len(messages(verdict))), ([], 2))

    def test_review_parts_count_rounds_and_follow_the_rule(self):
        parts = [{'id': folder, 'resources': ['src/svc/' + folder]} for folder in FOLDERS]
        self.start(review_packet={'version': 1, 'changed_files': 'diff_context', 'context_lines': 5, 'parts': parts})
        rare = finding('Two runs at one moment lose a line')
        for change in ('first = 1', 'second = 2'):
            self.edit(ALPHA, change)
            self.assertIn('Review part alpha: P2: ' + rare['message'], problems(self.verify(alpha={'findings': [rare]})))
        self.edit(ALPHA, 'third = 3')
        verdict = self.verify(alpha={'findings': [rare], 'doubts': [DOUBT, 'The queue length']},
                              **{'alpha again': {'doubts': ['The queue length']}})
        self.assertEqual((problems(verdict), messages(verdict)), ([], [rare['message']]))
        self.assertEqual(verdict['review_doubts'], ['Review part alpha: could not verify material change: The queue length'])
        daily, second = finding('A daily run loses a line', 'ordinary'), finding('A daily run stops', 'ordinary')
        self.verify(alpha={'findings': [daily, second]})
        self.verify(alpha={'findings': [{**daily, 'occurrence': 'rare'}],
                           'closed': {second['message']: {'outcome': 'FIXED', 'source': 'absent.py'}}})
        self.assertEqual(len(self.verify()['open_review_findings']), 2)

    def test_a_stage_and_a_subtask_hand_their_lists_to_the_whole_task(self):
        self.start(blind_review=dict(blind.POLICY))
        self.reach_the_third_round('change')
        verdict = self.verify('change', blind_review={'findings': [finding('A clock jump skips the line')]},
                              review={'doubts': ['How the night job orders the lines']})
        self.assertEqual((problems(verdict), len(verdict['owner_findings']), len(verdict['review_doubts'])), ([], 1, 1))
        verdict = self.verify()
        self.assertEqual(messages(verdict), ['A clock jump skips the line'])
        self.assertEqual(verdict['review_doubts'], ['Stage change: Independent review could not verify material change: '
                                                    'How the night job orders the lines'])
        for key, state, parent in (('done', 'COMPLETED', 'late'), ('open', 'IMPLEMENTING', 'late'),
                                   ('gone', 'CANCELLED', 'late'), ('deep', 'COMPLETED', 'gone')):
            write_record(self.store.db, 'task', key, {'state': state, 'contract': {'parent_task_id': parent, 'stages': []}},
                         expected_revision=0)
            write_record(self.store.db, 'gate', key, {'owner_findings': [{'message': 'Loses a line'}],
                                                      'review_doubts': ['The queue']}, expected_revision=0)
        findings, doubts = handed_over(self.store, 'late', self.tasks.snapshot('late')['contract'])
        self.assertEqual({row['message'] for row in findings}, {'Subtask done: Loses a line', 'Subtask gone: Subtask deep: Loses a line'})
        self.assertEqual(set(doubts[1:]), {'Subtask done: The queue', 'Subtask gone: Subtask deep: The queue'})
        for change in (None, 'later = 1'):
            if change:
                self.edit(ALPHA, change)
            for stage_id in ('change', 'change', None):
                verdict = service.GateService(self.store).gate('late', stage_id=stage_id)
            self.assertIn('Subtask done: Loses a line', messages(verdict))
            self.assertEqual(len(verdict['review_doubts']), 3)

    def test_a_stage_with_only_listed_findings_counts_as_progress(self):
        self.start()
        self.reach_the_third_round('change')
        history = {'groups': {'change': {'checks': [], 'acceptance': []}}}
        for occurrence, credited in (('rare', True), ('ordinary', False)):
            self.verify('change', review={'findings': [finding('Loses a line', occurrence)]})
            tokens = WorkflowController(self.store)._verified_progress('late', 'change', history, ['change'])
            self.assertEqual(tokens, ['review:change'] if credited else [])
        self.edit(ALPHA, 'second = 2')
        self.verify('change', review={'doubts': [DOUBT]}, **{'review again': {'findings': [finding('Loses all', severity='P1')]}})
        self.assertEqual(WorkflowController(self.store)._verified_progress('late', 'change', history, ['change']), [])
        usage = task_usage(self.store, 'late')
        self.assertEqual(len(usage['sessions']) + usage['sessions_without_usage'], 3)

    def test_rounds_belong_to_one_stage_and_one_set_of_requirements(self):
        self.start()
        journal, task = Findings(self.store), self.tasks.snapshot('late')
        for name in ('one', 'one', 'two'):
            journal.count_round(task, 'change', name)
        self.assertEqual([journal.earlier_rounds(task, stage, name) for stage, name in (
            ('change', 'three'), ('change', 'two'), (None, 'three'))], [2, 1, 0])
        changed = {**task, 'contract': {**task['contract'], 'request': 'Also export the lines.'}}
        self.assertEqual(journal.earlier_rounds(changed, 'change', 'three'), 0)
        expected = [{**row, 'expected': 'Every call is logged.'} for row in task['contract']['acceptance']]
        changed = {**task, 'contract': {**task['contract'], 'acceptance': expected}}
        self.assertEqual(journal.earlier_rounds(changed, 'change', 'three'), 0)
        checks = {**task, 'contract': {**task['contract'], 'evidence': []}}
        self.assertEqual(journal.earlier_rounds(checks, 'change', 'three'), 2)

    def test_the_late_schema_requires_the_class_and_its_reason(self):
        schema = late_round_schema(REVIEW_SCHEMA_V2)
        row = {**finding('x'), 'line': 1, 'evidence': 'e', 'consequence': 'c', 'fix': 'f'}
        reply = {'summary': 's', 'inspected': [], 'limits': [], 'unverified_material': []}
        self.assertEqual(validate_payload({**reply, 'findings': [row]}, schema)['status'], 'INVALID')
        full = {**row, 'occurrence_reason': 'only after a crash'}
        self.assertEqual(validate_payload({**reply, 'findings': [full]}, schema)['status'], 'VALID')
        self.assertEqual(validate_payload({**reply, 'findings': [full]}, REVIEW_SCHEMA_V2)['status'], 'INVALID')


class RequestedFilesTests(RoundFixture):
    def test_the_named_file_settles_the_doubt_once_and_the_first_answer_stays(self):
        self.start()
        verdict = self.verify(review={'doubts': [DOUBT], 'findings': [finding('A small remark', severity='P3')]})
        self.assertEqual((problems(verdict), verdict['review_doubts'], self.reviews()), ([], [], 2))
        self.assertNotIn('requested', self.request()['handoff'])
        answer = self.request(requested_answer(self.store, self.receipt()))
        self.assertEqual(answer['handoff']['requested']['unsettled'], [DOUBT])
        self.assertEqual([row['message'] for row in answer['handoff']['requested']['reported']], ['A small remark'])
        self.assertIn(REQUESTED_PREFIX + LIBRARY, {row['path'] for row in answer['source_packet']['files']})
        task = self.tasks.snapshot('late')
        self.assertEqual(Findings(self.store).minor(task, verdict['fingerprint']), [ALPHA + ':1 A small remark'])

    def test_a_remaining_doubt_is_listed_and_an_error_found_with_the_file_blocks(self):
        self.start()
        verdict = self.verify(review={'doubts': [DOUBT]}, **{'review again': {'doubts': [DOUBT]}})
        self.assertEqual((problems(verdict), verdict['review_doubts'], self.reviews()),
                         ([], [NOTED.replace('review could', 'review: could')], 2))
        key = hash_value(self.receipt())
        stored = read_record(self.store.db, 'verification_requested_files', key)
        write_record(self.store.db, 'verification_requested_files', key, {**stored['payload'], 'status': 'BLOCKED'},
                     expected_revision=stored['revision'])
        self.assertEqual(service.GateService(self.store).gate('late')['review_doubts'], [NOTED])
        callee = finding('The callee returns nothing', severity='P1')
        verdict = self.verify(review={'doubts': [DOUBT]}, **{'review again': {'findings': [callee]}})
        self.assertEqual(problems(verdict), ['Independent review: P1: The callee returns nothing'])
        self.assertEqual(len(problems(self.verify())), 1)
        self.assertEqual(Findings(self.store).earlier_rounds(self.tasks.snapshot('late'), None, 'next'), 1)

    def test_the_owner_can_waive_a_finding_of_the_second_session(self):
        self.start()
        verdict = self.verify(review={'doubts': [DOUBT]}, **{'review again': {'findings': [finding('Returns nothing')]}})
        self.assertEqual(problems(verdict), ['Independent review: P2: Returns nothing'])
        Findings(self.store).dispose('late', verdict['open_review_findings'][0] if verdict.get('open_review_findings') else
                                     Findings(self.store).journal('late')[0]['id'], 'waive', reason='Accepted',
                                     user_message_ref='test:owner', owner_quote='Leave it.')
        verdict = service.GateService(self.store).gate('late')
        self.assertEqual((problems(verdict), len(verdict['disposed_findings'])), ([], 1))

    def test_a_session_that_fails_or_cannot_start_leaves_the_first_answer(self):
        self.start()
        verdict = self.verify(review={'doubts': [DOUBT]}, **{'review again': {'crash': True}})
        self.assertEqual((problems(verdict), verdict['review_doubts']), ([], [NOTED]))
        real = service._run_sessions

        def refuse(context, task_id, planned, timeout, **options):
            if 'requested' in planned[0][2]['handoff']:
                raise ValueError('complete prompt exceeds native character limit')
            return real(context, task_id, planned, timeout, **options)
        with patch.object(service, '_run_sessions', side_effect=refuse):
            verdict = self.verify(review={'doubts': [DOUBT]})
        self.assertEqual((problems(verdict), verdict['review_doubts']), ([], [NOTED]))

    def test_an_answer_the_journal_refused_still_blocks_after_the_second_session(self):
        self.start()
        self.verify(review={'findings': [finding('Old defect')]})
        self.edit(ALPHA, 'second = 2')
        verdict = self.verify(review={'doubts': [DOUBT], 'findings': [finding('A payment is taken twice', severity='P1')],
                                      'closed': {'Old defect': {'outcome': 'FIXED', 'source': 'absent.py'}}})
        self.assertIn('P1: A payment is taken twice', problems(verdict))
        self.assertTrue(any('Review finding journal' in reason for reason in problems(verdict)))

    def test_the_blind_reviewer_gets_the_named_file_too(self):
        self.start(blind_review=dict(blind.POLICY))
        verdict = self.verify(blind_review={'doubts': [DOUBT]}, **{'blind_review again': {
            'findings': [finding('The callee returns nothing')]}})
        self.assertEqual((problems(verdict), verdict['review_doubts']), (['Blind review: P2: The callee returns nothing'], []))
        answer = self.request(requested_answer(self.store, self.receipt('verification_blind', blind.key('late', None))))
        paths = {row['path'] for row in answer['source_packet']['files']}
        self.assertIn(REQUESTED_PREFIX + LIBRARY, paths)
        self.assertNotIn('_ase_context/contract.json', paths)
        self.assertEqual([row['message'] for row in self.request()['handoff']['blind_findings']], ['The callee returns nothing'])
        self.verify(blind_review={'doubts': [DOUBT]})
        asked = self.reviews()
        self.assertEqual(self.verify(check=False)['review_doubts'], [])
        self.assertEqual(self.reviews(), asked + 1)

    def test_a_doubt_without_a_missing_file_starts_no_second_session(self):
        self.start()
        verdict = self.verify(review={'doubts': [f'How job {number} reads {ALPHA} at night' for number in range(25)]})
        self.assertEqual((problems(verdict), len(verdict['review_doubts']), self.reviews()), ([], 25, 1))
        self.assertIsNone(read_record(self.store.db, 'verification_requested_files', hash_value(self.receipt()))['payload'])

    def test_only_an_unambiguous_current_readable_file_that_fits_is_supplied(self):
        self.start()
        self.verify()
        request, task = self.request(), self.tasks.snapshot('late')
        (self.repo / 'lib' / 'image.bin').write_bytes(b'\0\1')
        (self.repo / 'lib' / '.env').write_text('VALUE=1\n', encoding='utf-8')
        (self.repo / 'lib' / 'large.py').write_text('# line\n' * 30000, encoding='utf-8')
        (self.repo / 'lib' / 'huge.py').write_text('# line\n' * 90000, encoding='utf-8')
        source = source_snapshot(self.store, task['contract'], task_id='late')

        def supplied(text, **changed):
            current = {**request, 'source_packet': {**request['source_packet'], **changed}}
            return [row['path'].removeprefix(REQUESTED_PREFIX)
                    for row in service._requested_files(SimpleNamespace(store=self.store), task, source, current, [text])]
        self.assertEqual(supplied('See `u0000.py:7`.'), [LIBRARY])
        self.assertEqual(supplied('See src\\svc\\lib\\u0000.py, lib/huge.py and lib/large.py'), [LIBRARY, 'src/svc/lib/large.py'])
        self.assertEqual(supplied('See m000.py, lib/image.bin, lib/.env, xu0000.py, lib and absent.py'), [])
        coverage = request['source_packet']['coverage']
        self.assertEqual(supplied('See u0000.py', coverage={**coverage, 'omitted': [LIBRARY]}), [])
        with patch('ase.model_limits.packet_budget', return_value=len(json.dumps(request)) + 60000):
            self.assertEqual(supplied('See u0000.py and large.py'), [LIBRARY])
        self.edit(LIBRARY, 'later = 1')
        self.assertEqual(supplied('See u0000.py'), [])


if __name__ == '__main__':
    unittest.main()
