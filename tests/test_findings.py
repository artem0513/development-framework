"""Owner dispositions of review findings: P0/P1 cannot be waived, contract changes need a new decision."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from ase.findings import Findings, finding_id
from ase.gates import evaluate_gate
from ase.state import hash_value
from ase.review import justification
from ase.evidence.representation import part_key
from ase.gates import GateService
from ase.state import read_record
import test_change_justification
import test_review_packet
from test_runner import patched_verify_receipt

P1 = {"severity": "P1", "path": "app.py", "line": 3, "message": "Null dereference"}
P2 = {"severity": "P2", "path": "app.py", "line": 9, "message": "Style-only duplication"}
# A disproof cites code that exists; this repository's own source stands in for the reviewed project.
REPOSITORY = Path(__file__).resolve().parents[1]
EVIDENCE = ['ase/findings.py:1 the module the finding names']


class _Store:
    repo = REPOSITORY

    def __init__(self):
        self.db = sqlite3.connect(':memory:', isolation_level=None)
        self.db.execute('CREATE TABLE runtime_records(kind TEXT, key TEXT, revision INT, payload TEXT, updated TEXT, PRIMARY KEY(kind,key))')


class FindingServiceTests(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        self.contract_hash = 'c1'
        self.enterContext(patched_verify_receipt(return_value={'result': {'payload': {'findings': [P1, P2], 'summary': 's'}}}))
        snapshot = patch('ase.tasks.TaskService.snapshot', side_effect=lambda task_id: {
            'task_id': task_id, 'contract_hash': self.contract_hash, 'proposal_hash': 'proposal'})
        snapshot.start()
        self.addCleanup(snapshot.stop)
        from ase.state import write_record
        write_record(self.store.db, 'verification', 't:review', {'role': 'review', 'ended_at_utc': '2026-11-21T10:00:00+00:00'},
                     expected_revision=0)
        self.service = Findings(self.store)

    def owner_prompt(self, text='Это ложное срабатывание, отклони', captured='2026-11-21T11:00:00+00:00'):
        from ase import prompts
        with patch('ase.prompts.now', return_value=captured):
            return prompts.capture(self.store, {'prompt': text, 'session_id': 's'})['id']

    def test_p1_cannot_be_waived_but_p2_can(self):
        with self.assertRaisesRegex(ValueError, 'cannot be waived'):
            self.service.dispose('t', finding_id(P1), 'waive', reason='later', user_message_ref='chat:1')
        with self.assertRaisesRegex(ValueError, 'owner-quote'):
            self.service.dispose('t', finding_id(P2), 'waive', reason='accepted debt', user_message_ref='chat:2')
        waived = self.service.dispose('t', finding_id(P2), 'waive', reason='accepted debt', user_message_ref='chat:2',
                                      owner_quote='P2 оставляем, это техдолг')
        self.assertFalse(waived['verified'])
        rows = {row['id']: row for row in self.service.list('t')['findings']}
        self.assertTrue(rows[finding_id(P1)]['blocking'])
        self.assertFalse(rows[finding_id(P2)]['blocking'])

    def test_disprove_needs_owner_reference_and_known_finding(self):
        with self.assertRaises(ValueError):
            self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded at caller', user_message_ref='')
        with self.assertRaisesRegex(ValueError, 'Unknown finding'):
            self.service.dispose('t', 'deadbeefdeadbeef', 'disprove', evidence=EVIDENCE, reason='x', user_message_ref='chat:3')
        with self.assertRaisesRegex(ValueError, 'waive or disprove'):
            self.service.dispose('t', finding_id(P1), 'ignore', reason='x', user_message_ref='chat:3')
        with self.assertRaisesRegex(ValueError, 'owner prompt'):
            self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded at caller', user_message_ref='chat:3')
        early = self.owner_prompt(captured='2026-11-21T09:00:00+00:00')
        with self.assertRaisesRegex(ValueError, 'predates this review'):
            self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded at caller', user_message_ref=early)
        entry = self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded at caller', user_message_ref=self.owner_prompt())
        self.assertTrue(entry['verified'])
        self.assertIn(finding_id(P1), self.service.current('t'))
        self.assertFalse([row for row in self.service.list('t')['findings'] if row['id'] == finding_id(P1)][0]['blocking'])

    def test_a_disproof_shows_existing_code_that_contradicts_the_finding_and_a_waiver_needs_none(self):
        for evidence, needle in (([], 'needs --evidence'), (['guarded at the caller'], 'needs --evidence'),
                                 (['ase/findings.py:999999 the guard'], 'do not exist: ase/findings.py:999999'),
                                 (['ase/no_such_module.py:1 the guard'], 'do not exist'),
                                 (['../outside/notes.py:1 the guard'], 'do not exist: ../outside/notes.py:1')):
            with self.subTest(evidence=evidence), self.assertRaisesRegex(ValueError, needle):
                self.service.dispose('t', finding_id(P1), 'disprove', evidence=evidence, reason='guarded at caller',
                                     user_message_ref=self.owner_prompt())
        entry = self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded at caller',
                                     user_message_ref=self.owner_prompt())
        self.assertEqual(entry['evidence'], EVIDENCE)
        disposed = [row for row in self.service.list('t')['findings'] if row['id'] == finding_id(P1)][0]
        self.assertFalse(disposed['blocking'])
        waived = self.service.dispose('t', finding_id(P2), 'waive', reason='debt', user_message_ref=self.owner_prompt())
        self.assertEqual(waived['evidence'], [])

    def test_any_cited_prompt_must_postdate_the_review_and_its_text_is_kept(self):
        early = self.owner_prompt('ok', captured='2026-11-21T09:00:00+00:00')
        with self.assertRaisesRegex(ValueError, 'predates this review'):
            self.service.dispose('t', finding_id(P2), 'waive', reason='debt', user_message_ref=early)
        entry = self.service.dispose('t', finding_id(P2), 'waive', reason='debt', user_message_ref=self.owner_prompt('Оставь P2 как есть'))
        self.assertEqual((entry['verified'], entry['prompt_excerpt']), (True, 'Оставь P2 как есть'))

    def test_split_task_owner_decision_postdates_both_objections_in_reverse_completion_order(self):
        from ase.findings import JOURNAL, reconcile_review
        from ase.state import write_record
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        db = self.store.db
        self.addCleanup(db.close)
        db.execute('CREATE TABLE runtime_events(task_id TEXT,kind TEXT,payload TEXT)')
        def capture(hour, payload):
            folder = directory / str(hour)
            folder.mkdir()
            receipt = {'ended_at_utc': f'2025-01-01T{hour:02}:00:00+00:00', 'result': {'payload': payload}}
            (folder / 'receipt.json').write_text(json.dumps(receipt), encoding='utf-8')
            event = {'receipt_sha256': hash_value(receipt), 'artifact_root': str(folder)}
            db.execute('INSERT INTO runtime_events VALUES(?,?,?)', ('t', JOURNAL, json.dumps(event)))
            return event['receipt_sha256']
        key = finding_id(P2)
        report = {'findings': [P2]}
        objection = {'findings': [], 'finding_followup': [{'id': key, 'outcome': 'STILL_OPEN'}]}
        opened = reconcile_review({}, report, capture(8, report), 'old', {}, set(), None, evidence_sha256='a')
        whole = reconcile_review(opened, objection, capture(11, objection), 'whole', opened, set(), None,
                                 shared={key}, evidence_sha256='b')
        both = reconcile_review(whole, objection, capture(9, objection), 'part', opened, set(), 'alpha', shared={key})
        parent = {**P2, 'message': 'Earlier concern.'}
        prior = reconcile_review({}, {'findings': [parent]}, 'old', 'before', {}, set(), None)
        parent_id = finding_id(parent)
        presented = {parent_id: {**prior[parent_id], 'status': 'OWNER_DISPOSED'}}
        changed = {'findings': [{**P2, 'same_finding_id': parent_id}]}
        linked = reconcile_review(prior, changed, capture(7, changed), 'before', presented, set(), None)
        derived, = set(linked) - {parent_id}
        write_record(db, JOURNAL, 't:', {derived: linked[derived]}, expected_revision=0)
        with patched_verify_receipt(side_effect=lambda receipt, **kwargs: receipt):
            early = self.owner_prompt(captured='2025-01-01T10:00:00+00:00')
            fresh = self.owner_prompt(captured='2025-01-01T12:00:00+00:00')
            lookup = self.service._disposition_target

            def concurrent_review(task, issue):
                target = lookup(task, issue)
                write_record(db, JOURNAL, 't:', {derived: linked[derived], **both}, expected_revision=1)
                return target

            def waive(issue, prompt):
                return self.service.dispose('t', issue, 'waive', reason='Accepted risk', user_message_ref=prompt)

            with self.subTest(case='concurrent'), patch.object(self.service, '_disposition_target', concurrent_review):
                with self.assertRaisesRegex(ValueError, 'changed before recording'):
                    waive(derived, early)
            for issue in (key, derived):
                with self.subTest(issue=issue), self.assertRaisesRegex(ValueError, 'predates this review'):
                    waive(issue, early)
            self.assertFalse(self.service.current('t'))
            self.assertTrue(waive(derived, fresh)['verified'])
            active, disposed = self.service.review_obligations({'task_id': 't', 'contract': {'stages': []}}, None,
                                                               self.service.current('t'))
            self.assertEqual((len(active), len(disposed)), (0, 2))
            task = {'task_id': 't', 'contract': {'stages': []}}
            history = self.service.for_review(task, None)
            repeated = {'findings': [{**P2, 'same_finding_id': derived}]}
            latest = reconcile_review({derived: linked[derived], **both}, repeated, capture(13, repeated), 'now',
                                      history, set(), None)
            write_record(db, JOURNAL, 't:', latest, expected_revision=2)
            self.assertEqual(self.service.for_review(task, None)[derived]['status'], 'OWNER_DISPOSED')
            self.contract_hash = 'c2'
            with self.assertRaisesRegex(ValueError, 'predates this review'):
                waive(key, fresh)
            self.assertTrue(waive(derived, self.owner_prompt(captured='2025-01-01T14:00:00+00:00'))['verified'])


    def test_prompt_excerpt_is_redacted_and_keeps_the_end_of_long_prompts(self):
        secret = 'ghp_' + 'a' * 30
        entry = self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded',
                                     user_message_ref=self.owner_prompt('x' * 400 + ' token ' + secret + ' — отклони P1'))
        self.assertNotIn(secret, entry['prompt_excerpt'])
        self.assertTrue(entry['prompt_excerpt'].endswith('отклони P1'))

    def test_without_prompt_capture_the_owner_quote_allows_an_unverified_disproof(self):
        with self.assertRaisesRegex(ValueError, 'owner_quote'):
            self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded', user_message_ref='chat:9', owner_quote='  ')
        entry = self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded at caller',
                                     user_message_ref='chat:9', owner_quote='Это не баг, отклони')
        self.assertEqual((entry['verified'], entry['owner_quote']), (False, 'Это не баг, отклони'))
        self.assertTrue(entry['owner_asserted'])
        self.assertFalse([r for r in self.service.list('t')['findings'] if r['id'] == finding_id(P1)][0]['blocking'])

    def test_with_prompt_capture_in_use_p0_p1_disproof_needs_the_captured_prompt(self):
        from ase.prompts import capture
        from ase.state import write_record
        for source in ('request', 'approval', 'this chat'):
            with self.subTest(source=source):
                store = _Store()
                capture(store, {'prompt': 'Go on', 'session_id': 's'})
                write_record(store.db, 'verification', 't:review', {'ended_at_utc': '2026-11-21T10:00:00+00:00'}, expected_revision=0)
                binding = {'contract_hash': self.contract_hash, 'proposal_hash': 'proposal'}
                if source == 'approval':
                    first = {**binding, 'approved_stage_ids': ['draft'], 'user_message_ref': 'prompt:abc'}
                    write_record(store.db, 'approval_version', 't:1', first, expected_revision=0)
                    write_record(store.db, 'approval', 't', first, expected_revision=0)
                    write_record(store.db, 'approval', 't', {**binding, 'approved_stage_ids': ['draft', 'publish'],
                        'earlier_stage_grants': {'draft': 1}, 'user_message_ref': 'chat:publish'}, expected_revision=1)
                task = {**binding, 'task_id': 't', 'contract': {'sources': [
                    {'id': 'TICKET', 'locator': 'prompt:abc' if source == 'request' else 'chat:1'}]}}
                with patch('ase.tasks.TaskService.snapshot', side_effect=lambda task_id: task), \
                        patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 's' if source == 'this chat' else 'other'}):
                    service = Findings(store)
                    with self.assertRaisesRegex(ValueError, 'uses prompt capture'):
                        service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded', user_message_ref='chat:9',
                                        owner_quote='Это не баг')
                    waived = service.dispose('t', finding_id(P2), 'waive', reason='debt', user_message_ref='chat:9',
                                             owner_quote='P2 оставляем')
                self.assertTrue(waived['owner_asserted'])

    def test_contract_revision_drops_earlier_dispositions(self):
        self.service.dispose('t', finding_id(P1), 'disprove', evidence=EVIDENCE, reason='guarded', user_message_ref=self.owner_prompt())
        self.contract_hash = 'c2'
        self.assertEqual(self.service.current('t'), {})


class ReviewJournalTests(unittest.TestCase):
    def test_an_omission_keeps_the_finding_open_and_explicit_proof_closes_it(self):
        from ase.findings import reconcile_review

        reply = {'findings': [P1]}
        rows = reconcile_review({}, reply, 'initial', 'source-1', {}, {'app.py'}, None)
        key = finding_id(P1)
        same = reconcile_review(rows, {'findings': []}, 'omitted', 'source-2', rows, {'app.py'}, None)
        self.assertEqual(same[key]['status'], 'OPEN')
        close = {'findings': [], 'finding_followup': [{'id': key, 'outcome': 'FIXED',
                 'source': 'app.py', 'evidence': 'The missing value now exits before the dereference.'}]}
        with self.assertRaisesRegex(ValueError, 'current packet'):
            reconcile_review(same, close, 'no-source', 'source-2', same, {'_ase_before/app.py'}, None)
        with self.assertRaisesRegex(ValueError, 'different source'):
            reconcile_review(same, close, 'same-source', 'source-1', same, {'app.py'}, None)
        closed = reconcile_review(same, close, 'checked', 'source-2', same, {'app.py'}, None)
        self.assertEqual(closed[key]['status'], 'RESOLVED')
        self.assertEqual(closed[key]['resolution']['receipt_sha256'], 'checked')
        later = reconcile_review(closed, {'findings': []}, 'later', 'source-3', closed, {'app.py'}, None)
        self.assertEqual(later, closed)
        regression = {**P1, 'line': 43, 'message': 'Missing value again reaches the dereference', 'same_finding_id': key}
        reopened = reconcile_review(later, {'findings': [regression]}, 'regression', 'source-4',
                                    later, {'app.py'}, None)
        self.assertEqual(set(reopened), {key})
        self.assertEqual(reopened[key]['status'], 'OPEN')
        self.assertEqual(reopened[key]['resolution']['receipt_sha256'], 'checked')
        self.assertEqual(reopened[key]['finding']['line'], 43)
        repeated = {**regression, 'same_finding_id': ''}
        rows = reconcile_review(reopened, {'findings': [repeated]}, 'repeat', 'source-4',
                                reopened, {'app.py'}, None)
        self.assertEqual(set(rows), {key})

    def test_a_listed_finding_stays_beside_a_reworded_one_the_owner_disposed(self):
        from ase.findings import reconcile_review

        key, reworded = finding_id(P2), {**P2, 'message': 'The same line, in other words'}
        rows = reconcile_review({}, {'findings': [P2]}, 'first', 'source', {}, {'app.py'}, None)
        rows = reconcile_review(rows, {'findings': [{**reworded, 'same_finding_id': key}]}, 'second', 'source', rows, {'app.py'}, None)
        self.assertEqual((set(rows), rows[key]['finding']), ({key}, reworded))
        rare = {**P2, 'occurrence': 'rare', 'occurrence_reason': 'Fixture'}
        rows = reconcile_review(rows, {'findings': [rare]}, 'third', 'source', {}, {'app.py'}, None,
                                dispositions={finding_id(reworded): {'disposition': 'waive', 'verified': True}})
        self.assertIn(rare, [row['finding'] for row in rows.values() if row['status'] == 'OPEN'])

    def test_whole_disposition_cannot_clear_an_identical_part_finding(self):
        from ase.findings import JOURNAL, reconcile_review
        from ase.state import write_record

        store = _Store()
        self.addCleanup(store.db.close)
        rows = reconcile_review({}, {'findings': [P2]}, 'whole', 'source', {}, {'app.py'}, None)
        rows = reconcile_review(rows, {'findings': [P2]}, 'part', 'source', {}, {'app.py'}, 'beta')
        self.assertEqual(len(rows), 2)
        write_record(store.db, JOURNAL, 't:edit', rows, expected_revision=0)
        task = {'task_id': 't', 'contract': {'stages': [{'id': 'edit'}]}}
        waiver = {finding_id(P2): {'disposition': 'waive', 'user_message_ref': 'test:whole-waiver'}}
        opened, disposed = Findings(store).review_obligations(task, 'edit', waiver)
        self.assertEqual([row['part_id'] for row in opened], ['beta'])
        self.assertEqual([row['id'] for row in disposed], [finding_id(P2)])

    def test_new_split_routes_an_existing_finding_to_its_part(self):
        from ase.findings import JOURNAL, reconcile_review
        from ase.state import write_record

        store = _Store()
        self.addCleanup(store.db.close)
        rows = reconcile_review({}, {'findings': [P2]}, 'whole', 'source', {}, {'app.py'}, None)
        write_record(store.db, JOURNAL, 't:edit', rows, expected_revision=0)
        task = {'task_id': 't', 'contract': {'review_packet': {'parts': [
            {'id': 'app', 'resources': ['app.py']}, {'id': 'tests', 'resources': ['tests']}]}}}
        with patch.object(Findings, 'current', return_value={}):
            journal = Findings(store)
            self.assertEqual(journal.for_review(task, 'edit'), {})
            self.assertEqual(journal.for_review(task, 'edit', 'app'), rows)
            objection = {'id': finding_id(P2), 'outcome': 'STILL_OPEN', 'source': 'app.py', 'evidence': 'Still present.'}
            confirmed = reconcile_review(rows, {'findings': [], 'finding_followup': [objection]},
                                         'part', 'source', rows, {'app.py'}, 'app')
            self.assertEqual(confirmed, rows)
            self.assertIsNone(confirmed[finding_id(P2)]['part_id'])
            active = reconcile_review(rows, {'findings': [{**P2, 'same_finding_id': finding_id(P2)}]},
                                      'part', 'source', rows, {'app.py'}, 'app')
        self.assertEqual(active[finding_id(P2)]['part_id'], 'app')

    def test_split_task_preserves_only_distinct_reports_when_closure_proof_is_invalid(self):
        from ase.findings import reconcile_review
        key = finding_id(P1)
        paths = {'app.py'}
        opened = reconcile_review({}, {'findings': [P1]}, 'open', 'whole', {}, paths, None, evidence_sha256='old')
        invalid = {'id': key, 'outcome': 'FIXED', 'source': 'absent.txt', 'evidence': 'Outside the packet.'}
        extra = {**P1, 'message': 'Another caller is missing.'}
        for part in (None, 'alpha'):
            kept = {}
            with self.assertRaisesRegex(ValueError, 'current packet'):
                reconcile_review(opened, {'findings': [extra], 'finding_followup': [invalid]}, 'mixed', 'now',
                                 opened, paths, part, shared={key}, objections=kept, snapshot_sha256='same')
            saved, = kept.values()
            self.assertEqual((saved['finding'], saved['part_id'], saved['status']), (extra, part, 'OPEN'))
            confirmed = {**invalid, 'outcome': 'STILL_OPEN', 'source': 'app.py'}
            left = {**P1, 'message': 'One interpretation.', 'same_finding_id': key}
            right = {**P1, 'message': 'Different interpretation.', 'same_finding_id': key}
            for pair in ([left, right], [right, left]):
                for followup in ([], [confirmed]):
                    kept = {}
                    with self.assertRaisesRegex(ValueError, 'same finding more than once'):
                        reconcile_review(opened, {'findings': pair, 'finding_followup': followup}, 'ambiguous',
                                         'now', opened, paths, part, shared={key}, objections=kept, snapshot_sha256='same')
                    self.assertCountEqual([item['finding']['message'] for item in kept.values()],
                                          [P1['message'], left['message'], right['message']])
                    original = kept[key]
                    self.assertEqual((original['finding'], original['part_id'], original['status']), (P1, None, 'OPEN'))
                    self.assertEqual(original['last_reported_in'], 'open')
                    self.assertEqual(original['last_objection_in'], 'ambiguous')

    def test_split_task_requires_authenticated_source_when_a_packet_is_repartitioned(self):
        from ase.findings import SOURCE_CHANGES, _review_evidence, _review_snapshot, reconcile_review
        from ase.state import append_event
        from ase.store import Store
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (base / 'repo').mkdir()
        store = Store(base / 'repo', base / 'state')
        self.addCleanup(store.close)
        bindings = {'fingerprint': 'same-repository', 'verification_context_sha256': 'same-actions'}
        from ase.protocol import canonical, sha256
        def file(path, body):
            return {'path': path, 'content': body, 'sha256': sha256(body.encode())}
        def change(value):
            return file(SOURCE_CHANGES, json.dumps({'changes': [{'path': 'app.py', 'after_sha256': sha256(value)}]}))
        original = [change(b'v1'), file('existing.py', 'unchanged caller')]
        request = base / 'request.json'
        request.write_bytes(canonical({'source_packet': {'files': original}}))
        receipt = {'bindings': bindings, 'artifacts': {'request': {'path': str(request)}},
                   'request_sha256': sha256(request.read_bytes())}
        (base / 'receipt.json').write_bytes(canonical(receipt))
        digest = hash_value(receipt)
        append_event(store.db, 'review-findings:t:whole', 'review_findings', 't',
                     {'receipt_sha256': digest, 'artifact_root': str(base)})
        basis, paths, _ = _review_evidence(original, 'same-actions')
        opened = reconcile_review({}, {'findings': [P1]}, digest, basis, {}, paths, None, evidence_sha256='ledger')
        key = finding_id(P1)
        close = {'findings': [], 'finding_followup': [{'id': key, 'outcome': 'FIXED', 'source': 'app.py',
                                                       'evidence': 'The call was removed.'}]}
        with patched_verify_receipt(side_effect=lambda receipt, **kwargs: receipt):
            recovered = Findings(store)._evidence_baselines('t', opened, include_snapshot=True)
            request.write_bytes(b'{}')
            missing = Findings(store)._evidence_baselines('t', opened, include_snapshot=True)
        self.assertEqual(recovered[key]['open_snapshot_sha256'], _review_snapshot(bindings))
        def resolve(rows, value, policy):
            current = _review_evidence([change(value)], 'same-actions', changes_only=True)[0]
            return reconcile_review(rows, close, 'part', current, rows, {'app.py'}, 'alpha', shared={key},
                                    snapshot_sha256=_review_snapshot({**bindings, 'fingerprint': policy}))
        for rows, value, policy in ((missing, b'v2', 'new'), (recovered, b'v2', bindings['fingerprint']),
                                    (recovered, b'v1', 'policy-only')):
            with self.assertRaisesRegex(ValueError, 'different source'):
                resolve(rows, value, policy)
        self.assertEqual(resolve(recovered, b'v2', 'new')[key]['status'], 'RESOLVED')

    def test_split_task_source_comparison_survives_recombination_and_a_new_occurrence(self):
        from ase.findings import _comparison_snapshot, reconcile_review
        files = {'app.py'}
        original = {'fingerprint': 'first', 'verification_context_sha256': 'actions'}
        correction = {**original, 'fingerprint': 'corrected'}
        self.assertIsNone(_comparison_snapshot(original, False, {}))
        first = _comparison_snapshot(original, True, {})
        opened = reconcile_review({}, {'findings': [P1]}, 'part-report', 'partial', {}, files, 'alpha',
                                  snapshot_sha256=first)
        key, = opened
        followup = {'id': key, 'outcome': 'FIXED', 'source': 'app.py', 'evidence': 'The call was removed.'}
        close = {'findings': [], 'finding_followup': [followup]}
        unchanged = _comparison_snapshot(original, False, opened)
        self.assertEqual(unchanged, first)
        with self.assertRaisesRegex(ValueError, 'different source'):
            reconcile_review(opened, close, 'whole', 'more-context', opened, files, None, snapshot_sha256=unchanged)
        changed = _comparison_snapshot(correction, False, opened)
        fixed = reconcile_review(opened, close, 'fixed', 'more-context', opened, files, None, snapshot_sha256=changed)
        self.assertEqual(fixed[key]['status'], 'RESOLVED')
        disproof = {'findings': [], 'finding_followup': [{**followup, 'outcome': 'DISPROVED'}]}
        closed = reconcile_review(opened, disproof, 'disproved', 'partial', opened, files, 'alpha', snapshot_sha256=first)
        repeat = {'findings': [{**P1, 'same_finding_id': key}]}
        still_open = {'findings': [], 'finding_followup': [{**followup, 'outcome': 'STILL_OPEN'}]}
        for objection in (repeat, still_open):
            reported = reconcile_review(opened, objection, 'recombined', 'new', opened, files, None,
                                        snapshot_sha256=changed)
            self.assertEqual(reported[key]['open_snapshot_sha256'], changed)
            self.assertEqual(reported[key]['open_source_sha256'], 'new')
            with self.assertRaisesRegex(ValueError, 'different source'):
                reconcile_review(reported, close, 'same', 'another-view', reported, files, None,
                                 snapshot_sha256=changed)
            corrected = reconcile_review(reported, close, 'restored', 'partial', reported, files, None,
                                         snapshot_sha256=first)
            self.assertEqual(corrected[key]['status'], 'RESOLVED')
        legacy = reconcile_review(closed, repeat, 'legacy', 'new', closed, files, None)
        self.assertNotIn('open_snapshot_sha256', legacy[key])
        reopened = reconcile_review(closed, repeat, 'unsplit', 'new', closed, files, None,
                                    snapshot_sha256=_comparison_snapshot(correction, False, closed))
        self.assertEqual(reopened[key]['open_snapshot_sha256'], changed)
        with self.assertRaisesRegex(ValueError, 'different source'):
            reconcile_review(reopened, close, 'same', 'other-view', reopened, files, 'alpha', snapshot_sha256=changed)
        restored = reconcile_review(reopened, close, 'restored', 'partial', reopened, files, 'alpha', snapshot_sha256=first)
        self.assertEqual(restored[key]['status'], 'RESOLVED')

    def test_split_task_history_never_changes_an_unrelated_unsplit_ledger_baseline(self):
        from ase.findings import _comparison_snapshot, reconcile_review
        files = {'app.py', justification.EVIDENCE_FILE}
        history = reconcile_review({}, {'findings': [P2]}, 'prior', 'old', {}, files, 'alpha',
                                   snapshot_sha256='previous')
        next(iter(history.values()))['status'] = 'RESOLVED'
        key = finding_id(P1)
        bindings = {'fingerprint': 'now', 'verification_context_sha256': 'actions'}
        objection = {'id': key, 'outcome': 'STILL_OPEN', 'source': 'app.py', 'evidence': 'The call remains.'}
        fixed = {**objection, 'outcome': 'FIXED', 'source': justification.EVIDENCE_FILE}
        for rows in ({}, history):
            snapshot = _comparison_snapshot(bindings, False, rows)
            opened = reconcile_review(rows, {'findings': [P1]}, 'new', 'now', rows, files, None,
                                      snapshot_sha256=snapshot, recombined=True, evidence_sha256='before')
            self.assertNotIn('open_snapshot_sha256', opened[key])
            disputed = reconcile_review(opened, {'findings': [], 'finding_followup': [objection]}, 'repeat',
                                        'now', opened, files, None, snapshot_sha256=snapshot, recombined=True,
                                        evidence_sha256='after')
            self.assertEqual(disputed[key], opened[key])
            closed = reconcile_review(disputed, {'findings': [], 'finding_followup': [fixed]}, 'result',
                                      'now', disputed, files, None, snapshot_sha256=snapshot, recombined=True,
                                      evidence_sha256='after')
            self.assertEqual(closed[key]['status'], 'RESOLVED')

    def test_review_evidence_detects_private_edits_and_only_proves_named_deletions(self):
        from ase.evidence.check_inputs import MANIFEST_PATH, PACKET_PREFIX
        from ase.findings import SOURCE_CHANGES, _review_evidence, reconcile_review

        private_path = '.devframework/local/checks/probe.py'
        checks = {'path': MANIFEST_PATH, 'content': json.dumps({'inputs': [
            {'path': private_path, 'sha256': 'a' * 64}]})}
        before = [{'path': 'app.py', 'sha256': 'b' * 64}, checks]
        checked = {**checks, 'content': checks['content'].replace('a' * 64, 'c' * 64)}
        private_after = [before[0], checked, {'path': PACKET_PREFIX + private_path, 'sha256': 'd' * 64}]
        before_basis, _, _ = _review_evidence(before, 'actions')
        after_basis, private_paths, _ = _review_evidence(private_after, 'actions')
        self.assertNotEqual(before_basis, after_basis)
        self.assertIn(PACKET_PREFIX + private_path, private_paths)
        after = [{'path': SOURCE_CHANGES, 'content': json.dumps({'changes': [
            {'path': 'app.py', 'before_sha256': 'b' * 64, 'after_sha256': None}]})}]
        current_basis, paths, deleted = _review_evidence(after, 'actions')
        opened = reconcile_review({}, {'findings': [P1]}, 'open', before_basis, {}, {'app.py'}, None)
        close = {'findings': [], 'finding_followup': [{'id': finding_id(P1), 'outcome': 'FIXED',
                 'source': SOURCE_CHANGES, 'evidence': 'The offending file was removed.'}]}
        with self.assertRaisesRegex(ValueError, 'current packet'):
            reconcile_review(opened, close, 'wrong', current_basis, opened, paths, None, deleted={'another.py'})
        resolved = reconcile_review(opened, close, 'verified', current_basis, opened, paths, None, deleted=deleted)
        self.assertEqual(resolved[finding_id(P1)]['status'], 'RESOLVED')

    def test_a_finding_about_the_trace_closes_only_after_the_trace_or_ledger_changed(self):
        from ase.findings import _change_evidence_sha256, _review_evidence, _review_snapshot, reconcile_review
        from ase.review.justification import EVIDENCE_FILE as CHANGE_EVIDENCE

        before = [{'path': 'app.py', 'sha256': 'b' * 64}, {'path': CHANGE_EVIDENCE, 'content': '{"trace": 1}'}]
        after = [before[0], {'path': CHANGE_EVIDENCE, 'content': '{"trace": 2}'}]
        basis, paths, _ = _review_evidence(after, 'actions')
        self.assertEqual(basis, _review_evidence(before, 'actions')[0])
        self.assertIn(CHANGE_EVIDENCE, paths)
        old, new = _change_evidence_sha256(before), _change_evidence_sha256(after)
        self.assertNotEqual(old, new)
        self.assertIsNone(_change_evidence_sha256(before[:1]))
        opened = reconcile_review({}, {'findings': [P1]}, 'open', basis, {}, paths, None, evidence_sha256=old)
        key = finding_id(P1)
        close = {'findings': [], 'finding_followup': [{'id': key, 'outcome': 'FIXED', 'source': CHANGE_EVIDENCE,
                 'evidence': 'The trace now lists the consumer it left out.'}]}
        with self.assertRaisesRegex(ValueError, 'changed records'):
            reconcile_review(opened, close, 'same', basis, opened, paths, None, evidence_sha256=old)
        closed = reconcile_review(opened, close, 'fixed', basis, opened, paths, None, evidence_sha256=new)
        self.assertEqual(closed[key]['status'], 'RESOLVED')
        repeat = {'findings': [{**P1, 'same_finding_id': key}]}
        reopened = reconcile_review(closed, repeat, 'part', basis, opened, {'app.py'}, 'alpha')
        self.assertEqual(reopened[key]['status'], 'OPEN')
        self.assertEqual(reopened[key]['open_evidence_sha256'], new)
        with self.assertRaisesRegex(ValueError, 'changed records'):
            reconcile_review(reopened, close, 'same', basis, reopened, paths, None, evidence_sha256=new)
        regression = reconcile_review(closed, repeat, 'later', basis, closed, {'app.py'}, 'alpha')
        self.assertIsNone(regression[key]['open_evidence_sha256'])
        rediscovered = reconcile_review(regression, {'findings': [P1]}, 'whole', 'restored', {}, paths, None,
                                       evidence_sha256=new, snapshot_sha256='rediscovery')
        self.assertEqual(rediscovered[key]['open_evidence_sha256'], new)
        self.assertEqual(rediscovered[key]['open_source_sha256'], 'restored')
        self.assertEqual(rediscovered[key]['part_id'], 'alpha')
        objections = {}
        mixed = {'findings': [P1], 'finding_followup': [{'id': 'other', 'outcome': 'FIXED',
                 'source': 'absent.txt', 'evidence': 'Not in this packet.'}]}
        other = {**opened[key], 'id': 'other', 'finding': P2}
        with self.assertRaisesRegex(ValueError, 'current packet'):
            reconcile_review({**regression, 'other': other}, mixed, 'whole', 'restored', {'other': other},
                             paths, None, objections=objections, evidence_sha256=new, snapshot_sha256='rediscovery')
        self.assertEqual(objections, rediscovered)
        additional = {**P1, 'message': 'A distinct caller is still missing.'}
        duplicate = {**P1, 'message': 'A duplicate report.'}
        mixed['findings'] = [additional, P1]
        for findings, expected in ((mixed['findings'], 'current packet'),
                                   ([*mixed['findings'], duplicate, duplicate], 'same finding more than once')):
            objections = {}
            with self.assertRaisesRegex(ValueError, expected):
                reconcile_review({**regression, 'other': other}, {**mixed, 'findings': findings}, 'whole',
                                 'restored', {'other': other}, paths, None, objections=objections,
                                 evidence_sha256=new, snapshot_sha256='rediscovery')
            self.assertEqual(set(objections), {finding_id(report) for report in findings})
            self.assertEqual(objections[finding_id(additional)]['last_reported_in'], 'whole')
            self.assertEqual(objections[finding_id(additional)]['status'], 'OPEN')
        with self.assertRaisesRegex(ValueError, 'changed records'):
            reconcile_review(rediscovered, close, 'same', basis, rediscovered, paths, None, evidence_sha256=new)
        resolved = reconcile_review(rediscovered, close, 'fresh', basis, rediscovered, paths, None, evidence_sha256=old)
        self.assertEqual(resolved[key]['status'], 'RESOLVED')
        still_open = {'findings': [], 'finding_followup': [{'id': key, 'outcome': 'STILL_OPEN',
                      'source': 'app.py', 'evidence': 'The call still exists.'}]}
        self.assertEqual(reconcile_review(opened, still_open, 'ordinary', basis, opened, paths, None,
                                          evidence_sha256=new), opened)
        disputed = reconcile_review(closed, still_open, 'part', basis, opened, {'app.py'}, 'alpha', shared={key})
        self.assertEqual(disputed[key]['status'], 'OPEN')
        self.assertEqual(disputed[key]['last_reported_in'], 'open')
        self.assertEqual(disputed[key]['open_evidence_sha256'], new)
        first = reconcile_review(opened, still_open, 'part', basis, opened, {'app.py'}, 'alpha', shared={key})
        self.assertEqual(reconcile_review(first, close, 'whole', basis, opened, paths, None, evidence_sha256=new), first)
        unverified = {'findings': [], 'finding_followup': [{'id': key, 'outcome': 'UNVERIFIED'}]}
        self.assertEqual(reconcile_review(closed, unverified, 'part', basis, opened, {'app.py'}, 'alpha'), closed)
        whole = reconcile_review(opened, still_open, 'whole', basis, opened, paths, None,
                                 evidence_sha256=new, shared={key})
        reported = reconcile_review(opened, repeat, 'whole', basis, opened, paths, None,
                                    evidence_sha256=new, shared={key})
        corrected = _change_evidence_sha256([before[0], {'path': CHANGE_EVIDENCE, 'content': '{"trace": 3}'}])
        for objection in (whole, reported):
            self.assertEqual(objection[key]['open_evidence_sha256'], new)
            for response in (repeat, still_open):
                current = reconcile_review(objection, response, 'part', 'source-2', opened, {'app.py'}, 'alpha',
                                           shared={key})
                self.assertEqual(current[key]['open_evidence_sha256'], new)
                with self.assertRaisesRegex(ValueError, 'changed records'):
                    reconcile_review(current, close, 'same', basis, current, paths, None,
                                     evidence_sha256=new, shared={key})
                fixed = reconcile_review(current, close, 'fresh', basis, current, paths, None,
                                         evidence_sha256=corrected, shared={key})
                self.assertEqual(fixed[key]['status'], 'RESOLVED')
        for outcome in ('FIXED', 'DISPROVED'):
            answer = {'id': key, 'outcome': outcome, 'source': 'app.py', 'evidence': 'Checked the call.'}
            part = {'findings': [], 'finding_followup': [answer]}
            settled = reconcile_review(whole, part, 'part', 'changed', opened, {'app.py'}, 'alpha', shared={key})
            self.assertEqual(settled[key]['status'], 'OPEN')
            self.assertEqual(settled[key]['last_reported_in'], 'open')
            with self.assertRaisesRegex(ValueError, 'changed records'):
                reconcile_review(settled, close, 'same', basis, settled, paths, None, evidence_sha256=new, shared={key})
            later = reconcile_review(whole, part, 'later', 'changed', whole, {'app.py'}, 'alpha', shared={key})
            self.assertEqual(later[key]['status'], 'RESOLVED')
        # Cited as fixed in the source, the finding still needs changed source.
        by_source = {**close, 'finding_followup': [{**close['finding_followup'][0], 'source': 'app.py'}]}
        bindings = {'fingerprint': 'same-files', 'verification_context_sha256': 'first-action'}
        first_basis = _review_evidence(before, bindings['verification_context_sha256'])[0]
        first = reconcile_review(opened, still_open, 'part', first_basis, opened, paths, 'alpha',
                                 shared={key}, snapshot_sha256=_review_snapshot(bindings))
        with self.assertRaisesRegex(ValueError, 'different source'):
            reconcile_review(first, by_source, 'same', 'other-view', first, paths, None,
                             shared={key}, snapshot_sha256=_review_snapshot({**bindings, 'review_part_sha256': 'other'}))
        changed = {**bindings, 'verification_context_sha256': 'corrected-action'}
        changed_basis = _review_evidence(before, changed['verification_context_sha256'])[0]
        fixed_action = reconcile_review(first, by_source, 'action', changed_basis, first, paths, None,
                                        shared={key}, snapshot_sha256=_review_snapshot(changed))
        self.assertEqual(fixed_action[key]['status'], 'RESOLVED')
        for response in (repeat, still_open):
            part_only = reconcile_review(opened, response, 'part', 'second', opened, {'app.py'}, 'alpha',
                                         shared={key}, snapshot_sha256='current')
            for unchanged in ('second', 'different-packet'):
                with self.assertRaisesRegex(ValueError, 'different source'):
                    reconcile_review(part_only, by_source, 'same', unchanged, part_only, paths, None,
                                     evidence_sha256=new, shared={key}, snapshot_sha256='current')
            fixed = reconcile_review(part_only, by_source, 'fresh', 'third', part_only, paths, None,
                                     evidence_sha256=new, shared={key}, snapshot_sha256='corrected')
            self.assertEqual(fixed[key]['status'], 'RESOLVED')
            disproof = {'findings': [], 'finding_followup': [
                {**by_source['finding_followup'][0], 'outcome': 'DISPROVED'}]}
            disproved = reconcile_review(part_only, disproof, 'disproof', 'second', part_only, paths, None,
                                         evidence_sha256=new, shared={key}, snapshot_sha256='current')
            regression = reconcile_review(disproved, repeat, 'regression', 'third', disproved, paths, None,
                                          evidence_sha256=new, shared={key}, snapshot_sha256='regressed')
            self.assertNotIn('open_part_source_sha256', regression[key])
            restored = reconcile_review(regression, by_source, 'restored', 'second', regression, paths, None,
                                        evidence_sha256=new, shared={key}, snapshot_sha256='current')
            self.assertEqual(restored[key]['status'], 'RESOLVED')
            for early, later in (('alpha', None), (None, 'alpha')):
                first = reconcile_review(opened, response, 'first', 'old', opened, paths, early,
                                         shared={key}, snapshot_sha256='before')
                second = reconcile_review(first, response, 'second', 'bad', first, paths, later,
                                          shared={key}, snapshot_sha256='broken')
                restored = reconcile_review(second, by_source, 'third', 'old', second, paths, early,
                                            shared={key}, snapshot_sha256='before')
                self.assertEqual(restored[key]['status'], 'RESOLVED')
        for response in (repeat, still_open):
            confirmed = reconcile_review(opened, response, 'whole', 'second', opened, paths, None,
                                         evidence_sha256=new, shared={key})
            for other in (unverified, repeat, still_open):
                current = reconcile_review(confirmed, other, 'part', 'partial', opened, {'app.py'}, 'alpha',
                                           shared={key})
                with self.assertRaisesRegex(ValueError, 'different source'):
                    reconcile_review(current, by_source, 'same', 'second', current, paths, None,
                                     evidence_sha256=new, shared={key})
                fixed = reconcile_review(current, by_source, 'fresh', 'third', current, paths, None,
                                         evidence_sha256=new, shared={key})
                self.assertEqual(fixed[key]['status'], 'RESOLVED')
                if other is not unverified:
                    with self.assertRaisesRegex(ValueError, 'different source'):
                        reconcile_review(current, by_source, 'same', 'partial', current, {'app.py'}, 'alpha',
                                         shared={key})
        with self.assertRaisesRegex(ValueError, 'different source'):
            reconcile_review(opened, by_source, 'source', basis, opened, paths, None, evidence_sha256=new)
        legacy = {key: {name: value for name, value in opened[key].items() if name != 'open_evidence_sha256'}}
        with self.assertRaisesRegex(ValueError, 'before the trace and ledger were tracked'):
            reconcile_review(legacy, close, 'legacy', basis, legacy, paths, None, evidence_sha256=new)
        # Raised without the records in view, the finding is not fixed in them.
        unseen = {key: {**opened[key], 'open_evidence_sha256': None}}
        with self.assertRaisesRegex(ValueError, 'changed records'):
            reconcile_review(unseen, close, 'unseen', basis, unseen, paths, None, evidence_sha256=new)

    def test_a_legacy_finding_keeps_no_baseline_when_its_last_review_cannot_be_verified(self):
        from ase.state import append_event
        from ase.store import Store

        directory = tempfile.TemporaryDirectory(prefix='ase-finding-baseline-')
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        (base / 'repo').mkdir()
        store = Store(base / 'repo', base / 'state')
        self.addCleanup(store.close)
        unreadable, mismatched, unverified = base / 'unreadable', base / 'mismatched', base / 'unverified'
        for root in (unreadable, mismatched, unverified):
            root.mkdir()
        receipt = {'role': 'review', 'status': 'COMPLETE'}
        for root in (mismatched, unverified):
            (root / 'receipt.json').write_text(json.dumps(receipt), encoding='utf-8')
        events = {'r1': None, 'r2': unreadable, 'r3': mismatched, 'r4': unverified}
        for name, root in events.items():
            if root is not None:
                append_event(store.db, 'review-findings:t:' + name, 'review_findings', 't', {
                    'receipt_sha256': hash_value(receipt) if name == 'r4' else name, 'artifact_root': str(root)})
        rows = {name: {'id': name, 'status': 'OPEN', 'last_reported_in': hash_value(receipt) if name == 'r4' else name}
                for name in events}
        baselines = Findings(store)._evidence_baselines('t', rows)
        self.assertEqual([name for name, row in baselines.items() if 'open_evidence_sha256' in row], [])

    def test_a_split_task_gives_the_whole_task_review_the_findings_it_raised_with_the_records_in_view(self):
        from ase.findings import JOURNAL
        from ase.state import write_record
        from ase.store import Store

        directory = tempfile.TemporaryDirectory(prefix='ase-finding-routing-')
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        (base / 'repo').mkdir()
        store = Store(base / 'repo', base / 'state')
        self.addCleanup(store.close)
        at_part = {**P1, 'path': 'alpha/app.py'}
        rows = {'with': {'id': 'with', 'part_id': None, 'status': 'OPEN', 'last_reported_in': 'r', 'finding': at_part,
                         'open_evidence_sha256': 'e' * 64},
                'without': {'id': 'without', 'part_id': None, 'status': 'OPEN', 'last_reported_in': 'r',
                            'finding': at_part, 'open_evidence_sha256': None},
                'part': {'id': 'part', 'part_id': 'alpha', 'status': 'OPEN', 'last_reported_in': 'r', 'finding': at_part,
                         'open_evidence_sha256': None},
                'repeated': {'id': 'repeated', 'part_id': 'alpha', 'status': 'OPEN', 'last_reported_in': 'r',
                             'finding': at_part, 'open_evidence_sha256': 'e' * 64},
                'legacy': {'id': 'legacy', 'part_id': None, 'status': 'OPEN', 'last_reported_in': 'r', 'finding': at_part},
                'whole': {'id': 'whole', 'part_id': None, 'status': 'OPEN', 'last_reported_in': 'r', 'finding': P1,
                          'open_evidence_sha256': None}}
        write_record(store.db, JOURNAL, 't:', rows, expected_revision=0)
        write_record(store.db, JOURNAL, 't:change', {'with': rows['with']}, expected_revision=0)
        parts = [{'id': 'alpha', 'resources': ['alpha']}, {'id': 'beta', 'resources': ['beta']}]
        task = {'task_id': 't', 'contract': {'review_packet': {'version': 1, 'changed_files': 'full', 'parts': parts},
                                             'stages': [{'id': 'change'}]}}
        baseline = Findings._evidence_baselines

        def legacy_review_had_the_records(journal, task_id, stored):
            filled = baseline(journal, task_id, stored)
            filled['legacy']['open_evidence_sha256'] = 'f' * 64
            return filled

        with patch('ase.tasks.TaskService.snapshot', return_value={'task_id': 't', 'contract_hash': 'c1'}):
            journal = Findings(store)
            self.assertEqual(sorted(journal.for_review(task, None)), ['repeated', 'whole', 'with'])
            with patch.object(Findings, '_evidence_baselines', new=legacy_review_had_the_records):
                self.assertEqual(sorted(journal.for_review(task, None)), ['legacy', 'repeated', 'whole', 'with'])
            self.assertEqual(sorted(journal.for_review(task, None, 'alpha')),
                             ['legacy', 'part', 'repeated', 'with', 'without'])
            self.assertEqual(sorted(journal.for_review(task, None, 'beta')), [])
            self.assertEqual(sorted(journal.for_review(task, 'change')), [])
            unsplit = {**task, 'contract': {'stages': [{'id': 'change'}]}}
            with patch.object(Findings, '_evidence_baselines', side_effect=AssertionError('read a receipt')):
                self.assertEqual(sorted(journal.for_review(unsplit, None)), sorted(rows))

    def test_only_the_whole_task_review_with_justification_is_told_to_cite_the_ledger(self):
        from ase.review.justification import EVIDENCE_FILE, POLICY
        from ase.review.service import _with_finding_history

        class Journal:
            def seed_current_review(self, *args):
                pass

            def for_review(self, *args):
                return {'k': {'id': 'k', 'status': 'OPEN', 'last_reported_in': 'r', 'finding': P1}}

            def journal(self, task_id):
                return []

        def told(contract, stage_id, part_id):
            handoff = {'instruction': ''}
            task = {'task_id': 't', 'contract': {'profile': 'software', 'stages': [], **contract}}
            _with_finding_history(Journal(), task, stage_id, part_id, {'properties': {'findings': {'items': {
                'properties': {}, 'required': []}}}, 'required': []}, handoff)
            return handoff['instruction']

        justified = {'change_justification': dict(POLICY)}
        self.assertIn(EVIDENCE_FILE, told(justified, None, None))
        self.assertNotIn(EVIDENCE_FILE, told(justified, 'change', None))
        self.assertNotIn(EVIDENCE_FILE, told(justified, None, 'alpha'))
        self.assertNotIn(EVIDENCE_FILE, told({}, None, None))
        split = {**justified, 'review_packet': {'version': 1, 'changed_files': 'full', 'parts': [
            {'id': 'alpha', 'resources': ['alpha']}, {'id': 'beta', 'resources': ['beta']}]}}
        self.assertIn('closes here only by citing a path this packet holds', told(split, None, None))
        self.assertNotIn('review part', told(justified, None, None))

    def test_split_task_disposed_duplicates_keep_changed_claims_separate(self):
        from ase.findings import reconcile_review
        key = finding_id(P2)
        original = reconcile_review({}, {'findings': [P2]}, 'old', 'before', {}, set(), None)
        presented = {key: {**original[key], 'status': 'OWNER_DISPOSED'}}
        changed = {**P2, 'severity': 'P1', 'same_finding_id': key}
        another = {**changed, 'message': 'A different call fails.'}
        unchanged = {**P2, 'same_finding_id': key}
        for part, snapshot in ((None, None), (None, 'split'), ('alpha', 'split')):
            for reports in ([changed, changed], [unchanged, changed, another], [another, changed, unchanged],
                            [unchanged, unchanged]):
                kept = {}
                with self.assertRaisesRegex(ValueError, 'same finding more than once'):
                    reconcile_review(original, {'findings': reports}, 'new', 'now', presented, set(), part,
                                     snapshot_sha256=snapshot, objections=kept)
                if part is None and unchanged in reports:
                    repeated = kept.pop(key)
                    self.assertEqual(repeated['last_reported_in'], 'new')
                    self.assertEqual((repeated['finding'], repeated['part_id']), (P2, None))
                self.assertNotIn(key, kept)
                expected = {finding_id(issue) for issue in reports if issue['severity'] == 'P1'}
                self.assertEqual({finding_id(row['finding']) for row in kept.values()}, expected)
                self.assertEqual(len(kept), len(expected))
                for row in kept.values():
                    self.assertEqual((row['status'], row['part_id'], row['last_reported_in']), ('OPEN', part, 'new'))

    def test_split_task_only_changed_disposed_claims_trigger_recombined_recovery(self):
        from ase.findings import reconcile_review
        key = finding_id(P2)
        original = reconcile_review({}, {'findings': [P2]}, 'old', 'before', {}, set(), None, snapshot_sha256='split')
        presented = {key: {**original[key], 'status': 'OWNER_DISPOSED'}}
        extra = {**P1, 'message': 'Unrelated ordinary issue.'}
        for issue in (P2, {**P2, 'severity': 'P1'}):
            repeated = {**issue, 'same_finding_id': key}
            kept = {}
            with self.assertRaisesRegex(ValueError, 'same finding more than once'):
                reconcile_review(original, {'findings': [extra, repeated, repeated]}, 'new', 'now', presented,
                                 set(), None, snapshot_sha256='later', recombined=True, objections=kept)
            if issue == P2:
                self.assertEqual(kept.pop(key)['last_reported_in'], 'new')
            self.assertCountEqual([row['finding'] for row in kept.values()], [] if issue == P2 else [extra, issue])


class ReviewProjectionTests(unittest.TestCase):
    extra = {**P1, 'message': 'A distinct caller fails.'}

    def setUp(self):
        self.enterContext(patched_verify_receipt(side_effect=lambda receipt, **kwargs: receipt))

    def start(self, issue=None, *, split=True, stage=None):
        from test_lead_inventory import LeadInventoryTests
        fixture = LeadInventoryTests()
        self.addCleanup(fixture.doCleanups)
        self.case = fixture.software(2)
        self.journal = Findings(self.case.store)
        self.task = self.case.tasks.snapshot('lead')
        self.stage = stage
        self.source = self.task
        self.part = {'id': 'alpha', 'resources': ['app.py']}
        if split:
            parts = [self.part, {'id': 'beta', 'resources': ['other.py']}]
            packet = {'version': 1, 'changed_files': 'full_bodies', 'parts': parts}
            self.source = {**self.task, 'contract': {**self.task['contract'], 'review_packet': packet}}
        if issue:
            self.project('initial', [issue])
            return finding_id(issue)

    def history(self, partial=False):
        return self.journal.for_review(self.source, self.stage, 'alpha' if partial else None)

    def project(self, label, findings=(), *, followup=(), ledger=None, part_history=None, paired=None, body='input'):
        from ase.evidence.representation import part_hash
        from ase.findings import SOURCE_CHANGES
        from ase.protocol import canonical, sha256
        case = self.case
        partial = part_history is not None
        owner = 'alpha' if partial else None
        history = part_history if partial else self.history()
        root = case.store.root / 'tasks' / 'lead' / 'sessions' / label
        root.mkdir(parents=True)
        changes = json.dumps({'changes': [{'path': 'app.py', 'after_sha256': sha256(body.encode())}]})
        bodies = {'app.py': body, SOURCE_CHANGES: changes}
        if not partial:
            bodies[justification.EVIDENCE_FILE] = ledger or label
        files = [{'path': path, 'content': body, 'sha256': sha256(body.encode())} for path, body in bodies.items()]
        request = canonical({'project': {'root': str(case.root)}, 'source_packet': {'files': files},
                             'handoff': {'finding_history': list(history.values())}})
        (root / 'request.json').write_bytes(request)
        hour = '11' if label == 'contradictory' else '08'
        receipt = {'evidence_kind': 'independent_cli', 'execution_id': label, 'status': 'COMPLETE',
            'artifact_root': str(root), 'request_sha256': sha256(request), 'ended_at_utc': f'2025-01-01T{hour}:00:00+00:00',
            'artifacts': {'request': {'path': str(root / 'request.json')}},
            'bindings': {'workspace_id': case.store.workspace_id, 'fingerprint': 'snapshot',
                         'review_part_sha256': part_hash(self.part) if partial else None},
            'request_identity': {'project_id': case.store.project_id, 'role': 'review', 'stage_id': self.stage, 'purpose': None},
            'result': {'session_id': label, 'payload': {'summary': 'Protocol fixture', 'findings': list(findings),
                                                         'finding_followup': list(followup)}}}
        (root / 'receipt.json').write_bytes(canonical(receipt))
        self.journal.record_review(self.source, self.stage, owner, receipt, presented=history, sibling_evidence_sha256=paired)
        if partial:
            case.controller._save('verification_part', part_key('lead', self.stage, owner), receipt)
        else:
            case.controller._save('verification', 'lead:review', receipt)
        return sha256((ledger or label).encode())

    def pair(self, whole, part, *, whole_followup=(), part_followup=(), label='review'):
        partial = self.history(True)
        digest = self.project(label, whole, followup=whole_followup)
        self.project(label + '-part', part, part_history=partial, followup=part_followup, paired=digest)
        return digest

    def replace(self):
        if self.source is self.task:
            self.project('replacement')
        else:
            self.pair([], [], label='replacement')

    def waive(self, key=None):
        if key is None:
            key, = [row['id'] for row in self.journal.journal('lead') if row['finding'] == P2 and row['part_id'] is None]
        self.journal.dispose('lead', key, 'waive', reason='Accepted P2', user_message_ref='test:waiver',
                             owner_quote='Waive this minor issue.')

    def assert_gate(self, expected, disposed=0):
        verdict = GateService(self.case.store).gate('lead')
        active, decisions = self.journal.review_obligations(self.task, None, self.journal.current('lead'))
        self.assertEqual(len(decisions), disposed)
        self.assertCountEqual([row['id'] for row in active], verdict.get('open_review_findings', []))
        self.assertCountEqual([row['finding'] for row in active], expected)
        return {row['id']: row for row in active}

    def objection(self, key):
        return {'id': key, 'outcome': 'STILL_OPEN', 'source': 'app.py', 'evidence': 'Still present.'}

    def missing(self, key):
        return {'id': key, 'outcome': 'FIXED', 'source': 'absent', 'evidence': 'Missing.'}

    def reject_same_ledger(self, key, ledger):
        fixed = {'id': key, 'outcome': 'FIXED', 'source': justification.EVIDENCE_FILE, 'evidence': 'Same ledger.'}
        with self.assertRaisesRegex(ValueError, 'changed records'):
            self.project('retry', followup=[fixed], ledger=ledger)

    def test_split_task_conflicting_scopes_after_replacement(self):
        for first, second in ((P1, P2), (P2, P1)):
            with self.subTest(first=first):
                key = self.start(P2)
                self.pair([{**first, 'same_finding_id': key}], [{**second, 'same_finding_id': key}])
                self.replace()
                self.assert_gate([P1, P2])

    def test_split_task_linked_revisions_with_objections(self):
        for second, expected in ((P1, [P1]), (self.extra, [P1, self.extra])):
            with self.subTest(second=second):
                key = self.start(P2)
                objection = [self.objection(key)]
                self.pair([{**P1, 'same_finding_id': key}], [{**second, 'same_finding_id': key}],
                          whole_followup=objection, part_followup=objection)
                self.replace()
                active = self.assert_gate(expected)
                if second == P1:
                    receipts = active[key]['objection_receipts']
                    self.assertEqual(set(receipts), {'whole', 'part'})
                    self.assertEqual(len(set(receipts.values())), 2)

    def test_split_task_part_maintains_original_after_downgrade(self):
        for repeat in (False, True):
            with self.subTest(repeat=repeat):
                key = self.start(P1)
                reports = [{**P1, 'same_finding_id': key}] if repeat else []
                digest = self.pair([{**P2, 'same_finding_id': key}], reports, part_followup=[self.objection(key)])
                self.replace()
                held = self.assert_gate([P1, P2])[key]
                self.assertEqual(held['finding'], P1)
                self.assertEqual(held['part_id'], 'alpha')
                self.assertIn('last_objection_in', held)
                self.assertEqual(held['open_evidence_sha256'], digest)
                for partial in (False, True):
                    self.assertEqual(self.history(partial)[key]['finding'], P1)
                self.reject_same_ledger(key, 'review')
                self.waive()
                self.assert_gate([P1], disposed=1)

    def test_split_task_duplicate_part_objection_survives_downgrade(self):
        for count in (1, 2):
            with self.subTest(count=count):
                key = self.start(P1)
                digest = self.pair([{**P2, 'same_finding_id': key}], [{**P1, 'same_finding_id': key}] * count)
                self.replace()
                self.waive()
                held = self.assert_gate([P1], disposed=1)[key]
                self.assertEqual(held['part_id'], 'alpha')
                if count == 2:
                    self.assertEqual(held['last_objection_in'], held['objection_receipts']['part'])
                else:
                    self.assertNotIn('last_objection_in', held)
                self.assertEqual(held['open_evidence_sha256'], digest)
                for partial in (False, True):
                    self.assertEqual(self.history(partial)[key]['finding'], P1)
                self.reject_same_ledger(key, 'review')

    def test_split_task_duplicate_part_repetition_of_a_sibling_revision_keeps_its_objection(self):
        for reports, disputed, expected in ((1, False, [P2]), (2, False, [P2]), (0, False, [P1, P2]), (2, True, [P1, P2])):
            with self.subTest(reports=reports, disputed=disputed):
                key = self.start(P1)
                revised = {**P2, 'same_finding_id': key}
                part = [revised] * reports if reports else [{**P1, 'same_finding_id': key}, revised]
                self.pair([revised], part, part_followup=[self.objection(key)] if disputed else ())
                self.replace()
                active = self.assert_gate(expected)
                held, = [row for row in active.values() if row['finding'] == P2]
                self.assertEqual(held['part_id'], 'alpha')
                if len(part) > 1:
                    self.assertEqual(held['last_objection_in'], held['objection_receipts']['part'])
                if P1 in expected:
                    self.assertEqual(active[key]['finding'], P1)
                    self.assertEqual(active[key]['last_objection_in'], held['last_objection_in'])
                with self.assertRaisesRegex(ValueError, 'Split review findings'):
                    self.waive(finding_id(P2))
                if disputed:
                    fixed = {'id': key, 'outcome': 'FIXED', 'source': justification.EVIDENCE_FILE,
                             'evidence': 'Changed records.'}
                    self.project('fixed', followup=[fixed], ledger='changed')
                    self.assertEqual(list(self.assert_gate([P2]).values()), [held])

    def test_split_task_duplicate_part_repetition_of_an_unchanged_claim_keeps_it_with_the_part(self):
        for case in ('repeated', 'disputed', 'closed', 'waived', 'whole'):
            with self.subTest(case=case):
                key = self.start(P2)
                part = [{**P2, 'same_finding_id': key}] * 2
                if case == 'waived':
                    partial = self.history(True)
                    self.waive(key)
                    self.project('review-part', part, part_history=partial)
                elif case == 'whole':
                    self.pair([], part[:1])
                    self.project('whole-repeat', part)
                else:
                    fixed = {'id': key, 'outcome': 'FIXED', 'source': justification.EVIDENCE_FILE,
                             'evidence': 'Changed records.'}
                    self.pair([], part, whole_followup=[fixed] if case == 'closed' else (),
                              part_followup=[self.objection(key)] if case == 'disputed' else ())
                self.replace()
                held, = self.assert_gate([P2]).values()
                self.assertEqual((held['id'], held['part_id']), (key, 'alpha'))
                self.assertEqual(held['last_objection_in'], held['objection_receipts']['whole' if case == 'whole' else 'part'])
                with self.assertRaisesRegex(ValueError, 'Split review findings'):
                    self.waive(key)

    def test_stage_part_duplicate_repetition_keeps_the_claim_with_the_part(self):
        for case in ('repeated', 'disputed', 'other', 'resolved', 'whole'):
            with self.subTest(case=case):
                key = self.start(P2, stage='finish')
                claim = {**(self.extra if case in ('other', 'resolved') else P2), 'same_finding_id': key}
                fixed = {'id': key, 'outcome': 'FIXED', 'source': 'app.py', 'evidence': 'Changed source.'}
                if case == 'resolved':
                    self.project('stage-closed', followup=[fixed], part_history=self.history(True), body='changed')
                if case in ('other', 'resolved', 'whole'):
                    with self.assertRaisesRegex(ValueError, 'more than once'):
                        if case == 'whole':
                            self.project('stage-whole', [{**P2, 'same_finding_id': ''}] * 2)
                        else:
                            self.project('stage-part', [claim] * 2, part_history=self.history(True))
                    held, = self.journal.journal('lead')
                    status = 'RESOLVED' if case == 'resolved' else 'OPEN'
                    self.assertEqual((held['id'], held['status'], held['part_id']), (key, status, None))
                    self.assertNotIn('objection_receipts', held)
                    continue
                self.project('stage-part', [claim] * 2, part_history=self.history(True), body='changed',
                             followup=[self.objection(key)] if case == 'disputed' else ())
                receipt = read_record(self.case.store.db, 'verification_part', part_key('lead', 'finish', 'alpha'))['payload']
                self.assertIn('more than once', self.journal.projection_error('lead', 'finish', receipt))
                held, = self.journal.journal('lead')
                self.assertEqual((held['id'], held['status'], held['part_id']), (key, 'OPEN', 'alpha'))
                self.assertEqual(held['last_objection_in'], held['objection_receipts']['part'])
                with self.assertRaisesRegex(ValueError, 'Split review findings'):
                    self.waive(key)
                self.project('stage-fixed', followup=[fixed], part_history=self.history(True), body='changed')
                self.assertEqual(self.journal.journal('lead')[0]['status'], 'RESOLVED')

    def test_split_task_ordinary_waiver_outside_presented_history(self):
        key = self.start(P1, split=False)
        self.project('lowered', [{**P2, 'same_finding_id': key}])
        self.waive()
        candidates = [{**self.extra, 'line': line} for line in range(1, 1001)]
        others = [issue for issue in candidates if finding_id(issue) > key][:40]
        self.assertEqual(len(others), 40)
        self.project('others', others)
        self.project('closed', followup=[{'id': finding_id(issue), 'outcome': 'DISPROVED',
                                          'source': 'app.py', 'evidence': 'Not reachable.'} for issue in others])
        self.assertEqual(len(self.history()), 40)
        self.assertNotIn(key, self.history())
        with self.assertRaisesRegex(ValueError, 'presented'):
            self.project('hidden-link', [{**P1, 'same_finding_id': key}])
        claim = {**P1, 'same_finding_id': ''}
        self.project('returning', [claim, claim, self.extra])
        self.replace()
        active = self.assert_gate([P1], disposed=1)
        self.assertNotIn(key, active)
        self.assertEqual(next(row['finding'] for row in self.journal.journal('lead') if row['id'] == key), P2)

    def test_split_task_matching_claim_does_not_transfer_part_ownership(self):
        for repeat in (False, True):
            with self.subTest(repeat=repeat):
                key = self.start(P1)
                lower = [{**P2, 'same_finding_id': key}]
                self.pair([], lower, whole_followup=[self.objection(key)])
                prior, = [row for row in self.history(True).values() if row['finding'] == P2]
                if repeat:
                    self.pair(lower, [], part_followup=[self.objection(key)], label='revised')
                self.replace()
                if repeat:
                    self.waive()
                else:
                    with self.assertRaisesRegex(ValueError, 'Split review findings'):
                        self.waive(finding_id(P2))
                held = self.assert_gate([P1, P2], disposed=int(repeat))
                self.assertIn('last_objection_in', held[key])
                self.assertEqual(self.history(True)[prior['id']], prior)

    def test_split_task_waiver_covers_only_linked_repetition(self):
        for linked, expected in ((True, []), (False, [P2])):
            with self.subTest(linked=linked):
                key = self.start(P2)
                self.waive()
                self.pair([], [{**P2, 'same_finding_id': key if linked else ''}])
                self.replace()
                active = self.assert_gate(expected, disposed=1)
                if not linked:
                    self.assertEqual(next(iter(active.values()))['part_id'], 'alpha')

    def test_split_task_reused_derived_id_preserves_a_sibling_escalation(self):
        key = self.start(P2)
        self.waive()
        other = {**P2, 'message': 'Another minor issue.'}
        lower = [{**other, 'same_finding_id': key}] * 2
        self.project('prior', lower)
        derived, = set(self.history()) - {key}
        self.pair([{**P1, 'same_finding_id': derived}], lower)
        self.replace()
        active = self.assert_gate([P1, other], disposed=1)
        self.assertEqual(active[derived]['finding'], P1)
        self.assertIsNone(active[derived]['part_id'])
        self.assertEqual(next(row['part_id'] for row in active.values() if row['finding'] == other), 'alpha')

    def test_split_task_unlinked_fallback_preserves_earlier_escalation(self):
        key = self.start(P2)
        self.project('raised', [{**P1, 'same_finding_id': key}, self.extra])
        self.project('mixed', [{**P2, 'same_finding_id': ''}], followup=[self.missing(finding_id(self.extra))])
        self.replace()
        self.waive()
        self.assert_gate([P1, self.extra], disposed=1)

    def test_split_task_contradictory_closure_preserves_original_report(self):
        for original, changed in ((P1, P2), (P2, P1)):
            with self.subTest(original=original):
                key = self.start(original)
                saved = self.history()[key]
                self.project('contradictory', [{**changed, 'same_finding_id': key}], followup=[self.missing(key)])
                self.assertEqual(self.history()[key], saved)
                self.replace()
                self.waive()
                self.assert_gate([P1], disposed=1)

    def test_split_task_invalid_other_closure_preserves_disputed_evidence(self):
        from ase import prompts
        key = self.start(P1)
        self.project('another', [self.extra])
        before = self.history()[key]
        digest = self.project('contradictory', [{**P2, 'same_finding_id': key}],
                              followup=[self.objection(key), self.missing(finding_id(self.extra))])
        self.replace()
        held = self.history()[key]
        self.assertEqual(held['finding'], before['finding'])
        self.assertIn('last_objection_in', held)
        self.assertNotEqual(held['open_evidence_sha256'], before['open_evidence_sha256'])
        self.assertEqual(held['open_evidence_sha256'], digest)
        self.reject_same_ledger(key, 'contradictory')
        with patch('ase.prompts.now', return_value='2025-01-01T10:00:00+00:00'):
            stale = prompts.capture(self.case.store, {'prompt': 'Disprove the issue.'})
        with self.assertRaisesRegex(ValueError, 'predates this review'):
            self.journal.dispose('lead', key, 'disprove', reason='Captured decision', user_message_ref=stale['id'],
                                 evidence=['guide.txt:1 Current guide.'])
        self.waive()
        self.assert_gate([P1, self.extra], disposed=1)

    def test_split_task_ordinary_waiver_cannot_suppress_changed_duplicates(self):
        for original, split in ((P2, False), (P1, False), (P1, True)):
            with self.subTest(original=original, split=split):
                key = self.start(original, split=split)
                self.source = self.task
                if original == P1:
                    self.project('lowered', [{**P2, 'same_finding_id': key}])
                self.waive()
                claim = {**P1, 'same_finding_id': key if original == P2 else ''}
                self.project('duplicate', [claim, claim, self.extra])
                self.replace()
                active = self.assert_gate([P1], disposed=1)
                self.assertNotIn(key, active)
                self.assertEqual((self.history()[key]['status'], self.history()[key]['finding']), ('OWNER_DISPOSED', P2))

    def test_split_task_recombined_recovery_needs_a_genuine_objection(self):
        other = {**P1, 'message': 'Unrelated ordinary finding.'}
        for past, dispute, expected in ((False, False, [other]), (True, False, [other, P1]),
                                        (True, True, [other, P1, P2, self.extra])):
            with self.subTest(past=past, dispute=dispute):
                key = self.start(P2 if past else None)
                if past:
                    self.project('raised', [{**P1, 'same_finding_id': key}])
                self.source = self.task
                self.project('ordinary', [other])
                bad = [self.missing(finding_id(other))]
                reports = [{**P2, 'same_finding_id': ''}, self.extra]
                if dispute:
                    self.project('disputed', reports, followup=bad + [self.objection(key)])
                else:
                    with self.assertRaisesRegex(ValueError, 'current packet'):
                        self.project('rejected', reports, followup=bad)
                self.replace()
                self.assert_gate(expected)

    def test_split_task_recombined_duplicate_keeps_distinct_report(self):
        self.start(P1)
        self.source = self.task
        self.project('duplicate', [P1, P1, self.extra])
        self.replace()
        self.assert_gate([P1, self.extra])

    def test_split_task_ordinary_duplicates_leave_unrelated_rows_untouched(self):
        def disprove(issue, label):
            self.project(label, followup=[{'id': finding_id(issue), 'outcome': 'DISPROVED',
                                           'source': 'app.py', 'evidence': 'Not reachable.'}])

        for stage, past, expected in ((None, False, [P2]), ('finish', False, [P2]), (None, True, [])):
            with self.subTest(stage=stage, past=past):
                if past:
                    self.start(P1)
                    self.source = self.task
                    disprove(P1, 'closed')
                    self.project('ordinary', [P2])
                    disprove(P2, 'resolved')
                else:
                    self.start(P2, split=False, stage=stage)
                saved = self.journal.journal('lead')
                claim = {**P1, 'same_finding_id': finding_id(P2)}
                with self.assertRaisesRegex(ValueError, 'more than once'):
                    self.project('duplicate', [claim, claim, self.extra])
                self.assertEqual(self.journal.journal('lead'), saved)
                self.replace()
                self.assert_gate(expected)


class ReviewJournalIntegrationTests(unittest.TestCase):
    def test_independent_followup_preserves_the_finding_across_approval_revisions(self):
        from ase.adapters.codex import CodexAdapter
        from ase.runner import Runner
        from ase.state import read_record
        from ase.store import Store
        from ase.tasks import TaskService
        from ase.workflow import WorkflowController
        from test_runner import FIXTURE
        from test_task_contract_v2 import contract

        directory = tempfile.TemporaryDirectory(prefix='ase-finding-journal-')
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        repo, trusted = base / 'repo', base / 'trusted'
        repo.mkdir()
        trusted.mkdir()
        guide = repo / 'guide.md'
        guide.write_text('The original operating guide.', encoding='utf-8')
        store = Store(repo, base / 'state')
        self.addCleanup(store.close)
        tasks = TaskService(store)
        spec = contract('journal')
        tasks.create(spec)

        def approve(ref):
            task = tasks.snapshot('journal')
            proposal = tasks.propose('journal', {'summary': 'Draft the guide', 'stage_ids': ['draft']},
                                     expected_revision=task['revision'])
            return tasks.approve('journal', proposal_hash=proposal['proposal_hash'],
                                 user_message_ref=ref, approved_stage_ids=['draft'])

        approve('test:fixture-owner-1')
        ac = {'criteria': [{'id': 'AC1', 'expected': spec['acceptance'][0]['expected'], 'status': 'PASS',
              'evidence': ['guide.md'], 'method': 'Fixture', 'limitations': [], 'missing_coverage': []}]}
        fixture = trusted / 'provider.py'
        fixture.write_text(FIXTURE.replace("sid = str(uuid.uuid4())",
            "sid = 'fixture-duplicate' if pathlib.Path('duplicate').exists() else str(uuid.uuid4())").replace("payload = {'verdict':'PASS'}",
            "payload = " + repr(ac) + "\nif '\"role\":\"review\"' in input_text: "
            "payload = json.loads(pathlib.Path('review.json').read_text())"), encoding='utf-8')
        controller = WorkflowController(store, runner=Runner({'executable': sys.executable,
            'executable_args': [str(fixture), 'success', 'codex'], 'protocol_only': True,
            'trusted_cwd': str(trusted)}, store.root / 'tasks/journal/sessions'))
        real_probe = CodexAdapter.probe

        def independent_fixture(adapter, *args, **kwargs):
            # Only a protocol seam. No independent model or semantic judgment runs here.
            return {**real_probe(adapter, *args, **kwargs), 'protocol_only': False}

        real_call = controller._call

        def review(payload, *, drift=None, run_checks=True):
            (trusted / 'review.json').write_text(json.dumps({'summary': 'Protocol fixture', **payload}))
            if run_checks:
                controller.check('journal', 'draft')

            def call_then_change(*args, **kwargs):
                captured = real_call(*args, **kwargs)
                if drift:
                    drift()
                return captured

            with patch.object(CodexAdapter, 'probe', new=independent_fixture), \
                    patch.object(controller, '_call', side_effect=call_then_change):
                return controller.verify('journal', 'draft')

        issue = {**P1, 'path': 'guide.md'}
        key = finding_id(issue)
        self.assertEqual(review({'findings': [issue]})['status'], 'REJECTED')
        task = tasks.snapshot('journal')
        tasks.revise('journal', {**spec, 'request': spec['request'] + ' Include the revised wording.'},
                     expected_revision=task['revision'])
        approve('test:fixture-owner-2')
        omitted = review({'findings': [], 'finding_followup': []})
        self.assertEqual(omitted['status'], 'BLOCKED', omitted)
        self.assertEqual(omitted['open_review_findings'], [key])
        self.assertIn('ase task check journal --stage draft', omitted['next_action'])
        self.assertIn('ase task verify journal --stage draft', omitted['next_action'])
        approval = read_record(store.db, 'approval', 'journal')
        guide.write_text('The clarified operating guide with the corrected workflow.', encoding='utf-8')
        fixed = {'id': key, 'outcome': 'FIXED', 'source': 'guide.md', 'evidence': 'The correct workflow is now present.'}
        stale = review({'findings': [], 'finding_followup': [fixed]},
                       drift=lambda: guide.write_text('Actual content changed during review.', encoding='utf-8'))
        self.assertIn(key, stale['open_review_findings'])
        self.assertEqual(review({'findings': [], 'finding_followup': []})['status'], 'BLOCKED')
        malformed = review({'summary': '   ', 'findings': [], 'finding_followup': [fixed]})
        self.assertIn(key, malformed['open_review_findings'])
        plan = tasks.execution_plan('journal')
        tasks.update_execution_plan('journal', {'checks': [*plan['checks'],
            {'id': 'extra', 'kind': 'artifact', 'path': 'guide.md', 'required': True}]},
            expected_revision=plan['revision'])
        old_checks = review({'findings': [], 'finding_followup': [fixed]}, run_checks=False)
        self.assertIn(key, old_checks['open_review_findings'])
        (trusted / 'duplicate').touch()
        new_issue = {**issue, 'message': 'This reply reused the acceptance session', 'same_finding_id': ''}
        self.assertEqual(review({'findings': [new_issue], 'finding_followup': []})['status'], 'REJECTED')
        (trusted / 'duplicate').unlink()
        self.assertEqual(review({'findings': [], 'finding_followup': []})['open_review_findings'], [key])
        guide.write_text('The clarified operating guide with the corrected workflow.', encoding='utf-8')
        self.assertEqual(review({'findings': [], 'finding_followup': [fixed]})['status'], 'APPROVED')
        self.assertEqual(review({'findings': []})['status'], 'APPROVED')
        self.assertEqual(read_record(store.db, 'approval', 'journal'), approval)
        self.assertEqual(Findings(store).list('journal')['journal'][0]['status'], 'RESOLVED')
        regression = {**issue, 'line': 12, 'same_finding_id': key}
        self.assertEqual(review({'findings': [regression]})['status'], 'REJECTED')
        journal = Findings(store).list('journal')['journal']
        self.assertEqual([(row['id'], row['status']) for row in journal], [(key, 'OPEN')])
        self.assertEqual(review({'findings': [], 'finding_followup': []})['status'], 'BLOCKED')
        objection = {'id': key, 'outcome': 'STILL_OPEN', 'source': 'guide.md', 'evidence': 'The issue remains.'}
        self.assertEqual(review({'findings': [], 'finding_followup': [objection]})['status'], 'BLOCKED')
        Findings(store).dispose('journal', key, 'disprove', evidence=['guide.md:1 the guide the finding names'],
                                reason='Explicit owner observation',
                                user_message_ref='test:owner-finding-decision', owner_quote='This is an invalid finding.')
        final = review({'findings': []})
        self.assertEqual(final['status'], 'APPROVED')
        self.assertEqual([(row['severity'], row['verified']) for row in final['disposed_findings']], [('P1', False)])
        self.assertEqual(Findings(store).list('journal')['journal'][0]['status'], 'OWNER_DISPOSED')


class SplitReviewTests(test_change_justification.GateFixture):
    def start_split(self, task):
        parts = [{'id': folder, 'resources': ['src/svc/' + folder]} for folder in test_review_packet.FOLDERS]
        self.approve(task, review_packet={'version': 1, 'changed_files': 'diff_context', 'context_lines': 5, 'parts': parts})
        markers = self.base / 'provider'
        markers.mkdir(exist_ok=True)
        return markers

    def review_split(self, task, reason=None):
        if reason:
            self.record_ledger(task, reason)
        self.verify_with(task, test_change_justification.CLOSING_PROVIDER, journal=True)
        return Findings(self.store).journal(task)

    def test_the_whole_review_closes_its_ledger_finding_at_a_part_file(self):
        markers = self.start_split('sp')
        (markers / 'p1-whole').write_text('', encoding='utf-8')
        opened, = self.review_split('sp', 'Renames the call the ticket names.')
        self.assertEqual((opened['status'], opened['part_id']), ('OPEN', None))
        (markers / 'p1-whole').unlink()
        (markers / 'duplicate-prior').touch()
        journal = Findings(self.store)
        disputed, = self.review_split('sp', 'Renames the call and identifies its first caller.')
        self.assertEqual(disputed['resolution']['source'], justification.EVIDENCE_FILE)
        self.assertEqual((disputed['status'], disputed['part_id'], disputed['finding']), ('OPEN', 'alpha', opened['finding']))
        receipt = read_record(self.store.db, 'verification_part', part_key('sp', None, 'alpha'))['payload']
        self.assertIn('same finding more than once', journal.projection_error('sp', None, receipt))
        with self.assertRaisesRegex(ValueError, 'Split review findings'):
            journal._disposition_target('sp', opened['id'])
        (markers / 'duplicate-prior').unlink()
        (markers / 'uncertain').touch()
        self.review_split('sp')
        self.assertIn(opened['id'], GateService(self.store).gate('sp')['open_review_findings'])
        (markers / 'uncertain').unlink()
        (markers / 'p1-part').write_text('', encoding='utf-8')
        repeated, = self.review_split('sp')
        self.assertEqual((repeated['id'], repeated['status'], repeated['part_id']), (opened['id'], 'OPEN', 'alpha'))
        whole = read_record(self.store.db, 'verification', 'sp:review')['payload']
        self.assertIn('requires changed records', Findings(self.store).projection_error('sp', None, whole))
        reopened, = self.review_split('sp', 'Renames the call at the first two callers.')
        self.assertEqual((reopened['id'], reopened['status']), (opened['id'], 'OPEN'))
        self.assertEqual(reopened['resolution']['source'], justification.EVIDENCE_FILE)
        self.assertIn(opened['id'], journal.for_review(self.tasks.snapshot('sp'), None))
        (markers / 'p1-part').unlink()
        (markers / 'still-open').write_text('', encoding='utf-8')
        disputed, = self.review_split('sp', 'Renames the call at three callers.')
        self.assertEqual((disputed['id'], disputed['status']), (opened['id'], 'OPEN'))
        self.assertNotEqual(disputed['open_evidence_sha256'], reopened['open_evidence_sha256'])
        (markers / 'still-open').unlink()
        closed, = self.review_split('sp', 'Renames the call the ticket names, at every caller the search lists.')
        self.assertEqual((closed['id'], closed['status']), (opened['id'], 'RESOLVED'))
        self.assertEqual(closed['resolution']['source'], justification.EVIDENCE_FILE)
        receipts = [read_record(self.store.db, 'verification', 'sp:review')['payload'],
                    read_record(self.store.db, 'verification_part', part_key('sp', None, 'alpha'))['payload']]
        self.assertEqual([journal.projection_error('sp', None, r) for r in receipts], [None, None])
        (markers / 'duplicate-prior').touch()
        recurrence, = self.review_split('sp')
        self.assertEqual((recurrence['status'], recurrence['resolution']), ('OPEN', closed['resolution']))
        self.assertEqual((recurrence['finding'], recurrence['part_id']), (closed['finding'], closed['part_id']))
        self.assertNotEqual(recurrence['last_objection_in'], closed.get('last_objection_in'))
        (markers / 'duplicate-prior').unlink()
        self.review_split('sp')
        self.assertIn(opened['id'], GateService(self.store).gate('sp')['open_review_findings'])

    def test_split_relocation_closes_only_against_fresh_evidence(self):
        markers = self.start_split('shift')
        def verify(reason):
            row, = self.review_split('shift', reason)
            return row
        (markers / 'p1-whole').touch()
        original = verify('Renames the first call.')
        (markers / 'p1-whole').unlink()
        (markers / 'uncertain').touch()
        (markers / 'p1-part').touch()
        repeated = verify('Renames the first and second calls.')
        self.assertNotEqual(repeated['open_evidence_sha256'], original['open_evidence_sha256'])
        (markers / 'uncertain').unlink()
        (markers / 'p1-part').unlink()
        self.assertEqual(verify('Renames the first and second calls.')['status'], 'OPEN')
        move = markers / 'relocate'
        move.write_text('shared.py', encoding='utf-8')
        away = verify('Updates all three calls.')
        self.assertEqual(away['finding']['path'], 'shared.py')
        further = verify('Adds details about the shared caller.')
        self.assertNotEqual(further['open_evidence_sha256'], away['open_evidence_sha256'])
        move.unlink()
        self.assertEqual(verify('Adds details about the shared caller.')['status'], 'OPEN')
        move.write_text(original['finding']['path'], encoding='utf-8')
        back = verify('Includes all three callers and their locations.')
        self.assertEqual(back['id'], original['id'])
        self.assertEqual(back['finding']['path'], original['finding']['path'])
        self.assertNotEqual(back['open_evidence_sha256'], further['open_evidence_sha256'])
        move.unlink()
        self.assertEqual(verify('Includes all three callers and their locations.')['status'], 'OPEN')
        (markers / 'still-open').touch()
        move.write_text('shared.py', encoding='utf-8')
        reason = 'The whole reviewer now names a different path.'
        held = {row['id']: row for row in self.review_split('shift', reason)}
        self.assertCountEqual([row['finding']['path'] for row in held.values()], ['shared.py', original['finding']['path']])
        self.assertIn('last_objection_in', held[original['id']])
        self.assertIn('open_part_source_sha256', held[original['id']])
        (markers / 'still-open').unlink()
        move.unlink()
        self.assertEqual({row['id'] for row in self.review_split('shift', reason) if row['status'] == 'OPEN'}, set(held))
        closed = self.review_split('shift', 'Includes every caller and the evidence of its new behavior.')
        self.assertEqual({row['id'] for row in closed if row['status'] == 'RESOLVED'}, set(held))

    def test_invalid_part_proof_never_closes_a_disputed_sibling_finding(self):
        from ase import prompts
        markers = self.start_split('mixed')
        for name in ('mixed', 'p1-whole'):
            (markers / name).touch()
        journal = Findings(self.store)
        opened = self.review_split('mixed', 'Renames the call the ticket names.')
        self.assertEqual(len(opened), 2)
        early = prompts.capture(self.store, {'prompt': 'The current caller is listed.'})['id']
        (markers / 'p1-whole').unlink()
        (markers / 'still-open').touch()
        self.review_split('mixed', 'Renames the call at all three callers.')
        receipt = read_record(self.store.db, 'verification_part', part_key('mixed', None, 'alpha'))['payload']
        self.assertIn('current packet', journal.projection_error('mixed', None, receipt))
        task = self.tasks.snapshot('mixed')
        expected = {row['id'] for row in opened}
        self.assertEqual({row['id'] for row in journal.journal('mixed') if row['status'] == 'OPEN'}, expected)
        self.assertEqual({row['id'] for row in journal.review_obligations(task, None, {})[0]}, expected)
        history = journal.for_review(task, None)
        self.assertEqual({key for key, row in history.items() if row['status'] == 'OPEN'}, expected)
        disputed = next(row for row in history.values() if 'last_objection_in' in row)
        self.assertEqual(disputed['resolution']['source'], justification.EVIDENCE_FILE)
        whole = read_record(self.store.db, 'verification', 'mixed:review')['payload']
        self.assertEqual(whole['bindings']['fingerprint'], receipt['bindings']['fingerprint'])
        self.assertEqual(disputed['open_snapshot_sha256'], hash_value({'fingerprint': whole['bindings']['fingerprint'],
                         'actions': whole['bindings']['verification_context_sha256']}))
        with self.assertRaisesRegex(ValueError, 'predates this review'):
            journal.dispose('mixed', disputed['id'], 'disprove', reason='The caller is included.',
                            user_message_ref=early, evidence=['src/svc/alpha/m000.py:11'])

        (markers / 'duplicate').touch()
        self.review_split('mixed', 'Renames every call and lists the three caller paths.')
        receipt = read_record(self.store.db, 'verification_part', part_key('mixed', None, 'alpha'))['payload']
        self.assertIn('same finding more than once', journal.projection_error('mixed', None, receipt))
        history = journal.for_review(task, None)
        self.assertEqual({key for key, row in history.items() if row['status'] == 'OPEN'}, expected)
        duplicate, = [row for row in journal.journal('mixed') if row['id'] not in expected]
        self.assertEqual((duplicate['finding']['message'], duplicate['part_id']), ('Unrelated duplicate.', 'alpha'))
        expected.add(duplicate['id'])
        self.assertEqual({row['id'] for row in journal.review_obligations(task, None, {})[0]}, expected)
        current = history[disputed['id']]
        self.assertNotEqual(current['last_objection_in'], disputed['last_objection_in'])
        self.assertNotEqual(current['resolution']['receipt_sha256'], disputed['resolution']['receipt_sha256'])

        (markers / 'duplicate').unlink()
        (markers / 'still-open').unlink()
        (markers / 'repeat-whole').touch()
        self.review_split('mixed')
        whole = read_record(self.store.db, 'verification', 'mixed:review')['payload']
        self.assertIn('current packet', journal.projection_error('mixed', None, whole))
        extra, = [row for row in journal.journal('mixed') if row['id'] not in expected]
        self.assertEqual((extra['finding']['message'], extra['status']), ('Additional caller is missing.', 'OPEN'))
        reported = journal.for_review(task, None)[disputed['id']]
        self.assertNotEqual(reported['last_reported_in'], current['last_reported_in'])
        fresh = prompts.capture(self.store, {'prompt': 'The current caller is listed after the objections.'})['id']
        decision = journal.dispose('mixed', disputed['id'], 'disprove', reason='The caller is included.',
                                   user_message_ref=fresh,
                                   evidence=['src/svc/alpha/m000.py:11'])
        self.assertEqual((decision['disposition'], decision['verified']), ('disprove', True))
        (markers / 'repeat-whole').unlink()
        (markers / 'mixed').unlink()
        (markers / 'standalone').touch()
        self.review_split('mixed')
        alone = read_record(self.store.db, 'verification', 'mixed:review')['payload']
        self.assertIn('current packet', journal.projection_error('mixed', None, alone))
        another, = [row for row in journal.journal('mixed') if row['finding']['message'] == 'Additional path is unsafe.']
        (markers / 'standalone').unlink()
        self.review_split('mixed', 'Lists the known calls and their individual checks.')
        clean = read_record(self.store.db, 'verification', 'mixed:review')['payload']
        self.assertIsNone(journal.projection_error('mixed', None, clean))
        verdict = GateService(self.store).gate('mixed')
        for issue in (extra, another, duplicate):
            self.assertEqual(journal.for_review(task, None, issue['part_id'])[issue['id']]['status'], 'OPEN')
            self.assertIn(issue['id'], verdict['open_review_findings'])
            self.assertTrue(any(issue['id'] in reason for reason in verdict['blocked_reasons']))

    def test_waiver_does_not_clear_duplicate_escalation_after_replacement(self):
        from ase import prompts
        markers = self.start_split('escalation')
        journal = Findings(self.store)
        task = self.tasks.snapshot('escalation')
        phase = markers / 'waiver'
        phase.write_text('open', encoding='utf-8')
        (markers / 'p1-whole').touch()
        self.review_split('escalation', 'Renames the first call.')
        (markers / 'p1-whole').unlink()
        phase.write_text('lower', encoding='utf-8')
        prior = {row['finding']['line']: row for row in self.review_split('escalation')}
        self.assertEqual({line: row['finding']['severity'] for line, row in prior.items()},
                         {11: 'P2', 12: 'P2', 13: 'P2'})
        self.assertEqual(prior[13]['id'], finding_id({**prior[13]['finding'], 'severity': 'P1'}))

        def waive(line):
            prompt = prompts.capture(self.store, {'prompt': f'Waive the P2 at line {line} only.'})
            journal.dispose('escalation', prior[line]['id'], 'waive', reason='Accepted minor issue',
                            user_message_ref=prompt['id'])

        waive(11)
        waive(13)
        phase.write_text('repeat', encoding='utf-8')
        self.review_split('escalation')
        waive(12)

        def latest():
            return read_record(self.store.db, 'verification', 'escalation:review')['payload']

        bad = latest()
        self.assertIn('same finding more than once', journal.projection_error('escalation', None, bad))
        phase.write_text('clean', encoding='utf-8')
        self.review_split('escalation')
        self.assertNotEqual(latest()['execution_id'], bad['execution_id'])
        self.assertIsNone(journal.projection_error('escalation', None, latest()))
        history = journal.for_review(task, None)
        for row in prior.values():
            self.assertEqual(history[row['id']]['status'], 'OWNER_DISPOSED')
        active = {key: item['finding'] for key, item in history.items() if item['status'] == 'OPEN'}
        self.assertCountEqual(active.values(), [{**row['finding'], 'severity': 'P1'} for row in prior.values()])
        self.assertCountEqual(active, GateService(self.store).gate('escalation')['open_review_findings'])
        phase.unlink()
        self.review_split('escalation', 'Renames the call and identifies its first caller.')
        closed = journal.for_review(task, None)
        for key in active:
            self.assertEqual(closed[key]['status'], 'RESOLVED')
        self.assertFalse(GateService(self.store).gate('escalation').get('open_review_findings'))


class GateDispositionTests(unittest.TestCase):
    def setUp(self):
        self.contract = {"profile": "document", "acceptance": [
            {"id": "AC1", "expected": "A confirmed result", "mandatory": True, "evidence_ids": ["manual"]}],
            "evidence": [{"id": "manual", "kind": "manual", "required": True}], "unknowns": []}
        self.current = {"contract_hash": hash_value(self.contract), "proposal_hash": "proposal", "plan_hash": "plan",
                        "fingerprint": "source", "check_hash": "check", "checks": self.contract["evidence"]}
        self.checks = {"kind": "checks", "fingerprint": "source", "contract_hash": self.current["contract_hash"],
                       "plan_hash": "plan", "results": [{"id": "manual", "kind": "manual", "confirmed": True,
                                                           "user_message_ref": "chat:user:manual-proof"}]}
        self.receipts = [self.checks, {"role": "ac", "execution_id": "a"}, {"role": "review", "execution_id": "r"}]

    def gate(self, findings, dispositions):
        def judgment(receipt, **kwargs):
            payload = ({"criteria": [{"id": "AC1", "expected": "A confirmed result", "status": "PASS",
                                       "evidence": ["manual"], "method": "compared", "limitations": [], "missing_coverage": []}]}
                       if receipt["role"] == "ac" else {"findings": findings, "summary": "reviewed"})
            return {"valid": True, "evidence_kind": "independent_cli",
                    "result": {"payload": payload, "session_id": receipt["role"] + "-session"}}
        with patch("ase.gates.verify_receipt", side_effect=judgment):
            return evaluate_gate(self.contract, {**self.current, "finding_dispositions": dispositions}, self.receipts, [])

    def test_disposed_findings_unblock_and_are_reported(self):
        disprove = {"disposition": "disprove", "user_message_ref": "prompt:5", "verified": True}
        waive = {"disposition": "waive", "user_message_ref": "chat:6"}
        self.assertEqual(self.gate([P1, P2], {})["status"], "REJECTED")
        result = self.gate([P1, P2], {finding_id(P1): disprove, finding_id(P2): waive})
        self.assertEqual(result["status"], "APPROVED", result)
        self.assertEqual({row["id"] for row in result["disposed_findings"]}, {finding_id(P1), finding_id(P2)})

    def test_disproof_needs_a_captured_prompt_or_the_owner_quote(self):
        bare = {"disposition": "disprove", "user_message_ref": "chat:x"}
        self.assertEqual(self.gate([P1], {finding_id(P1): bare})["status"], "REJECTED")
        quoted = {**bare, "verified": False, "owner_quote": "Это не баг, guard стоит в вызывающем коде"}
        result = self.gate([P1], {finding_id(P1): quoted})
        self.assertEqual(result["status"], "APPROVED", result)
        self.assertFalse(result["disposed_findings"][0]["verified"])

    def test_waiver_never_covers_p1_even_if_recorded(self):
        result = self.gate([P1], {finding_id(P1): {"disposition": "waive", "user_message_ref": "chat:7"}})
        self.assertEqual(result["status"], "REJECTED")
        self.assertNotIn("disposed_findings", result)

    def test_changed_finding_text_is_a_new_finding(self):
        changed = {**P1, "message": "Null dereference in a new branch"}
        result = self.gate([changed], {finding_id(P1): {"disposition": "disprove", "user_message_ref": "prompt:8", "verified": True}})
        self.assertEqual(result["status"], "REJECTED")


if __name__ == '__main__':
    unittest.main()
