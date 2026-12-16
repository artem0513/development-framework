import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_lead_review as support
import test_review_packet
from ase import lead_inputs, lead_review, source_coverage
from ase.coordinator import CoordinatorEvents
from ase.discovery import discover_capabilities, record_discovery
from ase.gates import source_snapshot
from ase.lead_review import LeadReview
from ase.protocol import canonical, sha256
from ase.state import hash_value, read_record
from ase.store import Store
from ase.tasks import TaskService, record_baseline
from ase.workflow import WorkflowController


class LeadInventoryTests(unittest.TestCase):
    def software(self, count, checks=('ready',), guide_name='guide.txt', large_log=None):
        case = support.LeadReviewTests()
        temporary = tempfile.TemporaryDirectory(prefix='lead-inventory-')
        self.addCleanup(temporary.cleanup)
        case.base = Path(temporary.name).resolve()
        case.root = case.base / 'work'
        case.root.mkdir()
        git = test_review_packet.PacketFixture.run_git
        git(case.root, 'init', '-q', '-b', 'main')
        test_review_packet.PacketFixture.identity(case.root)
        guide = case.root / guide_name
        guide.write_text('before', encoding='utf-8')
        for index in range(count - 1):
            (case.root / f'item-{index}.txt').write_bytes(b'unchanged')
        git(case.root, 'add', '-A')
        git(case.root, 'commit', '-q', '-m', 'Initial inventory')
        case.home = case.base / 'state'
        case.store = Store(case.root, case.home)
        self.addCleanup(case.store.close)
        case.tasks = TaskService(case.store)
        case.tasks.create({'id': 'lead', 'schema_version': 2, 'profile': 'software', 'risk': 'LOW',
            'request': 'Change the guide', 'scope': {'resources': [guide_name], 'effects': ['file_write']},
            'lead_review': {**support.POLICY, 'additional_passes': 1},
            'acceptance': [{'id': 'RULE', 'expected': 'The guide contains the new text', 'evidence_ids': list(checks)}],
            'evidence': [{'id': check, 'kind': 'test', 'parser': 'unittest', 'argv': [sys.executable, '-B', '-c',
                "import unittest\nfrom pathlib import Path\nclass Guide(unittest.TestCase):\n"
                f"    def test_change(self):\n        self.assertEqual(Path({guide_name!r}).read_bytes(), b'after')\n"
                + (f"print('x' * {lead_inputs.MAX_SOURCE + 1})\n" if check == large_log else '')
                + "unittest.main()"]} for check in checks],
            'stages': [{'id': 'finish', 'acceptance_ids': ['RULE']}]})
        case.approve('Change one tracked file')
        record_baseline(case.store, 'lead', case.tasks.snapshot('lead')['contract'])
        CoordinatorEvents(case.store).bind('lead', {'backend': 'codex', 'host_id': 'local', 'thread_id': support.OWNER},
                                           user_message_ref='test:lead', expected_revision=0)
        guide.write_bytes(b'after')
        self.assertEqual(git(case.root, 'diff', '--name-only', 'HEAD'), guide_name)
        self.assertEqual(len(git(case.root, 'ls-files').splitlines()), count)
        case.controller = WorkflowController(case.store)
        case.controller.check('lead')
        case.service = LeadReview(case.store)
        case.turn = 0
        return case

    def test_one_change_keeps_the_complete_inventory_and_historical_proof(self):
        for count in (1000, 1001, 1749):
            with self.subTest(count=count):
                case = self.software(count)
                inputs = case.service.inputs
                with patch.object(inputs, '_inventory', wraps=inputs._inventory) as inventory, \
                        patch.object(inputs, '_checks', wraps=inputs._checks) as receipts:
                    prepared = case.prepare()
                self.assertEqual((inventory.call_count, receipts.call_count), (1, 1))
                base = prepared['handoff']['base']
                self.assertEqual(len(base['source_hashes']), count)
                root_contract = case.tasks.snapshot('lead')['contract']
                root_contract['scope']['resources'] = ['.']
                self.assertEqual(source_snapshot(case.store, root_contract, task_id='lead')['files'], base['source_hashes'])
                self.assertEqual(base['source_hashes'][f'item-{count - 2}.txt'], sha256(b'unchanged'))
                case.record(prepared)
                self.assertEqual(case.service.gate('lead')['status'], 'READY')
                reference = case.service.snapshot('lead')['payload']['passes'][0]
                capture = json.loads(Path(reference['path']).read_bytes())
                basis_path = Path(capture['ticket']['input_basis']['path'])
                self.assertEqual(json.loads(basis_path.read_bytes())['source_hashes'], base['source_hashes'])
                (case.root / 'guide.txt').write_bytes(b'later')
                history = LeadReview(case.store).inputs.load('lead', capture, reference['inputs'])
                self.assertEqual(history['_bodies']['guide.txt'], b'after')
                self.assertEqual(case.service.gate('lead')['status'], 'BLOCKED')
                basis_path.write_bytes(basis_path.read_bytes() + b' ')
                with self.assertRaisesRegex(ValueError, 'changed after commitment'):
                    case.service.inputs.load('lead', capture, reference['inputs'])

    def test_change_after_prepare_is_not_credited(self):
        case = self.software(1001)
        ticket = case.prepare()
        (case.root / 'item-999.txt').write_bytes(b'changed')
        case.record(ticket)
        saved = case.service.snapshot('lead')['payload']
        self.assertEqual(saved['passes'], [])
        self.assertTrue(saved['last_stale'])
        self.assertEqual(case.service.gate('lead')['status'], 'BLOCKED')

    def test_clean_project_installation_runs_the_complete_inventory_workflow(self):
        from scripts import install
        with tempfile.TemporaryDirectory(prefix='lead-installed-') as name:
            project = Path(name).resolve()
            test_review_packet.PacketFixture.run_git(project, 'init', '-q', '-b', 'main')
            install.apply_install(install.plan_install(['codex'], project, project_local=True))
            runtime = project / '.devframework' / 'autonomous-se' / 'runtime'
            suite = Path(__file__).resolve().parent
            for module in ('lead_review', 'lead_inputs', 'gates', 'source_coverage'):
                relative = Path('ase') / (module + '.py')
                self.assertEqual((runtime / relative).read_bytes(), (suite.parent / relative).read_bytes())
            command = """import pathlib, sys, unittest
sys.path[:0] = sys.argv[1:3]
import ase.lead_review, ase.lead_inputs, ase.gates, ase.source_coverage
for module in (ase.lead_review, ase.lead_inputs, ase.gates, ase.source_coverage):
    assert pathlib.Path(module.__file__).resolve().is_relative_to(pathlib.Path(sys.argv[1]))
from test_lead_inventory import LeadInventoryTests
case = LeadInventoryTests('test_one_change_keeps_the_complete_inventory_and_historical_proof')
result = unittest.TextTestRunner(verbosity=2).run(case)
sys.exit(not result.wasSuccessful() or bool(result.skipped))
"""
            result = subprocess.run([sys.executable, '-I', '-B', '-c', command, str(runtime), str(suite)],
                                    cwd=project, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            self.assertEqual(result.returncode, 0, result.stdout)

    def test_every_hash_and_path_is_validated_and_sizes_are_bounded(self):
        case = self.software(2)
        base = case.service._base('lead')
        inputs = case.service.inputs
        attempt = 'a' * 32
        digest = sha256(b'item')
        def inventory(count, width=0):
            hashes = {f'item-{index}' + 'x' * width: digest for index in range(count)}
            return {**base, 'source_hashes': hashes, 'source_paths': [*hashes, *base['check_sources'].values()]}

        bad = inventory(1001)
        bad['source_hashes']['item-1000'] = 'z' * 64
        with self.assertRaisesRegex(ValueError, 'Invalid historical input hash'):
            inputs.basis('lead', attempt, bad)
        unknown = inventory(1001)
        unknown['source_paths'].remove('item-1000')
        with self.assertRaisesRegex(ValueError, 'unknown source'):
            inputs.basis('lead', attempt, unknown)
        incomplete = inventory(1001)
        del incomplete['source_hashes']['item-1000']
        with self.assertRaisesRegex(ValueError, 'Incomplete prepared source inventory'):
            inputs.basis('lead', attempt, incomplete)
        with self.assertRaisesRegex(ValueError, '50001.*50000'):
            inputs.basis('lead', attempt, inventory(50001))
        large = inventory(5000, 160)
        checks = read_record(case.store.db, 'checks', 'lead')['payload']
        manifest = {'version': 1, **inputs._identity('lead', attempt, large),
                    'source_hashes': large['source_hashes'], 'checks': checks}
        with self.assertRaisesRegex(ValueError, rf'{len(canonical(manifest))} bytes.*{lead_inputs.MAX_MANIFEST} bytes'):
            inputs.basis('lead', attempt, large)
        self.assertFalse((inputs._directory('lead', attempt) / 'basis.json').exists())
        oversized = {**checks, 'extra': 'a' * lead_inputs.MAX_SOURCE}
        with patch.object(lead_inputs, 'read_record', return_value={'payload': oversized}):
            with self.assertRaisesRegex(ValueError, rf'{len(canonical(oversized))} bytes.*{lead_inputs.MAX_SOURCE} bytes'):
                inputs.basis('lead', attempt, {**base, 'check_hash': hash_value(oversized)})
        directory = inputs._directory('lead', attempt).parent
        with patch.object(case.service, '_base', return_value=inventory(4000, 120)), \
                patch.object(lead_review, '_capture_bytes', wraps=lead_review._capture_bytes) as encode:
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, 'Lead capture') as error:
                    case.prepare()
                measured = len(canonical(encode.call_args.args[0]))
                self.assertIn(f'{measured} bytes, maximum {lead_review.MAX_CAPTURE} bytes', str(error.exception))
        self.assertEqual(list(directory.glob('*/basis.json')), [])
        self.assertFalse((case.service.snapshot('lead')['payload'] or {}).get('inflight'))
        prepared = case.prepare()
        payload = case.payload(prepared)
        candidate = {'ticket': prepared['payload']['inflight'], 'result': payload}
        size = len(canonical(candidate))
        with patch.object(lead_review, 'MAX_CAPTURE', size - 1):
            with self.assertRaisesRegex(ValueError, rf'{size} bytes.*{size - 1} bytes'):
                case.record(prepared, payload)
        case.record(prepared, payload)
        self.assertEqual(case.service.gate('lead')['status'], 'READY')

    @patch('ase.lead_review.now', return_value='2025-01-01T00:00:00+00:00')
    def test_minimum_response_must_fit_before_any_attempt_is_sealed(self, timestamp):
        case = self.software(2, ('ready', 'z'))
        (case.root / 'a').write_bytes(b'x' * (source_coverage.PACKET_FILE_LIMIT + 1))
        case.controller.check('lead')
        with patch.object(lead_review, '_capture_bytes', wraps=lead_review._capture_bytes) as encode, \
                patch.object(lead_review, 'MAX_CAPTURE', 1), self.assertRaisesRegex(ValueError, 'Lead capture'):
            case.prepare()
        candidate = encode.call_args.args[0]
        ticket = candidate['ticket']
        case.service._validate(candidate['result'], ticket)
        self.assertEqual(ticket['base']['passing_check_ids'], ['ready', 'z'])
        sizes = {'empty': len(canonical({'ticket': ticket, 'result': {}})), 'required': len(canonical(candidate))}
        for name, source in [('unusable', 'a'), ('short', 'guide.txt')]:
            copy_with_source = copy.deepcopy(candidate)
            for row in copy_with_source['result']['assessment']['requirements']:
                proof = row['evidence'][0]
                self.assertEqual((proof['check_id'], proof['source']), ('z', ticket['base']['check_sources']['z']))
                proof['source'] = source
            if name == 'short':
                case.service._validate(copy_with_source['result'], ticket)
            sizes[name] = len(canonical(copy_with_source))
        failing = copy.deepcopy(candidate)
        for row in failing['result']['assessment']['requirements']:
            self.assertEqual(row['status'], 'PASS')
            row.update(status='FAIL', evidence=[])
        for row in failing['result']['assessment']['risks']:
            self.assertEqual(row['status'], 'NOT_APPLICABLE')
            row.update(status='GAP')
        case.service._validate(failing['result'], ticket)
        sizes['failing'] = len(canonical(failing))
        for low, high in [('empty', 'failing'), ('unusable', 'short')]:
            self.assertLess(sizes[low], sizes[high])
            self.assertLess(sizes[high], sizes['required'])
        for limit in (sizes['empty'], sizes['failing'], sizes['unusable'], sizes['short'] - 1):
            with patch.object(lead_review, 'MAX_CAPTURE', limit):
                with self.assertRaisesRegex(ValueError, rf"Lead capture.*{sizes['short']} bytes.*{limit} bytes"):
                    case.prepare()
        self.assertFalse((case.service.snapshot('lead')['payload'] or {}).get('inflight'))
        directory = case.service.inputs._directory('lead', 'a' * 32).parent
        self.assertEqual(list(directory.glob('*/basis.json')), [])
        with patch.object(lead_review, 'MAX_CAPTURE', sizes['short']):
            prepared = case.prepare()
            response = lead_review._minimum_result(prepared['payload']['inflight'], 'guide.txt')
            case.record(prepared, response)
        self.assertEqual(case.service.gate('lead')['status'], 'READY')

    def minimum_for_log(self, case, checks, selected):
        with patch.object(case.service.inputs, 'shortest_source', side_effect=AssertionError('ticket already too big')), \
                patch.object(lead_review, '_capture_bytes', wraps=lead_review._capture_bytes) as encode, \
                patch.object(lead_review, 'MAX_CAPTURE', 1):
            with self.assertRaisesRegex(ValueError, 'Lead capture'):
                case.prepare()
        candidate = encode.call_args.args[0]
        base = candidate['ticket']['base']
        self.assertEqual(base['passing_check_ids'], checks)
        for row in candidate['result']['assessment']['requirements']:
            proof = row['evidence'][0]
            self.assertEqual((proof['check_id'], proof['source']), (selected, base['check_sources'][selected]))
        size = len(canonical(candidate))
        with patch.object(lead_review, 'MAX_CAPTURE', size - 1):
            with self.assertRaisesRegex(ValueError, rf'Lead capture.*{size} bytes.*{size - 1} bytes'):
                case.prepare()
        self.assertFalse((case.service.snapshot('lead')['payload'] or {}).get('inflight'))
        return size

    @patch('ase.lead_review.now', return_value='2025-01-01T00:00:00+00:00')
    def test_minimum_uses_the_second_log_when_no_repository_path_is_shorter(self, timestamp):
        case = self.software(1, ('ready', 'z'), 'a-guide-with-a-long-source-file-name.txt')
        with patch.object(lead_review, 'MAX_CAPTURE', self.minimum_for_log(case, ['ready', 'z'], 'z')):
            prepared = case.prepare()
            case.record(prepared, lead_review._minimum_result(prepared['payload']['inflight']))
        self.assertEqual(case.service.gate('lead')['status'], 'READY')

    def test_minimum_skips_placeholder_paths_even_with_readable_content(self):
        case = self.software(1)
        digest = sha256(b'after')
        base = {'source_hashes': {'<x>': digest, 'guide.txt': digest}}
        with patch.object(lead_inputs, 'source_bytes', return_value=b'after') as read_source:
            self.assertEqual(case.service.inputs.shortest_source(base, 30), 'guide.txt')
            read_source.assert_called_once_with(case.store.repo, 'guide.txt')

    @patch('ase.lead_review.now', return_value='2025-01-01T00:00:00+00:00')
    def test_minimum_requires_an_archivable_check_log(self, timestamp):
        case = self.software(1, ('a', 'ready'), 'a-guide-with-a-long-source-file-name.txt', large_log='a')
        checks = read_record(case.store.db, 'checks', 'lead')['payload']
        logs = {row['id']: Path(row['log']).stat().st_size for row in checks['results']}
        self.assertGreater(logs['a'], lead_inputs.MAX_SOURCE)
        size = self.minimum_for_log(case, ['a', 'ready'], 'ready')
        with patch.object(lead_review, 'MAX_CAPTURE', size):
            prepared = case.prepare()
            filled = copy.deepcopy(prepared['handoff']['capture_template'])
            filled['origin']['turn_ref'] = 'x'
            assessment = filled['assessment']
            assessment['summary'] = 'x'
            for row in assessment['requirements']:
                row.update(status='PASS', reason='x')
                self.assertEqual(row['evidence'][0]['check_id'], 'ready')
                row['evidence'][0]['assertion'] = 'x'
            for row in assessment['risks']:
                row.update(status='NOT_APPLICABLE', reason='x', evidence=[])
            self.assertEqual(prepared['handoff']['usable_passing_check_ids'], ['ready'])
            case.record(prepared, filled)
        self.assertEqual(case.service.gate('lead')['status'], 'READY')

    def test_reference_checks_include_the_registered_inventory_suite(self):
        from ase.modules import test_files
        suite = Path(__file__).resolve()
        self.assertIn(suite, test_files('lead-review', root=suite.parent.parent))

    def test_record_reports_exact_cited_source_and_total_overflows(self):
        case = self.software(2)
        limit = source_coverage.PACKET_FILE_LIMIT
        (case.root / 'item-0.txt').write_bytes(b'a' * (limit + 37))
        case.controller.check('lead')
        prepared = case.prepare()
        response = case.payload(prepared)
        response['assessment']['requirements'][0]['evidence'][0]['source'] = 'item-0.txt'
        with self.assertRaisesRegex(ValueError, rf'{limit + 37} bytes.*{limit} bytes'):
            case.record(prepared, response)
        self.assertEqual(case.service.snapshot('lead')['payload']['passes'], [])

        case = self.software(2)
        prepared = case.prepare()
        checks = read_record(case.store.db, 'checks', 'lead')['payload']
        log = Path(checks['results'][0]['log']).read_bytes()
        total = sum(map(len, {b'after', canonical(checks), log}))
        with patch.object(lead_inputs, 'MAX_TOTAL', total - 1):
            with self.assertRaisesRegex(ValueError, rf'{total} bytes.*{total - 1} bytes'):
                case.record(prepared)
        self.assertEqual(case.service.snapshot('lead')['payload']['passes'], [])

    def test_reference_checks_and_delta_limits_stay_separate(self):
        case = self.software(2)
        ticket = case.prepare()
        base = ticket['handoff']['base']
        checks = read_record(case.store.db, 'checks', 'lead')['payload']
        inputs = case.service.inputs
        paths = [f'item-{i}' for i in range(1001)]
        capture = {'ticket': {'base': {**base, 'source_paths': [*base['source_paths'], *paths]}},
                   'result': case.payload(ticket)}
        capture['result']['assessment']['requirements'][0]['evidence'] = [
            {'source': path, 'check_id': 'ready'} for path in paths]
        with self.assertRaisesRegex(ValueError, 'references exceed.*1002.*1000'):
            inputs._required(capture, checks)
        too_many = {**checks, 'results': [{'id': path} for path in paths]}
        with self.assertRaisesRegex(ValueError, 'check receipts exceed.*1001.*1000'):
            inputs._checks({**base, 'check_hash': hash_value(too_many)}, too_many)
        source = {'path': 'guide.txt', 'content': 'after', 'sha256': sha256(b'after')}
        delta = {'encoding': 'line_delta_v1', 'base_packet_path': source['path'], 'base_sha256': source['sha256'],
                 'source_sha256': source['sha256'], 'edits': [{'start': 0, 'until': 0, 'content': ''}] * 1001}
        with self.assertRaisesRegex(ValueError, 'bounded line edits.*1001.*1000'):
            lead_inputs.restore_line_delta(delta, source, source['sha256'])

    def test_log_inclusion_counts_towards_the_source_limit(self):
        case = self.software(2)
        prepared = case.prepare()
        ticket = prepared['payload']['inflight']
        checks = read_record(case.store.db, 'checks', 'lead')['payload']
        paths = [f'ref-{i}.txt' for i in range(999)]
        ticket['base']['source_paths'].extend(paths)
        result = case.payload(prepared)
        assessment = result['assessment']
        proof = assessment['requirements'][0]['evidence'][0]
        for offset in range(0, len(paths), 100):
            assessment['findings'].append({'id': f'item-{offset}', 'requirement_id': assessment['requirements'][0]['id'],
                'priority': 'P3', 'description': 'Check recorded source',
                'evidence': [{**proof, 'source': path} for path in paths[offset:offset + 100]]})
        capture = {'ticket': ticket, 'result': result}
        case.service._validate(result, ticket)
        with self.assertRaisesRegex(ValueError, 'source inventory exceeds.*1001.*1000'):
            case.service.inputs._required(capture, checks)
        assessment['findings'][-1]['evidence'].pop()
        case.service._validate(result, ticket)
        sources, _, _ = case.service.inputs._required(capture, checks)
        self.assertEqual(len(sources), 1000)
        self.assertIn(ticket['base']['check_sources']['ready'], sources)

    def test_required_directory_keeps_its_own_enumeration_bound(self):
        case = self.software(2)
        folder = case.root / 'inputs'
        folder.mkdir()
        for index in range(1001):
            (folder / f'source-{index}').touch()
        discovery = discover_capabilities(case.store.project, scope={'resources': ['guide.txt'],
            'dependencies': [{'path': 'inputs', 'reason': 'Inspect all declared inputs', 'required': True}]},
            backend_config={})
        record_discovery(case.store, 'lead', discovery, expected_revision=0)
        with self.assertRaisesRegex(ValueError, 'Scoped source inventory.*1001.*1000'):
            source_snapshot(case.store, case.tasks.snapshot('lead')['contract'], task_id='lead')

    def test_scoped_repository_overflow_reports_observed_and_allowed_counts(self):
        case = self.software(3)
        contract = case.tasks.snapshot('lead')['contract']
        contract['scope']['resources'] = ['.']
        with patch.object(source_coverage, 'REPOSITORY_FILE_LIMIT', 2):
            with self.assertRaisesRegex(ValueError, 'Scoped source inventory exceeds limit.*3 files, maximum 2'):
                source_snapshot(case.store, contract, task_id='lead')
        from ase.inspection import safe_snapshot
        digest = sha256(b'item')
        extra = {f'other-{index}': digest for index in range(49998)}
        def expanded(*args, **kwargs):
            snapshot = safe_snapshot(*args, **kwargs)
            files = {**snapshot['files'], **extra}
            return {**snapshot, 'files': files, 'fingerprint': hash_value(files)}
        with patch('ase.inspection.safe_snapshot', side_effect=expanded):
            case = self.software(3)
            with self.assertRaisesRegex(ValueError, 'Scoped source inventory exceeds limit.*50001 files, maximum 50000'):
                source_snapshot(case.store, contract, task_id='lead')
            self.assertEqual(case.tasks.snapshot('lead')['contract']['scope']['resources'], ['guide.txt'])
            before = case.service.snapshot('lead')
            with self.assertRaisesRegex(ValueError, 'Prepared source inventory has 50001 files, maximum 50000'):
                case.prepare()
            self.assertEqual(case.service.snapshot('lead'), before)
            self.assertFalse(any(case.store.root.rglob('basis.json')))

    def test_required_directory_and_nested_git_subtrees_keep_their_existing_limits(self):
        case = self.software(2)
        git = test_review_packet.PacketFixture.run_git
        nested = case.root / 'clone'
        nested.mkdir()
        (case.root / '.gitignore').write_text('clone/\n', encoding='utf-8')
        (case.root / '.meta').write_text(json.dumps({'projects': {'clone': 'https://example.invalid/clone'}}), encoding='utf-8')
        git(nested, 'init', '-q', '-b', 'main')
        test_review_packet.PacketFixture.identity(nested)
        (nested / 'outside').write_bytes(b'outside')
        for repo in (nested, case.root):
            folder = repo / 'inputs'
            folder.mkdir()
            for index in range(1001):
                (folder / f'source-{index}').touch()
            git(repo, 'add', '-A')
            git(repo, 'commit', '-q', '-m', 'Add scoped inputs')
        contract = case.tasks.snapshot('lead')['contract']
        contract['stages'][0]['scope'] = contract['scope']
        expected = {f'clone/inputs/source-{index}' for index in range(1001)}
        for resource in ('clone', 'clone/inputs'):
            contract['scope']['resources'] = [resource]
            self.assertEqual(set(source_snapshot(case.store, contract)['files']), expected | {'clone/outside'})
        contract['scope']['resources'] = ['inputs']
        with self.assertRaisesRegex(ValueError, 'Scoped source inventory.*1001.*1000'):
            source_snapshot(case.store, contract)
        contract['scope']['resources'] = ['guide.txt']
        discovery = discover_capabilities(case.store.project, scope={'resources': ['guide.txt'],
            'dependencies': [{'path': 'clone/inputs', 'reason': 'Check nested inputs', 'required': True}]},
            backend_config={})
        record_discovery(case.store, 'lead', discovery, expected_revision=0)
        observed = source_snapshot(case.store, contract, task_id='lead')
        self.assertEqual(set(observed['dependency_paths']), expected)
        self.assertNotIn('clone/outside', observed['files'])
