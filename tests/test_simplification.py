import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ase.review import justification_sessions as sessions
from ase.review.complexity import DEFAULT_PATTERNS as COMPLEXITY_PATTERNS, KINDS, count
from ase.review.hunks import diff_hunks, patterns_from

FIXTURES = Path(__file__).with_name('fixtures') / 'simplification'


def variant(name):
    spec = importlib.util.spec_from_file_location('simplification_' + name, FIXTURES / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def upload_behaviour(module, failing=('B1',)):
    stored, notifications = [], []

    def store(name, kind):
        stored.append(name)
        if name in failing:
            raise OSError('storage refused ' + name)

    try:
        outcome = module.upload([('A1', 'a'), ('B1', 'b'), ('A2', 'a')], store, lambda done, failed: notifications.append(
            (list(done), list(failed))))
    except OSError as error:
        outcome = 'raised ' + type(error).__name__
    return {'stored': stored, 'notifications': notifications, 'result': outcome}


class Database:
    def __init__(self):
        self.grants = {'member': {'P', 'I1'}, 'project-only': {'P'}, 'outsider': set()}
        self.rows = {1: SimpleNamespace(project='P', item='I1', content='first item file'),
                     2: SimpleNamespace(project='P', item='I2', content='second item file')}

    def has_access(self, user, target):
        return target in self.grants[user]

    def attachment(self, attachment_id):
        return self.rows.get(attachment_id)


ATTACHMENT_CASES = {
    'download, own item': ('download', 'member', 1),
    'download, no project access': ('download', 'outsider', 1),
    'download, attachment of another item': ('download', 'member', 2),
    'preview, own item': ('preview', 'member', 1),
    'preview, project access but not the item': ('preview', 'project-only', 1),
    'preview, no project access': ('preview', 'outsider', 1),
    'preview, attachment of another item': ('preview', 'member', 2),
}


def attachment_behaviour(module):
    observed = {}
    for case, (handler, user, attachment_id) in ATTACHMENT_CASES.items():
        try:
            observed[case] = getattr(module, handler)(user, 'P', 'I1', attachment_id, Database())
        except (module.Forbidden, module.NotFound) as error:
            observed[case] = error.status
    return observed


class BehaviourTests(unittest.TestCase):
    def test_bulk_upload_simplification_keeps_order_and_one_notification(self):
        original = upload_behaviour(variant('upload_original'))
        self.assertEqual(original, {'stored': ['A1', 'B1', 'A2'], 'notifications': [(['A1', 'A2'], ['B1'])],
                                    'result': ['A1', 'A2']})
        self.assertEqual(upload_behaviour(variant('upload_simplified')), original)
        self.assertEqual(upload_behaviour(variant('upload_simplified'), failing=()),
                         upload_behaviour(variant('upload_original'), failing=()))
        self.assertLess(len((FIXTURES / 'upload_simplified.py').read_text().splitlines()),
                        len((FIXTURES / 'upload_original.py').read_text().splitlines()))

    def test_bulk_upload_shortcuts_lose_the_order_or_the_partial_failure(self):
        original = upload_behaviour(variant('upload_original'))
        grouped = upload_behaviour(variant('upload_grouped'))
        self.assertEqual(grouped['stored'], ['A1', 'A2', 'B1'])
        self.assertNotEqual(grouped, original)
        fail_fast = upload_behaviour(variant('upload_fail_fast'))
        self.assertEqual(fail_fast, {'stored': ['A1', 'B1'], 'notifications': [], 'result': 'raised OSError'})

    def test_attachment_lookup_is_shared_and_both_boundaries_and_responses_stay(self):
        original = attachment_behaviour(variant('attachments_original'))
        self.assertEqual(original, {'download, own item': 'first item file', 'download, no project access': 403,
                                    'download, attachment of another item': 404, 'preview, own item': 'first item file',
                                    'preview, project access but not the item': 404, 'preview, no project access': 404,
                                    'preview, attachment of another item': 404})
        self.assertEqual(attachment_behaviour(variant('attachments_simplified')), original)

    def test_merging_the_two_access_checks_loses_the_item_boundary_and_the_agreed_404(self):
        original = attachment_behaviour(variant('attachments_original'))
        merged = attachment_behaviour(variant('attachments_merged'))
        changed = {case: (original[case], merged[case]) for case in original if original[case] != merged[case]}
        self.assertEqual(changed, {
            'download, attachment of another item': (404, 'second item file'),
            'preview, project access but not the item': (404, 'first item file'),
            'preview, no project access': (404, 403),
            'preview, attachment of another item': (404, 'second item file')})


class NewThingsTests(unittest.TestCase):
    def functions(self, *files):
        patterns = patterns_from('')
        items, _ = count(diff_hunks(files, patterns), {**patterns, **COMPLEXITY_PATTERNS})
        return [(item['kind'], item['line']) for item in items if item['kind'] in ('functions', 'parameters')]

    def test_a_new_function_is_a_new_thing_and_a_moved_one_is_not(self):
        nights = 'def nights(start, end):\n    return (end - start).days\n'
        self.assertEqual(self.functions(('src/dates.py', 'A = 1\n', 'A = 1\n' + nights)), [('functions', 'def nights(start, end):')])
        self.assertEqual(self.functions(('src/dates.py', 'A = 1\n' + nights, 'A = 1\n'), ('src/time.py', 'B = 1\n', 'B = 1\n' + nights)), [])
        moved = self.functions(('src/dates.py', 'A = 1\n' + nights, 'A = 1\n'),
                               ('src/time.py', 'B = 1\n', 'B = 1\n' + nights.replace('end)', 'end, extra)')))
        self.assertEqual([kind for kind, _ in moved], ['parameters'])

    def test_nothing_in_tests_and_texts_is_counted(self):
        added = ('def nights(start):\n    if start:\n        return 1\nclass LateError(Exception):\n    is_open = True\n'
                 "@app.get('/nights')\n@Query('start')\nregister(nights)\n")
        patterns = patterns_from('')
        for path in ('src/dates.py', 'tests/test_dates.py', 'src/conftest.py', 'src/Shop.Tests/Helper.py', 'docs/guide.md'):
            with self.subTest(path=path):
                _, totals = count(diff_hunks([(path, 'A = 1\n', 'A = 1\n' + added)], patterns), patterns)
                self.assertEqual({kind for kind, total in totals.items() if total}, set(KINDS) if path == 'src/dates.py' else set())


class GateAndReviewTests(unittest.TestCase):
    def test_the_gate_asks_for_the_callers_of_every_rewritten_handler_useful_or_not(self):
        patterns = patterns_from('')
        before = (FIXTURES / 'attachments_original.py').read_text()
        for name in ('attachments_simplified', 'attachments_merged'):
            with self.subTest(variant=name):
                hunks = diff_hunks([('src/attachments.py', before, (FIXTURES / (name + '.py')).read_text())], patterns)
                self.assertEqual({unit for hunk in hunks for unit in hunk['changed_units']}, {'download', 'preview'})
                self.assertTrue(any(hunk['failure_lines'] for hunk in hunks))

    def run_complexity(self, payload, new_things=()):
        with patch.object(sessions, '_payload', return_value={'existing_alternatives': [], 'workarounds': [],
                                                              'pattern_gaps': [], 'rejected_simplifications': [],
                                                              **payload}):
            found, _ = sessions.complexity_gate({}, list(new_things))
            return found, sessions.rejected_simplifications({})

    def test_a_useful_simplification_is_a_finding_naming_place_change_and_proof(self):
        row = {'hunk_id': 'src/attachments.py#1', 'existing': 'src/attachments.py:9 one lookup for both handlers',
               'reason': 'tests/test_attachments.py:20 runs every access case before and after with the same results'}
        found, rejected = self.run_complexity({'existing_alternatives': [row]})
        self.assertEqual(len(found), 1)
        self.assertIn('src/attachments.py:9 one lookup for both handlers', found[0])
        self.assertIn('tests/test_attachments.py:20', found[0])
        self.assertEqual(rejected, [])

    def test_a_shortcut_that_loses_access_is_rejected_with_its_regression_and_blocks_nothing(self):
        row = {'hunk_id': 'src/attachments.py#1', 'simpler': 'one access check for download and preview',
               'regression': 'drop the item check, so preview at src/attachments.py:20 shows another item\'s file'}
        found, rejected = self.run_complexity({'rejected_simplifications': [row]})
        self.assertEqual(found, [])
        self.assertEqual(rejected, ['src/attachments.py#1: one access check for download and preview would drop the item '
                                    'check, so preview at src/attachments.py:20 shows another item\'s file'])

    def test_already_minimal_code_gets_no_invented_finding(self):
        self.assertEqual(self.run_complexity({}), ([], []))
        schema = sessions.schema({'type': 'object', 'properties': {}, 'required': []}, sessions.COMPLEXITY, ['a#1'], ['R1'])
        for name in ('existing_alternatives', 'workarounds', 'pattern_gaps', 'rejected_simplifications'):
            self.assertNotIn('minItems', schema['properties'][name], name)
        self.assertEqual(schema['properties']['rejected_simplifications']['items']['required'],
                         ['hunk_id', 'simpler', 'regression'])


if __name__ == '__main__':
    unittest.main()
