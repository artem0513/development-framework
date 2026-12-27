"""Change justification: hunk detection, ledger gate, ablation and the session comparators.

The gate and ablation run for real on generic scenario fixtures. Blind justification and the
skeptical-lead pass are model sessions; here their results are scripted, so these tests prove
the comparison and blocking protocol, never review quality.
"""
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from ase.review import ablation, comments, justification, justification_sessions as sessions, tracing
from ase.review.complexity import DEFAULT_PATTERNS as COMPLEXITY_PATTERNS, count
from ase.review.hunks import CATEGORIES, DEFAULT_PATTERNS, diff_hunks, enum_types, load_patterns, project_enums, revert

PATTERNS = {**DEFAULT_PATTERNS, **COMPLEXITY_PATTERNS}
CASES = Path(__file__).with_name('fixtures') / 'change-justification-cases.json'
INTENT = {'problem': 'A member sees a raw error when saving a draft through the editor.',
          'pattern': 'save errors -> none found: the editor and its siblings',
          'requirements': [{'id': 'R1', 'text': 'Saving a draft shows a clear message.'}],
          'unchanged': list(CATEGORIES)}
APPROVAL = {'ref': 'chat:owner-reply', 'quote': 'Yes, members may open it.'}


def hunks_of(before, after, path='src/feature.py', patterns=None):
    return diff_hunks([(path, before, after)], patterns or DEFAULT_PATTERNS)


def problems(hunk, entry=None, entries=None, intent=INTENT):
    entries = dict(entries or {})
    if entry is not None:
        entries[hunk['id']] = {'hunk': hunk['id'], **entry}
    return justification.entry_problems(None, intent, entries, hunk)


IMPLEMENTS = {'reason': 'implements:R1', 'why': 'Shows the requested message.'}


class LedgerGateTests(unittest.TestCase):
    def assertBlocked(self, hunk, entry, needle):
        found = problems(hunk, entry)
        self.assertTrue(any(needle in item for item in found), found)

    def test_hunk_without_ledger_entry_is_blocked(self):
        hunk, = hunks_of('a = 1\n', 'a = 2\n')
        self.assertEqual(problems(hunk), ['no ledger entry'])

    def test_free_form_reason_and_motive_only_why_are_blocked(self):
        hunk, = hunks_of('a = 1\n', 'a = 2\n')
        self.assertBlocked(hunk, {'reason': 'cleanup', 'why': 'Tidier.'}, 'not "cleanup"')
        self.assertBlocked(hunk, {'reason': 'implements:R1', 'why': 'consistency'}, 'one concrete sentence')
        self.assertBlocked(hunk, {'reason': 'implements:R9', 'why': 'x y z.'}, 'unknown requirement R9')

    def test_chain_that_does_not_end_in_a_requirement_is_blocked(self):
        first, second = hunks_of('a = 1\n' + 'x\n' * 10 + 'b = 1\n', 'a = 2\n' + 'x\n' * 10 + 'b = 2\n')
        entries = {second['id']: {'hunk': second['id'], 'reason': 'while here', 'why': 'Same pattern.'}}
        found = problems(first, {'reason': 'required_by:' + second['id'], 'why': 'Needed by b.'}, entries)
        self.assertTrue(any('not "while here"' in item for item in found), found)
        found = problems(first, {'reason': 'required_by:src/feature.py#000000000000', 'why': 'Needed.'})
        self.assertTrue(any('has no ledger entry' in item for item in found), found)

    def test_chain_deeper_than_two_links_is_blocked_and_two_links_pass(self):
        ids = ['src/f.py#' + str(n) * 12 for n in range(1, 4)]
        entries = {ids[0]: {'hunk': ids[0], 'reason': 'required_by:' + ids[1], 'why': 'Needed.'},
                   ids[1]: {'hunk': ids[1], 'reason': 'required_by:' + ids[2], 'why': 'Needed.'},
                   ids[2]: {'hunk': ids[2], 'reason': 'implements:R1', 'why': 'Requested.'}}
        hunk, = hunks_of('a = 1\n', 'a = 2\n')
        self.assertEqual(problems(hunk, {'reason': 'required_by:' + ids[1], 'why': 'Needed.'}, entries), [])
        found = problems(hunk, {'reason': 'required_by:' + ids[0], 'why': 'Needed.'}, entries)
        self.assertTrue(any('deeper than 2' in item for item in found), found)

    def category_case(self, before, after, category, path='src/feature.py'):
        hunk = next(item for item in hunks_of(before, after, path) if category in item['categories'])
        self.assertBlocked(hunk, IMPLEMENTS, 'touches unchanged ' + category)
        self.assertEqual([item for item in problems(hunk, {**IMPLEMENTS, 'owner_approval': APPROVAL})
                          if 'touches unchanged' in item], [])
        return hunk

    def test_moved_check_without_approval_is_blocked(self):
        before = 'def save(user, name):\n    require_connection(user)\n    require_name(name)\n    return store(name)\n'
        after = 'def save(user, name):\n    require_name(name)\n    require_connection(user)\n    return store(name)\n'
        self.category_case(before, after, 'order')

    def test_authorization_or_role_change_without_approval_is_blocked(self):
        self.category_case('[Authorize(Roles = Roles.Manager)]\npublic class ReportsController {}\n',
                           '[Authorize(Roles = Roles.Manager + "," + Roles.Admin)]\npublic class ReportsController {}\n',
                           'access', 'src/Reports/ReportsController.cs')
        self.category_case('def can_open(user, project):\n    return is_manager(user, project)\n',
                           'def can_open(user, project):\n    return is_member(user, project)\n', 'access')

    def test_visibility_condition_change_without_approval_is_blocked(self):
        self.category_case('<p>{{ budget }}</p>\n', '<p *ngIf="showBudget">{{ budget }}</p>\n', 'visibility',
                           'src/app/settings.component.html')

    def test_new_parameter_or_signature_without_approval_is_blocked(self):
        self.category_case('def download(principal, document_id):\n    return open_document(document_id)\n',
                           'def download(principal, document_id, project_id):\n    return open_document(document_id)\n',
                           'signatures')
        self.category_case('public Task<IActionResult> Download(string documentId, CancellationToken ct)\n',
                           'public Task<IActionResult> Download(string documentId, [FromQuery] Guid projectId, CancellationToken ct)\n',
                           'signatures', 'src/Api/DocumentsController.cs')

    def test_new_exception_type_without_approval_is_blocked(self):
        self.category_case(None, 'class ConnectionUnavailableError(Exception):\n    pass\n', 'signatures',
                           'src/connection_errors.py')

    def test_edit_to_a_shared_file_without_approval_is_blocked(self):
        self.category_case('class ControllerBase:\n    pass\n', 'class ControllerBase:\n    limit = 10\n', 'shared_files',
                           'src/web/controller_base.py')

    def test_changed_message_or_status_without_approval_is_blocked(self):
        self.category_case('raise GuardError("Connection is missing")\n', 'raise GuardError("Ask an admin to connect it")\n',
                           'messages')

    def test_the_code_between_two_strings_is_no_message_and_a_message_beside_it_is(self):
        entry = '    return {"owner": clean(owner), "count": %s, "note": ""}\n'
        for before, after, expected in (
                (entry % 'len(rows)', entry % 'total(rows)', []),
                ("move('src', to_path(first), 'done')\n", "move('src', to_path(last), 'done')\n", []),
                ('fail("code", get(row), "Row is missing")\n', 'fail("code", get(row), "Row is gone")\n', ['messages']),
                ('fail("a\\"b", "Row is missing")\n', 'fail("a\\"b", "Row is gone")\n', ['messages']),
                ('Log(@"C:\\" + "Row is missing");\n', 'Log(@"C:\\" + "Row is gone");\n', ['messages']),
                ("Log('C:\\' + 'Row is missing')\n", "Log('C:\\' + 'Row is gone')\n", ['messages']),
                ('return"Row is missing"\n', 'return"Row is gone"\n', ['messages']),
                ('text = ", ".join(names) + " are missing"\n', 'text = ", ".join(names) + " are gone"\n', ['messages']),
                ('fail("", get(row), "Row is missing")\n', 'fail("", get(row), "Row is gone")\n', ['messages']),
                ('get("/rows/", clean(owner), "json")\n', 'get("/rows/", trim(owner), "json")\n', []),
                ('<b id="row">Row is missing</b> <i id="x">\n', '<b id="row">Row is gone</b> <i id="x">\n', ['messages']),
                ('<img src="a.png"/> Row is missing <a href="/x">\n', '<img src="a.png"/> Row is gone <a href="/x">\n', ['messages']),
                ('raise E("a\\"b", "{0} is missing", "c")\n', 'raise E("a\\"b", "{0} is gone", "c")\n', ['messages']),
                ('fail(`Row "${a}" is missing in "${b}"`)\n', 'fail(`Row "${a}" is gone in "${b}"`)\n', ['messages']),
                ("Don't say 'Row is missing'\n", "Do not say 'Row is missing'\n", ['messages'])):
            with self.subTest(after=after):
                self.assertEqual([hunk['categories'] for hunk in hunks_of(before, after)], [expected])
        changed, = hunks_of('raise GuardError("code", get(row), "x")\n', 'raise GuardError("code", find(row), "x")\n')
        self.assertEqual(len(changed['failure_lines']), 2)
        from ase.review.hunks import _without_messages
        self.assertEqual(_without_messages({'messages': ['z*', '"[^"]+"']}, 'f("a", b, "c")'), 'f("", b, "")')
        self.assertEqual(_without_messages({'messages': ['"\\s*:\\s*"[^"]+"']}, '"title": "Rows"'), '"title""')

    def test_requirement_that_names_a_category_approves_it_for_its_own_hunks(self):
        hunk, = hunks_of('raise GuardError("Connection is missing")\n', 'raise GuardError("Ask an admin to connect it")\n')
        intent = {**INTENT, 'requirements': [{'id': 'R1', 'text': 'Show the clear text.', 'changes': ['messages']}]}
        self.assertEqual(problems(hunk, IMPLEMENTS, intent=intent), [])

    def test_owner_approval_needs_a_captured_prompt_or_the_owners_words(self):
        hunk, = hunks_of('raise GuardError("Connection is missing")\n', 'raise GuardError("Ask an admin to connect it")\n')
        found = problems(hunk, {**IMPLEMENTS, 'owner_approval': {'ref': 'chat:1'}})
        self.assertTrue(any('owner_approval must be' in item for item in found), found)

    def test_fully_mapped_diff_passes(self):
        hunk, = hunks_of('total = price\n', 'total = price * quantity\n')
        self.assertEqual(hunk['categories'], [])
        self.assertEqual(problems(hunk, IMPLEMENTS), [])

    def test_hunk_ids_are_stable_across_line_shifts(self):
        hunk, = hunks_of('a\nb\nc\n', 'a\nB\nc\n')
        shifted, = hunks_of('x\ny\na\nb\nc\n', 'x\ny\na\nB\nc\n')
        self.assertEqual(hunk['id'], shifted['id'])

    def test_revert_undoes_only_the_named_hunks(self):
        before, after = 'a\nb\n' + 'x\n' * 10 + 'c\n', 'a\nB\n' + 'x\n' * 10 + 'C\n'
        first, second = hunks_of(before, after)
        self.assertEqual(revert('src/feature.py', before, after, {first['id']}), 'a\nb\n' + 'x\n' * 10 + 'C\n')
        self.assertEqual(revert('src/feature.py', before, after, {first['id'], second['id']}), before)


class ReviewFindingRegressionTests(unittest.TestCase):
    def test_required_by_an_invented_hunk_justifies_nothing(self):
        hunk, = hunks_of('a = 1\n', 'a = 2\n')
        invented = 'src/feature.py#000000000000'
        entries = {invented: {'hunk': invented, 'reason': 'implements:R1', 'why': 'Requested.'},
                   hunk['id']: {'hunk': hunk['id'], 'reason': 'required_by:' + invented, 'why': 'Needed.'}}

        class Store:
            pass
        with patch.object(justification, 'ledger', return_value={'version': 1, 'entries': list(entries.values())}):
            current = justification.current_entries(Store(), 'task', [hunk])
        self.assertEqual(set(current), {hunk['id']})
        found = justification.entry_problems(None, INTENT, current, hunk)
        self.assertTrue(any('not in the current diff' in item for item in found), found)

    def test_the_same_edit_twice_in_a_file_gets_two_ids_and_reverts_alone(self):
        before = 'def a():\n    pass\n' + 'x = 0\n' * 10 + 'def b():\n    pass\n'
        after = 'def a():\n    check()\n' + 'x = 0\n' * 10 + 'def b():\n    check()\n'
        first, second = hunks_of(before, after)
        self.assertNotEqual(first['id'], second['id'])
        self.assertTrue(second['id'].endswith('.2'))
        self.assertEqual(revert('src/feature.py', before, after, {second['id']}).count('check()'), 1)

    def test_binary_and_mode_only_changes_are_opaque_hunks_that_need_an_entry(self):
        from ase.review.hunks import opaque_hunk
        hunk = opaque_hunk('assets/logo.png', 'a' * 64, 'b' * 64, DEFAULT_PATTERNS)
        self.assertTrue(hunk['opaque'])
        self.assertEqual(problems(hunk), ['no ledger entry'])
        # Lines were not compared, so the hunk fails closed until the owner approves it.
        self.assertEqual(problems(hunk, IMPLEMENTS), ['a whole-file change not compared by line needs owner_approval'])
        self.assertEqual(problems(hunk, {**IMPLEMENTS, 'owner_approval': APPROVAL}), [])

    def test_blind_category_finding_needs_a_valid_approval_not_any_value(self):
        hunk, = hunks_of('a = 1\n', 'a = 2\n')
        payload = {'hunk_justifications': [{'hunk_id': hunk['id'], 'justification': 'R1', 'behaviour_changing': True,
                                            'categories': ['access'], 'reason': 'Opens the page to everyone.'}]}
        for approval, expected in (('x', 1), (APPROVAL, 0)):
            entries = {hunk['id']: {'hunk': hunk['id'], **IMPLEMENTS, 'owner_approval': approval}}
            with self.subTest(approval=approval), patch.object(sessions, '_payload', return_value=payload):
                self.assertEqual(len(sessions.blind_gate({'intent': INTENT}, entries, [hunk], {})), expected)

    def test_a_hunk_of_two_requirements_may_name_either_unless_one_allows_more(self):
        hunk, = hunks_of('a = 1\n', 'a = 2\n', 'tests/test_feature.py')
        entries = {hunk['id']: {'hunk': hunk['id'], 'reason': 'implements:R2', 'why': 'Tests both.'}}
        row = {'hunk_id': hunk['id'], 'justification': 'R1', 'behaviour_changing': False, 'categories': [], 'reason': 'r'}
        for second, expected in (({}, 0), ({'changes': ['access']}, 1)):
            intent = {**INTENT, 'requirements': [{'id': 'R1', 'text': 'One.'}, {'id': 'R2', 'text': 'Two.', **second}]}
            with self.subTest(second=second), patch.object(sessions, '_payload', return_value={'hunk_justifications': [row]}):
                found = sessions.blind_gate({'intent': intent}, entries, [hunk], {})
                self.assertEqual(len(found), expected, found)

    def test_indentation_change_is_not_formatting_only(self):
        hunk, = hunks_of('if a:\n    b()\nc()\n', 'if a:\n    b()\n    c()\n')
        self.assertFalse(hunk['formatting_only'])
        spacing, = hunks_of('x = f(a,b)\n', 'x = f(a, b)\n')
        self.assertFalse(spacing['formatting_only'])
        layout, = hunks_of('x = f(a,  b)\n', 'x = f(a, b)\n')
        self.assertTrue(layout['formatting_only'])

    def test_lead_answer_must_cite_the_questioned_hunks_own_requirement(self):
        hunk, = hunks_of('a = 1\n', 'a = 2\n')
        intent = {**INTENT, 'requirements': [{'id': 'R1', 'text': 'One.'}, {'id': 'R2', 'text': 'Two.'}]}
        entries = {hunk['id']: {'hunk': hunk['id'], 'reason': 'implements:R2', 'why': 'Requested.'}}
        questions = {'author_questions': [{'hunk_id': hunk['id'], 'question': 'Why?'}]}
        from ase.state import hash_value

        class Store:
            db = None
        for grounds, expected in (('R1', 1), ('R2', 0), ({'ref': 'chat:1', 'quote': 'Keep it.'}, 0)):
            answers = {'receipt_sha256': hash_value({'r': 1}), 'answers': [
                {'question': 1, 'answer': 'a', 'grounds': grounds, 'evidence': ['src/feature.py:1 sets the value']}]}
            with self.subTest(grounds=grounds), patch.object(sessions, '_payload', return_value=questions), \
                    patch.object(sessions, 'read_record', return_value={'payload': answers}):
                blocked, _ = sessions.author_gate(Store(), {'intent': intent}, 'task', {'r': 1}, entries)
                self.assertEqual(len(blocked), expected)

    def test_reorder_detection_can_be_limited_to_exact_moves(self):
        before = 'def save(user, name):\n    connection = require(user.connection)\n    require_name(name)\n    return store(name)\n'
        after = 'def save(user, name):\n    require_name(name)\n    connection = user.connection\n    return store(name)\n'
        self.assertIn('order', hunks_of(before, after)[0]['categories'])
        exact = {**DEFAULT_PATTERNS, 'similar_line_ratio': 1.0}
        self.assertNotIn('order', hunks_of(before, after, patterns=exact)[0]['categories'])


class ExtractAndRootTests(unittest.TestCase):
    def test_moving_lines_into_an_extracted_helper_is_not_a_reorder(self):
        before = ('def save(user, name):\n    require_connection(user)\n    require_name(name)\n'
                  '    return store(name)\n')
        after = ('def save(user, name):\n    check(user, name)\n    return store(name)\n\n\n'
                 'def check(user, name):\n    require_connection(user)\n    require_name(name)\n')
        hunk, = hunks_of(before, after)
        self.assertNotIn('order', hunk['categories'])
        across = 'def save(user, name):\n    require_name(name)\n    log(name)\n    require_connection(user)\n    return store(name)\n'
        moved, = hunks_of('def save(user, name):\n    require_connection(user)\n    log(name)\n    require_name(name)\n    return store(name)\n', across)
        self.assertIn('order', moved['categories'])

    def test_a_reorder_after_a_new_helper_is_still_detected(self):
        before = 'def f():\n    pass\n\n\nCONFIG = load()\nvalidate_config(CONFIG)\nstart_server(CONFIG)\n'
        after = ('def f():\n    pass\n\n\ndef g():\n    pass\n\n\nCONFIG = load()\nstart_server(CONFIG)\n'
                 'validate_config(CONFIG)\n')
        self.assertTrue(any('order' in hunk['categories'] for hunk in hunks_of(before, after)))

    def test_a_guard_moved_behind_a_side_effect_through_a_helper_is_a_reorder(self):
        before = 'def save(user, name):\n    require_connection(user)\n    write_audit(name)\n    return store(name)\n'
        after = ('def save(user, name):\n    write_audit(name)\n    check(user)\n    return store(name)\n\n\n'
                 'def check(user):\n    require_connection(user)\n')
        self.assertTrue(any('order' in hunk['categories'] for hunk in hunks_of(before, after)))

    def test_a_shared_helper_is_placed_at_the_call_in_the_function_it_came_from(self):
        before = ('def load(user):\n    require_connection(user)\n    return fetch(user)\n\n\n'
                  'def save(user, name):\n    require_connection(user)\n    write_audit(name)\n    return store(name)\n')
        after = ('def load(user):\n    check(user)\n    return fetch(user)\n\n\n'
                 'def save(user, name):\n    write_audit(name)\n    check(user)\n    return store(name)\n\n\n'
                 'def check(user):\n    require_connection(user)\n')
        self.assertTrue(any('order' in hunk['categories'] for hunk in hunks_of(before, after)))

    def test_the_body_belongs_to_a_function_whose_parameters_are_wrapped(self):
        before = 'def save(user, name):\n    require_connection(user)\n    require_name(name)\n    return store(name)\n'
        after = ('def save(user, name):\n    check(user, name)\n    return store(name)\n\n\n'
                 'def check(\n    user,\n    name,\n):\n    require_connection(user)\n    require_name(name)\n')
        self.assertFalse(any('order' in hunk['categories'] for hunk in hunks_of(before, after)))
        heading = 'def save(\n    user,\n    name,\n):\n'
        before = ('def load(user):\n    require_connection(user)\n    return fetch(user)\n\n\n'
                  + heading + '    require_connection(user)\n    write_audit(name)\n    return store(name)\n')
        after = ('def load(user):\n    check(user)\n    return fetch(user)\n\n\n'
                 + heading + '    write_audit(name)\n    check(user)\n    return store(name)\n\n\n'
                 'def check(user):\n    require_connection(user)\n')
        self.assertTrue(any('order' in hunk['categories'] for hunk in hunks_of(before, after)))

    def test_a_call_that_opens_a_brace_is_no_definition(self):
        for line, functions in (('    print(json.dumps({', 0), ('  useEffect(function () {', 0), ('  subscribe(value => {', 0),
                                ('  load(id: number): Observable<Row> {', 1), ('  async save(row) {', 1),
                                ('  render({ id, name }: Props) {', 1)):
            with self.subTest(line):
                hunk, = hunks_of('start\n', 'start\n' + line + '\n')
                self.assertEqual(count([hunk], PATTERNS)[1]['functions'], functions)

    def test_arrow_and_generic_functions_are_definitions_and_other_lines_are_not(self):
        from ase.review.hunks import _definitions
        for name, line in (
                ('formatDate', 'export const formatDate = (value: Date, withTime = false): string => {'),
                ('add', 'const add = (a: number, b: number) => a + b;'), ('double', 'const double = x => x * 2;'),
                ('save', 'const save = async (order: Order): Promise<void> => {'),
                ('identity', 'export const identity = <T,>(value: T): T => value;'),
                ('groupBy', 'export const groupBy = <T extends Record<string, unknown>>(rows: T[], key: keyof T) => {'),
                ('debounce', 'export const debounce = (run: () => void, wait = 300) => {'),
                ('onSelect', 'const onSelect: (row: Row) => void = (row) => {'),
                ('isOrder', 'export const isOrder = (value: unknown): value is Order => {'),
                ('Button', 'export const Button: React.FC<ButtonProps> = ({ label, onClick }) => {'),
                ('Card', 'export const Card = ({ title, body }: { title: string; body: ReactNode }): JSX.Element => ('),
                ('OrderTable', 'export const OrderTable = ({'), ('createOrder', 'const createOrder = async ('),
                ('mapOrder', 'export const mapOrder = ('),
                ('useDebounce', 'export function useDebounce<T>(value: T, delay = 300): T {'),
                ('memoize', 'export function memoize<T extends (...args: unknown[]) => unknown>(run: T): T {'),
                ('mapAll', '  private mapAll<T extends Row, R>(rows: T[], map: (row: T) => R): R[] {'),
                ('load', '  async load<T>(key: string): Promise<T> {'),
                ('GetAllAsync', '    public async Task<List<T>> GetAllAsync<T>(CancellationToken token) where T : class'),
                ('GetAsync', '    public Task<T> GetAsync<T>(string key)'), ('Get', '    public T Get<T>(int id) => Find<T>(id);'),
                ('SendAsync', '    public async Task<Result<TResponse>> SendAsync<TRequest, TResponse>('),
                (None, '  const save = async (order: Order): Promise<void> => {'),
                (None, '        var isOpen = (Order order) => order.Open;'), (None, 'const x = (a + b) * 2;'), (None, 'const rows = (await load()).map(r => r.id);'),
                (None, 'const content = ('), (None, 'const isMore = (count(a) >= limit);'), (None, 'const ok = (a < b) && (c > d);'),
                (None, 'const label = (kind === 1) ? first : (row) => row.id;'), (None, 'const text = (row.name);'),
                (None, 'const names = rows.filter(row => row.open).map((row) => row.name);'),
                (None, 'const onSave = useCallback(async (row: Row) => {'), (None, 'const ready = (async () => {'),
                (None, 'const store = create<State>()((set) => ({'), (None, 'const first = (rows as Row[])[0];'),
                (None, '  this.http.get<Row[]>(url).subscribe((rows) => {'), (None, '  return this.http.get<T>(url);'),
                (None, '  if (a < b && c > (d)) {'), (None, '  public onChange: (value: string) => void;'),
                (None, '      <Button onClick={() => save(row)}>'), (None, '      {rows.map((row) => ('),
                (None, 'type Handler<T> = (event: T) => void;'), (None, '        var id = (int)value;'),
                (None, '        var rows = (from order in orders where order.Open select order).Select(o => o.Id);'),
                (None, '        var label = (state, kind) switch'), (None, '        services.AddScoped<IOrders, Orders>();'),
                (None, '    public DbSet<Order> Orders => Set<Order>();'), (None, '        return await _orders.GetAsync<Order>(id);'),
                (None, '    private readonly Dictionary<string, Func<int>> _map = new Dictionary<string, Func<int>>();'),
                (None, 'key = lambda row: (row.a, row.b)'), (None, 'rows = [row for row in rows if row.size > (limit)]'),
                (None, 'SELECT o.Id FROM Orders o WHERE o.Total > (SELECT AVG(Total) FROM Orders)'), (None, 'CREATE TABLE Orders (')):
            with self.subTest(line):
                self.assertEqual(list(_definitions(PATTERNS['definitions'], [line])), [name] if name else [])
        started = time.perf_counter()
        _definitions(PATTERNS['definitions'], [head + part * (20000 // len(part)) for part in (
            'a<', '<a', 'a<b>', 'a<=>', '(a', '(a)', '=>', 'a b ', ' ') for head in (
            'public ', 'public Task<', 'function a<', 'a<', 'const a = ', 'const a = (', 'const a: ', 'const a = async <')])
        self.assertLess(time.perf_counter() - started, 5)

    def test_a_changed_arrow_or_generic_function_is_a_changed_signature_with_callers(self):
        body = '  return value.toISOString()%s;\n'
        for head, end in (('export const formatDate = (value: Date%s): string => {\n', '};\n'),
                          ('export function formatDate<T extends Date>(value: T%s): string {\n', '}\n'),
                          ('export function formatDate(value: Date%s): string {\n', '}\n')):
            before = head % '' + body % '' + end
            for after, categories in ((head % ', withTime = false' + body % '' + end, ['signatures']),
                                      (head % '' + body % '.slice(0, 10)' + end, [])):
                with self.subTest(after):
                    hunk, = hunks_of(before, after, 'web/date.ts')
                    self.assertEqual((hunk['changed_units'], hunk['categories']), (['formatDate'], categories))
        before = 'const close = (save: () => void) => setOpen(false);\n'
        for after, categories in ((before.replace('false', 'null'), []),
                                  (before.replace(') => set', ', row = 1) => set'), ['signatures'])):
            with self.subTest(after):
                hunk, = hunks_of(before, after, 'web/dialog.ts')
                self.assertEqual((hunk['changed_units'], hunk['categories']), (['close'], categories))
        own = {**PATTERNS, 'definitions': [r'^\s*sub\s+(\w+)']}
        self.assertEqual(hunks_of('sub total(a)\n', 'sub total(a, b)\n', 'src/total.bas', own)[0]['categories'], ['signatures'])

    def test_a_local_arrow_function_belongs_to_the_function_around_it(self):
        price = ('export function priceText(order: Order): string {\n  const round = (value: number) => {\n'
                 '    return Math.floor(value * 100) / 100;\n  };\n  return round(order.total).toFixed(2);\n}\n')
        sort = ('export function sortOrders(rows: Order[]): Order[] {\n  const byDate = (a: Order, b: Order) => a.created - b.created;\n'
                '  return [...rows].sort(byDate);\n}\n')
        total = ('    public decimal Sum(IEnumerable<Order> orders)\n    {\n        var price = (Order o) => o.Net;\n'
                 '        return orders.Sum(price);\n    }\n')
        card = ('export function OrderCard({ order }: Props) {\n  const handleSave = () => {\n    save(order);\n  };\n'
                '  return <Button onClick={handleSave}>Save</Button>;\n}\n')
        steps = '  checkStock(order.lines);\n  storeOrder(order.id, order);\n  sendReceipt(order.customer);\n'
        guarded = 'export function saveOrder(order: Order) {\n%s}\n'
        for path, before, after, unit, categories in (
                ('web/price.ts', price, price.replace('floor', 'round'), 'priceText', []),
                ('web/sort.ts', sort, sort.replace('a.created - b.created', 'b.created - a.created'), 'sortOrders', []),
                ('src/Totals.cs', total, total.replace('o.Net', 'o.Net * o.Rate'), 'Sum', []),
                ('web/save.ts', guarded % ('  checkAccess(order.owner);\n' + steps),
                 guarded % (steps + '  const guard = () => {\n    checkAccess(order.owner);\n  };\n  queueMicrotask(guard);\n'),
                 'saveOrder', ['order']),
                ('web/OrderCard.tsx', card, card.replace('= () =>', '= async () =>'), 'OrderCard', []),
                ('web/OrderCard.tsx', card, card.replace('= () =>', '= (event: MouseEvent) =>'), 'OrderCard', [])):
            with self.subTest(after):
                hunk, = hunks_of(before, after, path)
                self.assertEqual((hunk['changed_units'], hunk['categories']), ([unit], categories))

    def test_a_helper_of_a_test_and_a_handler_of_a_vue_component_are_no_public_signature(self):
        handler = '<script setup>\nconst handleSave = () => {\n  save(props.order);\n};\n</script>\n'
        for local, source, before, after in (
                ('web/card.spec.tsx', 'web/card.tsx', 'const make = (props = {}) => render(<Card {...props} />);\n',
                 'const make = (props = {}, user = null) => render(<Card {...props} />);\n'),
                ('tests/test_card.py', 'src/card.py', 'def make(props):\n    return Card(props)\n',
                 'def make(props, user=None):\n    return Card(props)\n'),
                ('web/OrderCard.vue', 'web/order.ts', handler, handler.replace('= () =>', '= async () =>')),
                ('web/OrderCard.vue', 'web/order.ts', handler, handler.replace('= () =>', '= (event) =>'))):
            for path, categories in ((local, []), (source, ['signatures'])):
                with self.subTest(path):
                    self.assertEqual(hunks_of(before, after, path)[0]['categories'], categories)

    def test_an_allman_style_extracted_helper_is_not_a_reorder(self):
        before = ('    public void Save(User user)\n    {\n        RequireConnection(user);\n        RequireName(user);\n'
                  '        Store(user);\n    }\n')
        after = ('    public void Save(User user)\n    {\n        Check(user);\n        Store(user);\n    }\n\n'
                 '    private void Check(User user)\n    {\n        RequireConnection(user);\n        RequireName(user);\n    }\n')
        self.assertFalse(any('order' in hunk['categories'] for hunk in hunks_of(before, after, 'src/Saver.cs')))

    @unittest.skipUnless(shutil.which('git'), 'git required')
    def test_an_unneeded_chain_root_is_ablated_alone(self):
        case = json.loads(json.dumps(scenario('text-ticket-minimal')))
        controller = case['files']['src/web/folders_controller.py']
        case['changes']['src/web/folders_controller.py'] = controller.replace(
            '        return self.handle(', '        user = dict(user)\n        return self.handle(')
        case['ledger'] = [{'path': 'src/web/folders_controller.py', 'reason': 'implements:R1', 'why': 'Copies the user.'},
                          {'path': 'src/folders.py', 'reason': 'required_by:src/web/folders_controller.py', 'why': 'The text.'},
                          {'path': 'test_artifact.py', 'reason': 'required_by:src/folders.py', 'why': 'Proves it.'}]
        case['blind_script']['src/web/folders_controller.py'] = 'cannot justify'
        record = Replay(case).ablate()
        root = next(group for group in record['groups'] if group['reverted'] == group['root'] and len(group['hunks']) == 1)
        self.assertTrue(root['reverted'].startswith('src/web/folders_controller.py'))
        self.assertEqual(root['status'], 'UNNECESSARY', record)


class IntentAndConfigTests(unittest.TestCase):
    def test_intent_requires_defaults_and_a_one_line_problem(self):
        justification.validate_intent(INTENT)
        justification.validate_intent({**INTENT, 'pattern': 'message -> raised by the guard: src/guards.py:5'})
        for broken, needle in (({**INTENT, 'confirmed_by': {}}, 'problem, pattern, requirements, unchanged and trace'),
                               ({**INTENT, 'unchanged': ['access']}, 'default categories'),
                               ({**INTENT, 'problem': 'two\nlines'}, 'one line'),
                               ({**INTENT, 'pattern': 'limit ->\noptions class'}, 'intent.pattern is one line'),
                               ({**INTENT, 'pattern': 'x' * (justification.MAX_PATTERN_CHARACTERS + 1)}, 'bounded'),
                               ({**INTENT, 'pattern': ''}, 'bounded'),
                               ({**INTENT, 'requirements': [{'id': 'X1', 'text': 't'}]}, 'R1..Rn'),
                               ({**INTENT, 'requirements': [{'id': 'R1', 'text': 't', 'changes': ['colours']}]}, 'changes')):
            with self.subTest(needle=needle), self.assertRaisesRegex(ValueError, needle):
                justification.validate_intent(broken)

    def test_project_config_replaces_a_pattern_list_and_rejects_unknown_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / '.devframework' / 'config.toml'
            config.parent.mkdir()
            config.write_text("[change_justification]\nshared_files = ['*/Core/*']\n", encoding='utf-8')
            patterns = load_patterns(folder)
            self.assertEqual(patterns['shared_files'], ['*/Core/*'])
            self.assertEqual(patterns['access'], DEFAULT_PATTERNS['access'])
            self.assertIn('shared_files', hunks_of('a = 1\n', 'a = 2\n', 'src/Core/Base.cs', patterns)[0]['categories'])
            self.assertNotIn('shared_files', hunks_of('class ControllerBase: pass\n', 'class ControllerBase: x = 1\n',
                                                      'src/web/controller_base.py', patterns)[0]['categories'])
            config.write_text("[change_justification]\nskip = ['*']\n", encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'must be one of'):
                load_patterns(folder)
            # Helper files are globs, not regular expressions; the defensive and contract lists are expressions.
            config.write_text("[change_justification]\nhelper_files = ['*/[Kk]it/*']\ndefensive = ['\\bguard\\(']\n"
                              "failure_contract = ['\\bfail\\(']\n", encoding='utf-8')
            patterns = load_patterns(folder)
            self.assertEqual((patterns['helper_files'], patterns['defensive'], patterns['failure_contract']),
                             (['*/[Kk]it/*'], [r'\bguard\('], [r'\bfail\(']))
            config.write_text("[change_justification]\ndefensive = ['(']\n", encoding='utf-8')
            with self.assertRaisesRegex(ValueError, r'change_justification\.defensive holds an invalid expression \('):
                load_patterns(folder)
            config.write_text("[change_justification]\ndefinitions = ['^fun \\w+']\n", encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'definitions needs a group for the name'):
                load_patterns(folder)

    def test_the_printed_examples_are_accepted_as_written(self):
        from ase.review.justification_sessions import ANSWERS_EXAMPLE
        from ase.review.tracing import cites
        from ase.tasks import PROPOSAL_EXAMPLE, PROPOSAL_FIELDS
        justification.validate_ledger(json.loads(justification.LEDGER_EXAMPLE))
        answer, = json.loads(ANSWERS_EXAMPLE)['answers']
        self.assertEqual(set(answer), {'question', 'answer', 'grounds', 'evidence'})
        self.assertTrue(all(cites(item) for item in answer['evidence']))
        self.assertLessEqual(set(json.loads(PROPOSAL_EXAMPLE)), set(PROPOSAL_FIELDS))

    def test_ledger_structure_is_validated(self):
        justification.validate_ledger({'version': 1, 'entries': [{'hunk': 'a#1', 'reason': 'implements:R1', 'why': 'w'}]})
        with self.assertRaises(ValueError):
            justification.validate_ledger({'version': 1, 'entries': [{'hunk': 'a#1', 'reason': 'implements:R1'}]})


def scenario(case_id):
    return next(case for case in json.loads(CASES.read_text(encoding='utf-8'))['cases'] if case['id'] == case_id)


def scenario_hunks(case, changes=None):
    changes = case['changes'] if changes is None else changes
    files = [(path, content, changes.get(path, content)) for path, content in case['files'].items()]
    files += [(path, None, content) for path, content in changes.items() if path not in case['files']]
    changed = [(path, before, after) for path, before, after in files if before != after]
    # The gate reads the project's other files for its enum definitions; the fixture's files are that project.
    project = [after for _, _, after in files]
    return (diff_hunks(changed, PATTERNS, lambda names: enum_types(project, PATTERNS) & names),
            {path: (before, after) for path, before, after in changed})


def by_path(hunks):
    found = {}
    for hunk in hunks:
        found.setdefault(hunk['path'], []).append(hunk)
    return found


def scenario_ledger(case, hunks):
    """The fixture states the implementer's claims per file (or per n-th hunk of a file); expand them to hunk ids."""
    paths, entries = by_path(hunks), {}
    for claim in case['ledger']:
        reason = claim['reason']
        if reason.startswith('required_by:'):
            reason = 'required_by:' + paths[reason.split(':', 1)[1]][0]['id']
        targets = paths.get(claim['path'], [])
        if 'hunk' in claim:
            targets = targets[claim['hunk']:claim['hunk'] + 1]
        for hunk in targets:
            entries[hunk['id']] = {'hunk': hunk['id'], 'reason': reason, 'why': claim['why'],
                                   **{key: claim[key] for key in ('owner_approval', 'search', 'callers') if key in claim}}
    return entries


def blind_payload(case, hunks):
    rows = []
    for path, members in by_path(hunks).items():
        script = case['blind_script'][path]
        verdicts = script if isinstance(script, list) else [script] * len(members)
        for hunk, verdict in zip(members, verdicts):
            refactor = isinstance(verdict, list)
            rows.append({'hunk_id': hunk['id'], 'justification': 'refactor' if refactor else verdict,
                         'behaviour_changing': not refactor and bool(hunk['categories']), 'categories': hunk['categories'],
                         'reason': 'scripted'})
    return {'hunk_justifications': rows}


def complexity_payload(case, hunks, new_things):
    script, first = case['complexity_script'], {}
    for hunk in hunks:
        first.setdefault(hunk['path'], hunk['id'])
    alternatives = [(thing['hunk'], script['existing'][thing['kind']]) for thing in new_things
                    if thing['kind'] in script['existing']] + [(first[path], text) for path, text in script['alternatives'].items()]
    return {'existing_alternatives': [{'hunk_id': hunk, 'existing': text, 'reason': 'scripted'} for hunk, text in alternatives],
            'workarounds': [{'hunk_id': first[path], 'kind': kind, 'reason': 'scripted'}
                            for path, kind in script['workarounds'].items()]}


class Replay:
    """One incident under the new policy: gate, blind reader, ablation and complexity, as the runtime runs them."""

    def __init__(self, case):
        self.case = case
        self.hunks, self.files = scenario_hunks(case)
        self.entries = scenario_ledger(case, self.hunks)
        self.blocked, self.blocked_paths, self.categories = {}, set(), {}
        for hunk in self.hunks:
            self.categories.setdefault(hunk['path'], set()).update(hunk['categories'])
            found = justification.entry_problems(None, case['intent'], self.entries, hunk, self.hunks)
            if found:
                self.blocked_paths.add(hunk['path'])
                self.blocked.setdefault(hunk['path'], set()).update(
                    name for name in hunk['categories'] if any(re.search(r'\b' + name + r'\b', item) for item in found))
        self.blocked = {path: sorted(names) for path, names in self.blocked.items() if names}
        with patch.object(sessions, '_payload', return_value=blind_payload(case, self.hunks)):
            self.blind = sessions.blind_gate({'intent': case['intent']}, self.entries, self.hunks, {'scripted': True})
        self.new_things, self.totals = count(self.hunks, PATTERNS)
        with patch.object(sessions, '_payload', return_value=complexity_payload(case, self.hunks, self.new_things)):
            self.complexity, _ = sessions.complexity_gate({'scripted': True}, self.new_things)

    def places(self):
        return sorted({item.split(' hunk ', 1)[1].split('#', 1)[0] for item in self.blind})

    def ablate(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder)
            for path, content in {**self.case['files'], **self.case['changes']}.items():
                (repo / path).parent.mkdir(parents=True, exist_ok=True)
                (repo / path).write_text(content, encoding='utf-8', newline='')
            subprocess.run(['git', 'init', '--quiet', str(repo)], check=True, capture_output=True)
            argv = [sys.executable if part == 'PYTHON' else part for part in self.case['test_command']]
            return ablation.run(repo, repo, [{'id': 'unit', 'kind': 'test', 'argv': argv, 'timeout': 60}],
                                self.hunks, self.files, self.entries)


INCIDENTS = ('server-concern-ui-threading', 'text-ticket-new-mechanism', 'can-edit-with-widened-access', 'foreign-endpoint-role',
             'unrequested-small-refactor', 'refactor-that-reorders-checks', 'text-ticket-minimal')


@unittest.skipUnless(shutil.which('git'), 'git required')
class IncidentReplayTests(unittest.TestCase):
    def test_every_incident_gets_its_expected_gate_blind_and_complexity_outcome(self):
        for case_id in INCIDENTS:
            with self.subTest(case=case_id):
                case = scenario(case_id)
                justification.validate_intent(case['intent'])
                replay = Replay(case)
                self.assertEqual(replay.blocked, case['expected']['gate_blocked'])
                if 'gate_blocked_paths' in case['expected']:
                    self.assertEqual(sorted(replay.blocked_paths), case['expected']['gate_blocked_paths'])
                for path, names in case['expected'].get('categories', {}).items():
                    self.assertTrue(set(names) <= replay.categories[path], replay.categories)
                self.assertEqual(replay.places(), case['expected']['blind_rejected_places'])
                at_least = case['expected']['complexity_findings_at_least']
                self.assertGreaterEqual(len(replay.complexity), at_least, replay.complexity)
                if at_least == 0:
                    self.assertEqual(replay.complexity, [])
                for kind, number in case['expected'].get('new_things_at_least', {}).items():
                    self.assertGreaterEqual(replay.totals[kind], number, replay.totals)

    def test_ui_threading_for_a_server_concern_is_not_required_by_acceptance(self):
        case = scenario('server-concern-ui-threading')
        replay = Replay(case)
        record = replay.ablate()
        self.assertEqual(record['status'], 'COMPLETE', record)
        status = {group['reverted'].split('#')[0]: group['status'] for group in record['groups']}
        for path in case['expected']['ablation_unnecessary']:
            self.assertEqual(status[path], 'UNNECESSARY', record)
        self.assertTrue(all('parameters' in item for item in replay.complexity), replay.complexity)

    def test_can_edit_ablation_shows_the_extra_hunks_are_unnecessary(self):
        case = scenario('can-edit-with-widened-access')
        record = Replay(case).ablate()
        self.assertEqual(record['status'], 'COMPLETE', record)
        status = {group['reverted'].split('#')[0]: group['status'] for group in record['groups']}
        for path in case['expected']['ablation_unnecessary']:
            self.assertEqual(status[path], 'UNNECESSARY', record)
        for path in case['expected']['ablation_necessary']:
            self.assertEqual(status[path], 'NECESSARY', record)

    def test_the_minimal_diff_is_needed_by_acceptance(self):
        minimal = Replay(scenario('text-ticket-minimal')).ablate()
        self.assertEqual({group['reverted'].split('#')[0]: group['status'] for group in minimal['groups']},
                         {'src/folders.py': 'NECESSARY'})

    def test_an_unneeded_hunk_chained_to_a_needed_one_is_still_ablated_alone(self):
        case = json.loads(json.dumps(scenario('text-ticket-minimal')))
        controller = case['files']['src/web/folders_controller.py']
        case['changes']['src/web/folders_controller.py'] = controller.replace(
            '        return self.handle(', '        user = dict(user)\n        return self.handle(')
        case['ledger'].append({'path': 'src/web/folders_controller.py', 'reason': 'required_by:src/folders.py',
                               'why': 'Copies the user before the call.'})
        case['blind_script']['src/web/folders_controller.py'] = 'cannot justify'
        record = Replay(case).ablate()
        member = next(group for group in record['groups'] if group['reverted'].startswith('src/web/folders_controller.py'))
        self.assertEqual(member['status'], 'UNNECESSARY', record)

    def test_ticket_author_answers_must_be_grounded(self):
        case = scenario('text-ticket-minimal')
        replay = Replay(case)
        questions = {'author_questions': [{'hunk_id': replay.hunks[0]['id'], 'question': 'Why does this text change?'}]}
        from ase.state import hash_value

        class Store:
            db = None
        answers = {'receipt_sha256': hash_value({'scripted': True}), 'answers': [{'question': 1, **case['author_answers']}]}
        with patch.object(sessions, '_payload', return_value=questions), \
                patch.object(sessions, 'read_record', return_value={'payload': answers}):
            blocked, report = sessions.author_gate(Store(), {'intent': case['intent']}, 'task', {'scripted': True}, replay.entries)
        self.assertEqual(blocked, [])
        self.assertEqual(report[0]['grounds'], 'R1')
        with patch.object(sessions, '_payload', return_value=questions), \
                patch.object(sessions, 'read_record', return_value={'payload': {}}):
            blocked, _ = sessions.author_gate(Store(), {'intent': case['intent']}, 'task', {'scripted': True}, replay.entries)
        self.assertEqual(len(blocked), 1)


class RefactorEntryTests(unittest.TestCase):
    def test_a_refactor_reason_is_refused_even_for_a_small_behaviour_preserving_change(self):
        before = 'def f(p):\n    return p["a"]\n' + 'x = 0\n' * 8 + 'def label(p):\n    v = p["b"]\n    return v\n'
        after = ('def f(p):\n    c = p["c"]\n    d = p["d"]\n    return p["a"] + c + d\n' + 'x = 0\n' * 8
                 + 'def label(p):\n    return p["b"]\n')
        ticket, refactor = hunks_of(before, after)
        self.assertEqual(refactor['categories'], [])
        entries = {ticket['id']: {'hunk': ticket['id'], **IMPLEMENTS},
                   refactor['id']: {'hunk': refactor['id'], 'reason': 'refactor:label returns the value directly',
                                    'why': 'The touched module reads in one place.'}}
        found = justification.entry_problems(None, INTENT, entries, refactor, [ticket, refactor])
        self.assertTrue(any('only when the owner asks' in item and 'suggestion' in item for item in found), found)

    def test_a_refactor_the_owner_requested_is_an_ordinary_requirement(self):
        hunk, = hunks_of('def label(p):\n    v = p["b"]\n    return v\n', 'def label(p):\n    return p["b"]\n')
        intent = {**INTENT, 'requirements': [{'id': 'R1', 'text': 'Simplify label as the owner asked.'}]}
        self.assertEqual(problems(hunk, IMPLEMENTS, intent=intent), [])


PAIRS = ('pair-discovered-edge-case-held', 'pair-in-ticket-ambiguity-implemented', 'pair-existing-config-source-reused',
         'pair-no-existing-source', 'pair-enum-condition-source-reused', 'pair-enum-condition-no-source',
         'pair-helper-member-named-for-the-task', 'pair-defensive-code-follows-siblings',
         'pair-failure-contract-change-decided')


def gate_paths(case, variant):
    """(blocked, held, structural, search, duplicated, failure) paths, the recorded ledger and the evidence problems of
    one pair variant (callers lists checked against the fixture's files after the change)."""
    hunks, _ = scenario_hunks(case, variant['changes'])
    entries = scenario_ledger({'ledger': variant['ledger']}, hunks)
    recorded = justification.validate_ledger({'version': 1, 'entries': list(entries.values()), 'held': variant['held']})
    current = tracing.Corpus({**case['files'], **variant['changes']})
    found, evidence = {}, {}
    for hunk in hunks:
        found.setdefault(hunk['path'], []).extend(justification.entry_problems(None, case['intent'], entries, hunk, hunks))
        evidence.setdefault(hunk['path'], []).extend(justification.evidence_problems(
            None, hunk, entries.get(hunk['id']), current, tracing.Corpus(case['files'])))
    def paths(test, problems=found):
        return sorted(path for path, items in problems.items() if any(map(test, items)))
    return (paths(bool), paths(lambda item: item.startswith('held:')),
            paths(lambda item: 'without an implements chain' in item),
            paths(lambda item: 'without a valid search record' in item),
            paths(lambda item: 'repeats a new value' in item),
            paths(lambda item: 'what callers see on failure' in item, evidence), recorded,
            {'callers_paths': paths(bool, evidence),
             'changed_paths': paths(lambda item: "callers outside the ticket's flow" in item, evidence)})


class HeldFindingTests(unittest.TestCase):
    def test_every_pair_variant_gets_its_expected_held_and_flagged_hunks(self):
        for case_id in PAIRS:
            case = scenario(case_id)
            justification.validate_intent(case['intent'])
            for variant in case['variants']:
                with self.subTest(case=case_id, variant=variant['name']):
                    blocked, held, structural, searched, duplicated, failure, recorded, evidence = gate_paths(case, variant)
                    expected = variant['expected']
                    self.assertEqual(blocked, expected['blocked_paths'])
                    self.assertEqual(held, expected['held_paths'])
                    self.assertEqual(structural, expected['structural_paths'])
                    self.assertEqual(searched, expected.get('search_paths', []))
                    self.assertEqual(duplicated, expected.get('duplicated_paths', []))
                    self.assertEqual(failure, expected.get('failure_paths', []))
                    self.assertEqual(len(recorded.get('held', [])), expected['owner_questions'])
                    # The callers rule is asserted where a variant states it; the other pairs test other rules.
                    for name, paths in evidence.items():
                        if name in expected:
                            self.assertEqual(paths, expected[name], name)

    def test_a_finding_reason_is_held_even_with_an_owner_approval_until_it_is_a_requirement(self):
        hunk, = hunks_of(None, 'class ProfileMiddleware:\n    pass\n', 'src/profile_guard.py')
        self.assertEqual(hunk['structural'], ['new_file', 'global_handler'])
        for entry in ({'reason': 'finding: a missing profile fails the handlers', 'why': 'Found while reading.'},
                      {'reason': 'finding: a missing profile', 'why': 'Found.', 'owner_approval': APPROVAL}):
            with self.subTest(entry=entry):
                found = problems(hunk, entry)
                self.assertEqual(len(found), 1)
                self.assertTrue(found[0].startswith('held:') and 'held list' in found[0], found)
        self.assertEqual(problems(hunk, IMPLEMENTS), [])

    def test_a_structural_hunk_chained_to_a_requirement_passes_and_one_chained_to_a_finding_is_held(self):
        files = [('src/app.py', 'def create_app(router):\n    return router\n',
                  'def create_app(router):\n    router.add_middleware(AuditMiddleware)\n    return router\n'),
                 ('src/audit.py', 'def audit(event):\n    return None\n', 'def audit(event):\n    return event\n')]
        registration, change = diff_hunks(files, PATTERNS)
        self.assertEqual(registration['structural'], ['registration'])
        self.assertEqual(change['structural'], [])
        entries = {change['id']: {'hunk': change['id'], **IMPLEMENTS}}
        chained = {'reason': 'required_by:' + change['id'], 'why': 'The change needs the registration.'}
        self.assertEqual(problems(registration, chained, entries), [])
        entries[change['id']]['reason'] = 'finding: audit events are lost'
        self.assertTrue(any('required_by a held finding' in item for item in problems(registration, chained, entries)))
        found = problems(registration, {'reason': 'while here', 'why': 'Registers it.'})
        self.assertTrue(any('a new registration without an implements chain' in item for item in found), found)

    def test_an_edited_file_or_a_plain_call_is_not_structural(self):
        hunk, = hunks_of('def save(user):\n    return store(user)\n', 'def save(user):\n    register_user(user)\n    return store(user)\n')
        self.assertEqual(hunk['structural'], [])
        self.assertEqual(problems(hunk), ['no ledger entry'])

    def test_held_findings_need_evidence_with_a_citation_a_question_and_a_recommendation(self):
        held = {'finding': 'A missing profile fails the handlers.', 'evidence': 'src/accounts/profile.py:2 has no check.',
                'question': 'Refuse such requests?', 'recommendation': 'A separate ticket.'}
        justification.validate_ledger({'version': 1, 'entries': [], 'held': [held]})
        justification.validate_ledger({'version': 1, 'entries': [], 'held': [{**held, 'owner_answer': APPROVAL}]})
        for broken, needle in (({**held, 'evidence': 'The profile code has no check.'}, 'path:line'),
                               ({key: value for key, value in held.items() if key != 'question'}, 'question'),
                               ({**held, 'owner_answer': 'yes'}, 'owner_answer'),
                               ({**held, 'severity': 'P1'}, 'held finding')):
            with self.subTest(needle=needle), self.assertRaisesRegex(ValueError, needle):
                justification.validate_ledger({'version': 1, 'entries': [], 'held': [broken]})
        with self.assertRaisesRegex(ValueError, 'optional "held" list'):
            justification.validate_ledger({'version': 1, 'entries': [], 'questions': []})

    def test_held_findings_report_whether_the_owner_answered(self):
        held = {'finding': 'f', 'evidence': 'src/a.py:1', 'question': 'q', 'recommendation': 'r'}
        value = {'version': 1, 'entries': [], 'held': [held, {**held, 'owner_answer': APPROVAL}]}
        with patch.object(justification, 'ledger', return_value=value):
            rows = justification.held(None, 'task')
        self.assertEqual([(row['answered'], row['verified']) for row in rows], [(False, False), (True, False)])

    def test_project_config_can_replace_the_structural_patterns(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / '.devframework' / 'config.toml'
            config.parent.mkdir()
            config.write_text("[change_justification]\nregistrations = ['\\bwire\\(']\nglobal_handlers = []\n",
                              encoding='utf-8')
            patterns = load_patterns(folder)
            hunk, = hunks_of('x = 1\n', 'x = 1\nwire(Audit)\n', patterns=patterns)
            self.assertEqual(hunk['structural'], ['registration'])
            middleware, = hunks_of('x = 1\n', 'x = 1\nclass AuditMiddleware:\n    pass\n', patterns=patterns)
            self.assertEqual(middleware['structural'], [])


SEARCH = {'checked': ['src/config.py:1 holds the limits'], 'found': 'The limits live in the config module.',
          'decision': 'Reused: the value is a key of the existing config.'}


class ExistingSourceTests(unittest.TestCase):
    def test_new_constants_and_settings_need_a_search_record_and_a_changed_or_trivial_value_does_not(self):
        for before, after, path, names in (
                (None, 'export const MaxUploadSize = 50 * 1024 * 1024;\n', 'web/limits.ts', ['MaxUploadSize']),
                ('x = 1\n', 'x = 1\nPAGE_SIZE = 25\n', 'src/paging.py', ['PAGE_SIZE']),
                ('class A {\n}\n', 'class A {\n    private const string Lookup = "Domains";\n}\n', 'src/A.cs', ['Lookup']),
                ('class O {\n}\n', 'class O {\n    public int MaxFileSizeKb { get; set; } = 51200;\n}\n', 'src/O.cs',
                 ['MaxFileSizeKb']),
                ('{\n  "Name": "app"\n}\n', '{\n  "Name": "app",\n  "MaxUploadKb": 51200\n}\n', 'appsettings.json',
                 ['MaxUploadKb']),
                ('LIMIT = 10\n', 'LIMIT = 50\n', 'src/limits.py', []),  # an existing value changed at its source
                ('MAX_ITEMS = 10\n', 'MAX_ITEMS = SETTINGS["max_items"]\n', 'src/limits.py', []),
                ('def f(items):\n    return items\n', 'def f(items):\n    count = 0\n    return items\n', 'src/f.py', []),
                (None, 'PAGE_SIZE = 25\n', 'tests/test_paging.py', []), (None, 'width: 100;\n', 'web/app.css', [])):
            with self.subTest(after=after):
                hunk, = hunks_of(before, after, path, PATTERNS)
                self.assertEqual(hunk['new_values'], names)
                found = problems(hunk, IMPLEMENTS)
                self.assertEqual(any('without a valid search record' in item for item in found), bool(names), found)
                if names:
                    self.assertEqual(problems(hunk, {**IMPLEMENTS, 'search': SEARCH}), [])

    def test_the_search_record_names_the_places_checked_what_was_found_and_the_decision(self):
        entry = {'hunk': 'a#1', **IMPLEMENTS}
        justification.validate_ledger({'version': 1, 'entries': [{**entry, 'search': SEARCH}]})
        for broken, needle in (({**SEARCH, 'checked': ['the config module']}, 'path:line'),
                               ({**SEARCH, 'checked': []}, 'path:line'),
                               ({key: value for key, value in SEARCH.items() if key != 'decision'}, 'decision'),
                               ({**SEARCH, 'found': ' '}, 'search found')):
            with self.subTest(needle=needle), self.assertRaisesRegex(ValueError, needle):
                justification.validate_ledger({'version': 1, 'entries': [{**entry, 'search': broken}]})
        hunk, = hunks_of('x = 1\n', 'x = 1\nPAGE_SIZE = 25\n', 'src/paging.py', PATTERNS)
        found = problems(hunk, {**IMPLEMENTS, 'search': {**SEARCH, 'checked': ['nowhere']}})
        self.assertTrue(any('path:line' in item for item in found), found)

    def test_one_new_value_set_in_several_consumers_is_flagged_until_one_source_holds_it(self):
        consumer = 'export class {0} {{\n  upload: FileInput;\n}}\n'
        set_limit = 'export class {0} {{\n  upload: FileInput;\n\n  init(): void {{\n    this.upload.maxKb = {1};\n  }}\n}}\n'
        def diff(value, constant='export const MAX_KB = 51200;\n', paths=('a/a.ts', 'b/b.ts')):
            files = [(path, consumer.format('C' + str(n)), set_limit.format('C' + str(n), value))
                     for n, path in enumerate(paths)]
            return diff_hunks(files + ([('shared/limits.ts', None, constant)] if constant else []), PATTERNS)
        hunks = diff('MAX_KB')
        flagged = [hunk['path'] for hunk in hunks if hunk['duplicated_values']]
        self.assertEqual(flagged, ['a/a.ts', 'b/b.ts'])
        self.assertEqual(hunks[0]['duplicated_values'], ['maxKb = MAX_KB in 2 files'])
        entries = {hunk['id']: {'hunk': hunk['id'], **IMPLEMENTS, 'search': SEARCH} for hunk in hunks}
        found = justification.entry_problems(None, INTENT, entries, hunks[0], hunks)
        self.assertTrue(any('repeats a new value' in item and 'set a value once in the shared component' in item
                            and 'leave it inline' not in item for item in found), found)
        entries[hunks[0]['id']]['owner_approval'] = APPROVAL
        self.assertEqual(justification.entry_problems(None, INTENT, entries, hunks[0], hunks), [])
        for case, hunks in (('a literal', diff('51200', None)), ('a type member', diff('Limits.MAX_KB'))):
            with self.subTest(case=case):
                self.assertEqual([hunk['path'] for hunk in hunks if hunk['duplicated_values']], ['a/a.ts', 'b/b.ts'])
        for case, hunks in (('one consumer', diff('MAX_KB', paths=('a/a.ts',))),
                            ('a settings read', diff('this.settings.maxKb', None)),
                            ('an existing name', diff('DEFAULT_KB', None)),
                            ('tests', diff('MAX_KB', paths=('tests/a.spec.ts', 'tests/b.spec.ts')))):
            with self.subTest(case=case):
                self.assertEqual([hunk['path'] for hunk in hunks if hunk['duplicated_values']], [])
        environments = diff_hunks([(name, '{\n  "Name": "app"\n}\n', '{\n  "Name": "app",\n  "MaxKb": 51200\n}\n')
                                   for name in ('appsettings.json', 'appsettings.Production.json')], PATTERNS)
        self.assertEqual([hunk['duplicated_values'] for hunk in environments], [[], []])

    def test_reading_one_new_value_in_several_places_is_not_a_repeated_default(self):
        constant = ('src/limits.py', None, 'HTTP_TIMEOUT = 30\n')
        def twice(before, after, names=('src/a.py', 'src/b.py'), extra=(constant,)):
            return [hunk['path'] for hunk in diff_hunks([(name, before, after) for name in names] + list(extra), PATTERNS)
                    if hunk['duplicated_values']]
        cases = {'enum members': ('class State(Enum):\n    OPEN = 1\n', 'class State(Enum):\n    OPEN = 1\n    PENDING = 2\n'),
                 'enum members with commas': ('enum State {\n    Open = 1,\n}\n', 'enum State {\n    Open = 1,\n    Pending = 2,\n}\n'),
                 'keyword arguments': ('def f(client):\n    return client.get(\n        "/x",\n    )\n',
                                       'def f(client):\n    return client.get(\n        "/x",\n        timeout=HTTP_TIMEOUT,\n    )\n'),
                 'locals': ('void F() {\n}\n', 'void F() {\n    var limit = Limits.HTTP_TIMEOUT;\n}\n'),
                 'typed locals': ('void F() {\n}\n', 'void F() {\n    int limit = HTTP_TIMEOUT;\n}\n'),
                 'object entries': ('const a = {\n};\n', 'const a = {\n  timeout: HTTP_TIMEOUT,\n};\n')}
        for case, (before, after) in cases.items():
            with self.subTest(case=case):
                self.assertEqual(twice(before, after), [])
        for case, markup in (('a template binding', '<app-file-input [maxKb]="MAX_KB"></app-file-input>\n'),
                             ('a JSX property', '<FileInput maxKb={MAX_KB} />\n')):
            with self.subTest(case=case):
                self.assertEqual(twice('<p>Upload</p>\n', '<p>Upload</p>\n' + markup, ('a/a.html', 'b/b.html'),
                                       [('shared/limits.ts', None, 'export const MAX_KB = 51200;\n')]),
                                 ['a/a.html', 'b/b.html'])
        self.assertEqual(twice('<p>Upload</p>\n', '<p>Upload</p>\n<Grid xs={12} />\n', ('a/a.tsx', 'b/b.tsx'), ()), [])
        # Braces in a code string are no binding: the same message naming the new value in two files is fine.
        self.assertEqual(twice('def f(size):\n    return size\n',
                               'def f(size):\n    raise ValueError(f"file too large: max={HTTP_TIMEOUT}")\n'), [])

    def test_generated_migrations_are_exempt_and_long_lines_do_not_stall_the_patterns(self):
        hunk, = hunks_of(None, 'max_length = 255\n', 'app/migrations/0002_size.py', PATTERNS)
        self.assertEqual(hunk['new_values'], [])
        hunk, = hunks_of(None, 'MaxLength = 256;\n', 'src/Data/Migrations/20250101_Size.cs', PATTERNS)
        self.assertEqual(hunk['new_values'], [])
        from ase.review.hunks import ASSIGNED, BOUND, _members, _value_name
        lines = ['a:' + ' ' * 50000 + 'x', 'x = 5' + ' ' * 50000 + 'y', 'a: b' + ' |' * 20000 + ' x',
                 'self.a = b' + ' ' * 50000 + ';x', '"' + 'a' * 50000 + '": 5' + ' ' * 50000 + 'x',
                 'MAX_A' + ' ' * 50000 + 'x', '@a(' * 20000, 'a=' + '{' * 50000]
        lines += ['a.' * 25000, 'A.' * 25000 + ' ==', '{ ' + 'A.B.C, ' * 7000 + 'x', 'in (' + "'a', " * 12000,
                  'case ' + 'A.B | ' * 8000, '==' * 25000, 'is ' * 16000]
        started = time.perf_counter()
        for line in lines:
            _value_name(PATTERNS['new_values'], line), ASSIGNED.match(line), BOUND.findall(line)
            _members(PATTERNS['member_conditions'], [line])
        self.assertLess(time.perf_counter() - started, 2)

    def test_a_new_condition_over_members_of_a_set_needs_a_search_record(self):
        for before, after, path, members in (
                ('def keep(f):\n    return True\n', 'def keep(f):\n    return f.type != FileType.ARCHIVE\n', 'src/sync.py',
                 ['FileType.ARCHIVE']),
                ('x = 1\n', "x = 1\nif kind == 'a' or kind == 'b':\n    pass\n", 'src/k.py', ["'a'", "'b'"]),
                ('x = 1\n', 'x = 1\nif t is not FileType.IMAGE:\n    pass\n', 'src/k.py', ['FileType.IMAGE']),
                ('x = 1\n', "x = 1\nif ext in ('.pdf', \".csv\"):\n    pass\n", 'src/k.py', ["'.csv'", "'.pdf'"]),
                ('let a = 1;\n', "let a = 1;\nif (['a', 'b'].includes(kind)) {}\n", 'web/k.ts', ["'a'", "'b'"]),
                ('let a = 1;\n', "let a = 1;\nconst kept = files.filter(f => f.type !== 'archive');\n", 'web/k.ts', ["'archive'"]),
                ('int a;\n', 'int a;\nif (new[] { Kind.A, Kind.B }.Contains(k)) {}\n', 'src/K.cs', ['Kind.A', 'Kind.B']),
                ('int a;\n', 'int a;\nif (k is Models.Kind.A or Models.Kind.B) {}\n', 'src/K.cs', ['Kind.A', 'Kind.B']),
                ('switch (k) {\n}\n', 'switch (k) {\n    case Kind.Archive:\n        return;\n}\n', 'src/K.cs', ['Kind.Archive']),
                ('var f = k switch {\n};\n', 'var f = k switch {\n    Kind.Archive => "archive",\n};\n', 'src/K.cs',
                 ['Kind.Archive']),
                ('x = 1\n', 'x = 1\nSYNCED = [FileType.DOCUMENT, FileType.IMAGE]\n', 'src/k.py',
                 ['FileType.DOCUMENT', 'FileType.IMAGE']),
                ('int a;\n', 'int a;\nif (t.Equals(FileType.Archive) || k is not (Kind.A or Kind.B)) {}\n', 'src/K.cs',
                 ['FileType.Archive', 'Kind.A', 'Kind.B']),
                # An existing chain extended: only the new member is new.
                ("if k != 'a' and k != 'b':\n    pass\n", "if k != 'a' and k != 'b' and k != 'c':\n    pass\n", 'src/k.py', ["'c'"]),
                # No member of a set: a derived set, null checks, sentinels, calls, typeof names, other operators.
                ('x = 1\n', 'x = 1\nif t in SYNCED_TYPES and t is not None:\n    pass\n', 'src/k.py', []),
                ('int a;\n', 'int a;\nif (s == String.Empty || x != null || y == Foo.Bar()) {}\n', 'src/K.cs', []),
                ('let a = 1;\n', "let a = 1;\nif (typeof v === 'string' && a <= 'b') {}\n", 'web/k.ts', []),
                ('x = 1\n', "x = 1\nif __name__ == '__main__' or msg == 'two words':\n    pass\n", 'src/k.py', []),
                ('x = 1\n', 'x = 1\nlog(Level.Info, Category.Sync)\n', 'src/k.py', []),
                # Properties of variables and framework objects are no enum members; a loop over literals is no condition.
                ('int a;\n', 'int a;\nif (result.Errors.Count == 0 && Model.Customer == null) {}\n', 'src/K.cs', []),
                ('int a;\n', 'int a;\nif (Response.StatusCode == 200 || User.Identity.IsAuthenticated == false) {}\n',
                 'src/K.cs', []),
                ('<p></p>\n', '<p></p>\n@if (Model.Customer == null) { <p>None</p> }\n', 'src/V.cshtml', []),
                ('x = 1\n', "x = 1\nfor name in ('alpha', 'beta'):\n    print(name)\n", 'src/k.py', []),
                # A moved line, tests and configuration files add no condition of the code base.
                ("a = 1\nif k == 'a':\n    pass\n", "if k == 'a':\n    pass\na = 1\n", 'src/k.py', []),
                (None, "if kind == 'a':\n    pass\n", 'tests/test_k.py', []),
                ('on: push\n', "on: push\nif: github.event_name == 'push'\n", 'ci/build.yml', [])):
            with self.subTest(after=after):
                hunks = hunks_of(before, after, path, PATTERNS)
                self.assertEqual(sorted({member for hunk in hunks for member in hunk['member_conditions']}), members)
                for hunk in hunks:
                    found = problems(hunk, IMPLEMENTS)
                    self.assertEqual(any('without a valid search record' in item for item in found),
                                     bool(hunk['member_conditions'] or hunk['new_values']), found)
                    if hunk['member_conditions']:
                        self.assertTrue(any('a condition on' in item for item in found), found)
                        self.assertEqual(problems(hunk, {**IMPLEMENTS, 'search': SEARCH}), [])

    def test_the_same_exclusion_or_list_of_enum_members_in_several_files_of_one_language_is_flagged(self):
        enums = {'FileType', 'Mode', 'Role', 'Kind'}

        def flagged(files, defined=lambda names: names & enums):
            return [hunk['path'] for hunk in diff_hunks(files, PATTERNS, defined) if hunk['duplicated_values']]
        filter_line = 'def f(items):\n    return [i for i in items if i.type != FileType.ARCHIVE]\n'
        both = [(name, 'def f(items):\n    return items\n', filter_line) for name in ('src/a.py', 'src/b.py')]
        hunks = diff_hunks(both, PATTERNS, lambda names: names & enums)
        self.assertEqual([hunk['duplicated_values'] for hunk in hunks], [['a condition on FileType.ARCHIVE in 2 files']] * 2)
        entries = {hunk['id']: {'hunk': hunk['id'], **IMPLEMENTS, 'search': SEARCH} for hunk in hunks}
        found = justification.entry_problems(None, INTENT, entries, hunks[0], hunks)
        # Where the project keeps no definition for the set, a new shared one is the owner's call, not the fix.
        self.assertTrue(any('repeats a new value or condition' in item and 'already keeps' in item
                            and 'leave it inline' in item and "owner's decision" in item for item in found), found)
        entries[hunks[0]['id']]['owner_approval'] = APPROVAL
        self.assertEqual(justification.entry_problems(None, INTENT, entries, hunks[0], hunks), [])
        # A hunk that repeats a value and a condition gets the fix for each.
        mixed = [(name, 'def f(items, cfg):\n    return items\n',
                  'def f(items, cfg):\n    cfg.page_size = 25\n' + filter_line.splitlines(True)[1])
                 for name in ('src/a.py', 'src/b.py')]
        hunks = diff_hunks(mixed, PATTERNS, lambda names: names & enums)
        self.assertEqual(hunks[0]['duplicated_values'],
                         ['page_size = 25 in 2 files', 'a condition on FileType.ARCHIVE in 2 files'])
        entries = {hunk['id']: {'hunk': hunk['id'], **IMPLEMENTS, 'search': SEARCH} for hunk in hunks}
        found = justification.entry_problems(None, INTENT, entries, hunks[0], hunks)
        self.assertTrue(any('set a value once in the shared component' in item and 'leave it inline' in item
                            for item in found), found)
        # A template and its component share one definition; a server and a client in two languages cannot.
        self.assertEqual(flagged([('web/a.component.html', '<p></p>\n', '<p *ngIf="mode !== Mode.Edit"></p>\n'),
                                  ('web/b.component.ts', 'let a = 1;\n',
                                   'let a = 1;\nif ([Mode.Edit, Mode.View].includes(mode)) {}\n')]),
                         ['web/a.component.html', 'web/b.component.ts'])
        self.assertEqual(flagged([('server/a.py', 'x = 1\n', 'x = 1\nif mode != Mode.EDIT:\n    pass\n'),
                                  ('web/b.ts', 'let a = 1;\n', 'let a = 1;\nif (mode !== Mode.EDIT) {}\n')]), [])
        self.assertEqual(flagged([(name, 'x = 1\n', 'x = 1\nif mode != Mode.EDIT:\n    pass\n')
                                  for name in ('tests/test_a.py', 'tests/test_b.py')]), [])
        self.assertEqual(flagged([('src/a.py', 'x = 1\n', 'x = 1\nif mode != Mode.EDIT:\n    pass\n'),
                                  ('src/b.py', 'x = 1\n', 'x = 1\nif mode != Mode.VIEW:\n    pass\n')]), [])
        # A single equality or a switch arm selects one case: the same one in two files is no restated set.
        self.assertEqual(flagged([(name, 'int a;\n', 'int a;\nif (user.Role == Role.Admin) {}\n')
                                  for name in ('src/A.cs', 'src/B.cs')]), [])
        self.assertEqual(flagged([('src/Folders.cs', 'var f = t switch {\n};\n', 'var f = t switch {\n    FileType.Archive => "a",\n};\n'),
                                  ('src/Icons.cs', 'switch (t) {\n}\n', 'switch (t) {\n    case FileType.Archive:\n        return;\n}\n')]),
                         [])
        # An OR chain over two members spells out part of the set as a list does; a switch arm with two does not.
        self.assertEqual(flagged([(name, 'int a;\n', 'int a;\nif (t == Kind.Draft || t == Kind.Review) {}\n')
                                  for name in ('src/A.cs', 'src/B.cs')]), ['src/A.cs', 'src/B.cs'])
        self.assertEqual(flagged([(name, 'var f = t switch {\n};\n', 'var f = t switch {\n    Kind.Zip or Kind.Rar => "a",\n};\n')
                                  for name in ('src/A.cs', 'src/B.cs')]), [])
        self.assertEqual(flagged([(name, 'match t:\n    case _:\n        pass\n',
                                   'match t:\n    case Kind.ZIP | Kind.RAR:\n        pass\n    case _:\n        pass\n')
                                  for name in ('src/a.py', 'src/b.py')]), [])
        # Only a type the project defines as an enum is a set: a property or a class of constants reads alike.
        self.assertEqual(flagged([(name, 'int a;\n', 'int a;\nif (dto.TenantId != CurrentTenant.Id) return Forbid();\n')
                                  for name in ('src/OrdersController.cs', 'src/InvoicesController.cs')]), [])
        self.assertEqual(flagged([(name, 'form = {};\n', "form = {\n  email: ['', [Validators.required, Validators.email]],\n};\n")
                                  for name in ('web/a.component.ts', 'web/b.component.ts')]), [])
        self.assertEqual(flagged(both, defined=lambda names: set()), [])
        # A diff that defines the enum itself needs no project lookup; a document that mentions one defines none.
        self.assertEqual(flagged(both + [('src/types.py', None, 'class FileType(str, Enum):\n    ARCHIVE = "a"\n')],
                                 defined=None), ['src/a.py', 'src/b.py'])
        self.assertEqual(flagged(both + [('docs/notes.md', None, 'enum FileType\n')], defined=None), [])
        # A plain string status its siblings compare inline stays inline in each place: only the search is asked.
        plain = diff_hunks([(name, 'x = 1\n', "x = 1\nif account.status == 'suspended':\n    pass\n")
                            for name in ('src/a.py', 'src/b.py')], PATTERNS)
        self.assertEqual([(hunk['member_conditions'], hunk['duplicated_values']) for hunk in plain],
                         [(["'suspended'"], [])] * 2)

    def test_the_project_files_show_which_types_are_enums(self):
        with tempfile.TemporaryDirectory() as folder:
            files = {'src/Types.cs': 'namespace App;\n\npublic enum FileType { Document, Archive }\n',
                     'web/mode.ts': 'export const enum Mode {\n  Edit,\n  View,\n}\n',
                     'app/kinds.py': 'from enum import Enum\n\n\nclass Kind(str, Enum):\n    DRAFT = "draft"\n',
                     'src/CurrentTenant.cs': 'public static class CurrentTenant\n{\n    public static int Id => 1;\n}\n',
                     'docs/notes.md': 'enum Validators\n'}
            for name, text in files.items():
                (Path(folder) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(folder) / name).write_text(text, encoding='utf-8')
            defined = project_enums(folder, PATTERNS, list(files))
            self.assertEqual(defined({'FileType', 'Mode', 'Kind', 'CurrentTenant', 'Validators', 'Missing'}),
                             {'FileType', 'Mode', 'Kind'})
            # Where Git lists nothing, only the diff's own definitions count.
            with patch('ase.inspection.safe_git_bytes', side_effect=ValueError('not a Git checkout')):
                self.assertEqual(project_enums(folder, PATTERNS)({'FileType'}), set())
            # A project pattern without a group does not stop the gate; it finds nothing (group 1 holds the name).
            self.assertEqual(project_enums(folder, {'enum_definitions': [r'\benum\s+FileType']}, list(files))({'FileType'}),
                             set())

    def test_project_config_can_replace_the_value_patterns(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / '.devframework' / 'config.toml'
            config.parent.mkdir()
            config.write_text("[change_justification]\nnew_values = ['^\\s*limit\\((\\w+)']\nmember_conditions = []\n",
                              encoding='utf-8')
            patterns = load_patterns(folder)
            hunk, = hunks_of('x = 1\n', "x = 1\nlimit(uploads)\nPAGE_SIZE = 25\nif kind == 'a':\n    pass\n",
                             patterns=patterns)
            self.assertEqual(hunk['new_values'], ['uploads'])
            self.assertEqual(hunk['member_conditions'], [])


TASK_INTENT = {'problem': 'Owners get no notification when an integration connection breaks.',
               'requirements': [{'id': 'R1', 'text': 'Notify the owner when an integration connection is broken.'}],
               'unchanged': list(CATEGORIES)}


class ConformanceTests(unittest.TestCase):
    """New code follows the code it joins: defensive code and shared helper names record the siblings they followed,
    and a change to what callers see on failure records the callers checked."""

    def test_new_defensive_code_needs_a_search_record_of_the_callee_and_siblings(self):
        call = 'async def refresh(sender, command):\n    await sender.send(command)\n'
        for before, after, path, lines in (
                (call, 'async def refresh(sender, command):\n    try:\n        await sender.send(command)\n'
                       '    except TimeoutError:\n        return None\n', 'src/refresh.py', ['except TimeoutError:']),
                ('void Run(CancellationToken token) {\n    Send(token);\n}\n',
                 'void Run(CancellationToken token) {\n    token.ThrowIfCancellationRequested();\n    Send(token);\n}\n',
                 'src/Run.cs', ['token.ThrowIfCancellationRequested();']),
                ('try {\n    Send();\n}\n', 'try {\n    Send();\n} catch (TimeoutException) {\n    Retry();\n}\n', 'src/Send.cs',
                 ['} catch (TimeoutException) {']),
                ('async function load(signal) {\n  return fetch(url, { signal });\n}\n',
                 'async function load(signal) {\n  if (signal.aborted) return null;\n  return fetch(url, { signal }).catch(() => null);\n}\n',
                 'web/load.ts', ['if (signal.aborted) return null;', 'return fetch(url, { signal }).catch(() => null);']),
                ('load(id) {\n  return this.http.get(url);\n}\n',
                 'load(id) {\n  if (this.signal?.aborted) return of(null);\n'
                 '  return this.http.get(url).pipe(catchError(() => of(null)));\n}\n', 'web/orders.service.ts',
                 ['if (this.signal?.aborted) return of(null);', 'return this.http.get(url).pipe(catchError(() => of(null)));']),
                ('def close(handle):\n    handle.close()\n', 'def close(handle):\n    with suppress(OSError):\n        handle.close()\n',
                 'src/close.py', ['with suppress(OSError):']),
                # The same clause the file already has elsewhere is new here: the file now has it once more.
                ('void Save() {\n    try {\n        Write();\n    } catch (Exception ex) {\n        Log(ex);\n    }\n}\n'
                 'void Process() {\n    Dispatch();\n}\n',
                 'void Save() {\n    try {\n        Write();\n    } catch (Exception ex) {\n        Log(ex);\n    }\n}\n'
                 'void Process() {\n    try {\n        Dispatch();\n    } catch (Exception ex) {\n        Log(ex);\n    }\n}\n',
                 'src/OrderService.cs', ['} catch (Exception ex) {']),
                ('def save():\n    try:\n        write()\n    except Exception:\n        log()\n\n\ndef process():\n    dispatch()\n',
                 'def save():\n    try:\n        write()\n    except Exception:\n        log()\n\n\ndef process():\n'
                 '    try:\n        dispatch()\n    except Exception:\n        log()\n', 'src/orders.py', ['except Exception:']),
                # A clause moved to another method of the same file is no new handling.
                ('def a():\n    try:\n        run()\n    except OSError:\n        pass\n\n\ndef b():\n    stop()\n',
                 'def a():\n    run()\n\n\ndef b():\n    try:\n        stop()\n    except OSError:\n        pass\n', 'src/ab.py', []),
                # An existing clause re-indented, a try with only finally, tests and documentation add none.
                ('try:\n    run()\nexcept OSError:\n    pass\n',
                 'if ready:\n    try:\n        run()\n    except OSError:\n        pass\n', 'src/run.py', []),
                (call, 'async def refresh(sender, command):\n    try:\n        await sender.send(command)\n'
                       '    finally:\n        sender.close()\n', 'src/refresh.py', []),
                (None, 'try:\n    run()\nexcept OSError:\n    pass\n', 'tests/test_run.py', []),
                ('Steps:\n', 'Steps:\n- catch (TimeoutException) and retry\n', 'docs/retry.md', [])):
            with self.subTest(after=after):
                hunks = hunks_of(before, after, path, PATTERNS)
                self.assertEqual([line for hunk in hunks for line in hunk['defensive']], lines)
                for hunk in hunks:
                    found = problems(hunk, IMPLEMENTS)
                    self.assertEqual(any('defensive code' in item and 'without a valid search record' in item
                                         for item in found), bool(hunk['defensive']), found)
                    if hunk['defensive']:
                        self.assertEqual(problems(hunk, {**IMPLEMENTS, 'search': SEARCH}), [])

    def test_a_shared_helper_member_named_with_a_word_of_the_task_needs_a_search_record(self):
        helper = ('public static class DateTimeExtensions\n{\n'
                  '    public static string ToIsoDate(this DateTime value) => value.ToString("o");\n}\n')

        def member(code):
            return helper.replace('\n}\n', '\n\n    ' + code + '\n}\n')
        for path, before, after, flagged in (
                ('src/Common/DateTimeExtensions.cs', helper,
                 member('public static string FormatDateForNotifications(this DateTime value) => value.ToString("d");'),
                 {'FormatDateForNotifications': ['notification']}),
                ('src/utils/text.py', 'def truncate(text, size):\n    return text[:size]\n',
                 'def truncate(text, size):\n    return text[:size]\n\n\ndef connection_label(connection):\n'
                 '    return connection.name\n', {'connection_label': ['connection']}),
                # Words compare whole: a task word inside a longer word of the file is not the helper's scope.
                ('src/utils/time.py', 'def disconnection_time(event):\n    return event.at\n',
                 'def disconnection_time(event):\n    return event.at\n\n\ndef connection_age(connection):\n'
                 '    return connection.age\n', {'connection_age': ['connection']}),
                # A name for the helper's scope, a helper whose path names the feature, and a file that is no helper.
                ('src/Common/DateTimeExtensions.cs', helper,
                 member('public static string ToShortDisplayDate(this DateTime value) => value.ToString("d");'), {}),
                ('src/Notifications/NotificationHelpers.cs', 'public static class NotificationHelpers\n{\n}\n',
                 'public static class NotificationHelpers\n{\n'
                 '    public static string FormatNotificationDate(DateTime value) => value.ToString("d");\n}\n', {}),
                # A base type and a root-level utility folder are shared helpers too.
                ('src/Domain/EntityBase.cs', 'public abstract class EntityBase\n{\n}\n',
                 'public abstract class EntityBase\n{\n    protected void NotifyOwner() { }\n}\n',
                 {'NotifyOwner': ['notify', 'owner']}),
                ('utils/format.ts', 'export function formatDate(value: Date) {\n  return value.toISOString();\n}\n',
                 'export function formatDate(value: Date) {\n  return value.toISOString();\n}\n\n'
                 'export function connectionStatus(value: string) {\n  return value.trim();\n}\n',
                 {'connectionStatus': ['connection']}),
                ('src/Connections/ConnectionMonitor.cs', 'public class ConnectionMonitor\n{\n}\n',
                 'public class ConnectionMonitor\n{\n    public void NotifyOwnerOfBrokenConnection() { }\n}\n', {})):
            with self.subTest(after=after):
                hunk, = hunks_of(before, after, path, PATTERNS)
                found = problems(hunk, IMPLEMENTS, intent=TASK_INTENT)
                self.assertEqual([item for item in found if 'to a shared helper' in item] != [], bool(flagged), found)
                for name, words in flagged.items():
                    self.assertTrue(any(f"{name} (the task's {', '.join(words)})" in item for item in found), found)
                    self.assertEqual(problems(hunk, {**IMPLEMENTS, 'search': SEARCH}, intent=TASK_INTENT), [])

    def test_a_failure_line_that_appears_or_disappears_in_an_existing_code_file_needs_the_list_of_its_callers(self):
        client = ('def fetch_token(http, connection_id):\n    response = http.get(connection_id)\n'
                  '    if response.status_code != 200:\n        return None\n    return response.json()\n')
        find = 'public class Orders\n{\n    public Order? Find(int id)\n    {\n        return _db.Find(id);\n    }\n}\n'
        rethrow = 'def f(x):\n    try:\n        g(x)\n    except OSError:\n        raise\n'
        for before, after, path, lines in (
                (client, client.replace('        return None\n', '        raise ConnectionBroken(connection_id)\n'),
                 'src/client.py', ['return None', 'raise ConnectionBroken(connection_id)']),
                (client, client.replace('        return None\n', '        return {}\n'), 'src/client.py', ['return None']),
                (find, find.replace('_db.Find(id);', '_db.Find(id) ?? throw new NotFoundException(id);'), 'src/Orders.cs',
                 ['return _db.Find(id) ?? throw new NotFoundException(id);']),
                ('function load(id) {\n  return cache.get(id);\n}\n',
                 'function load(id) {\n  if (!cache.has(id)) return undefined;\n  return cache.get(id);\n}\n', 'web/load.ts',
                 ['if (!cache.has(id)) return undefined;']),
                # The same error with another message is a message change (`messages`); prose that mentions a throw, a
                # failure line moved within the file, a bare rethrow, unchanged failure lines, a new file, tests and
                # documentation ask nothing.
                ('raise GuardError("Connection is missing")\n', 'raise GuardError("Ask an admin to connect it")\n',
                 'src/guards.py', []),
                ('Order Find(int id)\n{\n    return _db.Find(id);\n}\n',
                 'Order Find(int id)\n{\n    // throw an error if the order is missing\n    return _db.Find(id);\n}\n',
                 'src/Orders.cs', []),
                ('def find(order_id):\n    """Find an order."""\n',
                 'def find(order_id):\n    """Find an order.\n\n    raise an error when it is missing.\n    """\n', 'src/find.py', []),
                ('def a():\n    raise OSError()\n\n\ndef b():\n    pass\n', 'def a():\n    pass\n\n\ndef b():\n    raise OSError()\n',
                 'src/ab.py', []),
                (rethrow, rethrow.replace('OSError', '(OSError, ValueError)'), 'src/f.py', []),
                (client, client.replace('    return response.json()\n', '    data = response.json()\n    return data\n'),
                 'src/client.py', []),
                (None, client.replace('        return None\n', '        raise ConnectionBroken(connection_id)\n'),
                 'src/new_client.py', []),
                ('def test_x():\n    pass\n', 'def test_x():\n    raise AssertionError()\n', 'tests/test_x.py', []),
                ('Steps:\n', 'Steps:\n- throw an error when the order is missing\n', 'docs/orders.md', [])):
            with self.subTest(after=after):
                hunks = hunks_of(before, after, path, PATTERNS)
                self.assertEqual([line for hunk in hunks for line in hunk['failure_lines']], lines)
                for hunk in hunks:
                    found = justification.evidence_problems(None, hunk, IMPLEMENTS)
                    self.assertEqual(any('what callers see on failure' in item and 'without the list of its callers' in item
                                         for item in found), bool(hunk['failure_lines']), found)
                    if hunk['failure_lines']:
                        # The callers list replaces the search record for a failure line; the entry needs no search.
                        self.assertFalse([item for item in problems(hunk, {**IMPLEMENTS, 'search': SEARCH})
                                          if 'failure' in item])
                        subject = hunk['changed_units'][:1] or hunk['failure_lines'][:1]
                        callers = {'query': subject, 'places': []}
                        self.assertEqual(justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': callers}), [])


ORDERS = "def cancel(order):\n    if order.status == 'open':\n        order.status = 'cancelled'\n    return order\n"
PROJECT = {'src/orders.py': ORDERS,
           'src/api.py': 'from src.orders import cancel\n\n\ndef cancel_endpoint(order):\n    return cancel(order)\n',
           'src/jobs.py': 'from src.orders import cancel\n\n\ndef expire(order):\n    cancel(order)\n'}
CHANGED = {**PROJECT, 'src/orders.py': ORDERS.replace("== 'open'", "in ('open', 'held')")}
CALLERS = {'query': ['cancel('], 'places': [
    {'at': 'src/api.py:5', 'effect': 'requested', 'why': 'The endpoint the ticket names.'},
    {'at': 'src/jobs.py:5', 'effect': 'unchanged', 'why': 'Expiry runs only for open orders, which still cancel.'},
    {'at': 'src/orders.py:1', 'effect': 'requested', 'why': 'The changed function itself.'}]}
TRACE = {'path': ['src/api.py:5 the endpoint passes the order to cancel',
                  'src/orders.py:2 cancel lets only an open order through'],
         'entry_points': CALLERS,
         'consumers': {'query': ['re:\\bstatus\\b'], 'places': [
             {'at': 'src/orders.py:2', 'effect': 'requested', 'why': 'The check the ticket widens.'},
             {'at': 'src/orders.py:3', 'effect': 'unchanged', 'why': 'Writes the cancelled status as before.'}]},
         'unverified': ['Clients of the public endpoint outside this repository.']}


class EvidenceRecordTests(unittest.TestCase):
    """A claim about code carries evidence the gate can check: cited lines exist and lists match their own search."""

    def changed(self, before=PROJECT, after=CHANGED):
        hunk, = [hunk for hunk in diff_hunks([('src/orders.py', before['src/orders.py'], after['src/orders.py'])],
                                             DEFAULT_PATTERNS)]
        return hunk, tracing.Corpus(after), tracing.Corpus(before)

    def test_a_hunk_names_the_existing_functions_it_changes_or_removes(self):
        two = 'def a():\n    return 1\n\n\ndef b():\n    return 2\n'
        for before, after, path, units in (
                (two, two.replace('return 1', 'return 3'), 'src/m.py', ['a']),
                (two, two + '\n\ndef c():\n    return 4\n', 'src/m.py', []),
                (two, 'def b():\n    return 2\n', 'src/m.py', ['a']),
                ('public int Count()\n{\n    return 1;\n}\n', 'public int Count()\n{\n    return 2;\n}\n', 'src/Orders.cs',
                 ['Count']),
                ('a = 1\n', 'a = 2\n', 'src/m.py', []),
                # A field of a class is no function: who reads it is the reviewer's check, not a callers list.
                ('public class Orders\n{\n    private int _limit = 1;\n\n    public int Count()\n    {\n        return 1;\n'
                 '    }\n}\n', 'public class Orders\n{\n    private int _limit = 2;\n\n    public int Count()\n    {\n'
                 '        return 1;\n    }\n}\n', 'src/Orders.cs', []),
                (two, two.replace('return 1', 'return 3'), 'tests/test_m.py', []),
                (None, two, 'src/new.py', []),
                ('{"limit": 1}\n', '{"limit": 2}\n', 'config/settings.json', [])):
            with self.subTest(path=path, after=after):
                self.assertEqual([unit for hunk in hunks_of(before, after, path) for unit in hunk['changed_units']], units)

    def test_a_changed_function_needs_every_caller_its_search_finds_with_the_effect_there(self):
        hunk, current, before = self.changed()
        self.assertEqual(hunk['changed_units'], ['cancel'])
        self.assertIn('without the list of its callers', justification.evidence_problems(None, hunk, IMPLEMENTS)[0])
        entry = {**IMPLEMENTS, 'callers': CALLERS}
        self.assertEqual(justification.evidence_problems(None, hunk, entry, current, before), [])
        regex = {**CALLERS, 'query': ['re:\\bcancel\\(']}
        self.assertEqual(justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': regex}, current, before), [])
        for callers, needle in (
                ({**CALLERS, 'places': CALLERS['places'][:1] + CALLERS['places'][2:]}, 'leaves out 1 place(s) its own '
                 'query finds (src/jobs.py:5)'),
                ({**CALLERS, 'places': [*CALLERS['places'], {'at': 'src/jobs.py:50', 'effect': 'unrelated', 'why': 'x'}]},
                 'cites lines that do not exist: src/jobs.py:50'),
                ({**CALLERS, 'query': ['expire(']}, 'does not search for what this hunk changes: include the name of cancel'),
                ({**CALLERS, 'places': [{**row, 'effect': 'changed'} if row['at'] == 'src/jobs.py:5' else row
                                        for row in CALLERS['places']]}, "callers outside the ticket's flow (src/jobs.py:5)")):
            with self.subTest(needle=needle):
                found = justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': callers}, current, before)
                self.assertTrue(any(needle in item for item in found), found)
        changed = {**CALLERS, 'places': [{**row, 'effect': 'changed'} for row in CALLERS['places']]}
        self.assertEqual(justification.evidence_problems(
            None, hunk, {**IMPLEMENTS, 'callers': changed, 'owner_approval': APPROVAL}, current, before), [])
        with patch.object(tracing, 'MAX_PLACES', 2):
            narrow = {**CALLERS, 'places': CALLERS['places'][:2]}
            found = justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': narrow}, current, before)
            self.assertIn('finds 3 places, more than 2', found[0])
            # Broad impact the owner approved is not listed place by place; the unverified note says so.
            broad = {**IMPLEMENTS, 'callers': {**narrow, 'unverified': 'Not listed one by one.', 'owner_approval': APPROVAL}}
            # An approval of something else on the entry does not cover broad impact.
            other = {**IMPLEMENTS, 'owner_approval': APPROVAL, 'callers': {**narrow, 'unverified': 'Not listed.'}}
            self.assertIn('finds 3 places, more than 2',
                          justification.evidence_problems(None, hunk, other, current, before)[0])
            self.assertEqual(justification.evidence_problems(None, hunk, broad, current, before), [])
            # That approval is reported with its place count and whether a captured prompt backs it.
            entries = {hunk['id']: broad}
            self.assertEqual(justification.approvals(None, [hunk], entries)[0]['categories'], ['broad callers'])
            self.assertIn('callers not listed one by one (3 places), broad impact approved by the owner (chat:owner-reply',
                          justification.broad_notes(None, entries, current)[0])
            self.assertIn('owner-asserted, not verified', justification.broad_notes(None, entries, current)[0])
        for callers, needle in (({**CALLERS, 'query': ['cancel_nothing(']}, 'does not search for what this hunk changes'),
                                ({**CALLERS, 'query': ['cancel(order, None)']}, 'finds no place')):
            with self.subTest(query=callers['query']):
                found = justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': callers}, current, before)
                self.assertTrue(any(needle in item for item in found), found)
        # A list that finds only the changed function itself names no caller; one too general to be about it is refused.
        own = {'query': ['def cancel('], 'places': [{'at': 'src/orders.py:1', 'effect': 'requested', 'why': 'Itself.'}]}
        found = justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': own}, current, before)
        self.assertTrue(any('finds only the changed code itself (src/orders.py:1)' in item for item in found), found)
        # A query for a line the change removed finds nothing now: only a removed function may leave no place.
        gone_line = {'query': ["== 'open'"], 'places': []}
        found = justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': gone_line}, current, before)
        self.assertTrue(any('finds no place in the current version' in item for item in found), found)
        self.assertEqual(justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': {
            **own, 'unverified': 'The scheduler calls it by name from its configuration.'}}, current, before), [])
        general = justification.evidence_problems(None, hunk, {**IMPLEMENTS, 'callers': {**CALLERS, 'query': ['re:.']}},
                                                  current, before)
        self.assertTrue(any('matches any text' in item for item in general), general)
        # Removing a function: no use is left in the current version, the base shows the search was about it.
        removed, = diff_hunks([('src/orders.py', ORDERS + '\n\ndef reopen(order):\n    return order\n', ORDERS)],
                              DEFAULT_PATTERNS)
        self.assertEqual(removed['changed_units'], ['reopen'])
        gone = {'query': ['reopen('], 'places': []}
        self.assertEqual(justification.evidence_problems(
            None, removed, {**IMPLEMENTS, 'callers': gone}, tracing.Corpus(CHANGED),
            tracing.Corpus({**CHANGED, 'src/orders.py': ORDERS + '\n\ndef reopen(order):\n    return order\n'})), [])
        # The removal covers searches for the removed function only, not another function the same hunk changes.
        both, = diff_hunks([('src/orders.py', ORDERS + '\n\ndef reopen(order):\n    return order\n',
                             CHANGED['src/orders.py'])], DEFAULT_PATTERNS)
        self.assertEqual((both['changed_units'], both['removed_units']), (['cancel', 'reopen'], ['reopen']))
        found = justification.evidence_problems(
            None, both, {**IMPLEMENTS, 'callers': {'query': ["== 'open'"], 'places': []}}, tracing.Corpus(CHANGED),
            tracing.Corpus({**PROJECT, 'src/orders.py': ORDERS + '\n\ndef reopen(order):\n    return order\n'}))
        self.assertTrue(any('finds no place in the current version' in item for item in found), found)
        with self.assertRaisesRegex(ValueError, 'owner_approval is prompt'):
            tracing.validate_enumeration({**CALLERS, 'owner_approval': ['yes']}, 'callers', approvable=True)
        spaced = tracing.Corpus({'docs/Release Notes.md': 'call cancel(order) on expiry\n'})
        self.assertEqual(tracing.enumeration_problems({'query': ['cancel('], 'places': [
            {'at': 'docs\\Release Notes.md:1', 'effect': 'unrelated', 'why': 'Prose.'}]}, 'callers', spaced), [])
        self.assertEqual(tracing.missing_citations('see https://api.example.com:8443 and src/api.py:5', current), [])

    def test_the_reviewers_own_searches_run_over_the_repository_and_send_misses_back(self):
        hunk, current, before = self.changed()
        lists = {'callers:' + hunk['id']: (CALLERS, 'current'), 'trace.consumers': (TRACE['consumers'], 'base')}

        def check(rows):
            with patch.object(justification, 'evidence_lists', return_value=lists), \
                    patch.object(sessions, '_payload', return_value={'evidence_check': rows}):
                return justification.evidence_check_problems(None, {}, 't', {'r': 1}, (current, before))
        rows = {'callers:' + hunk['id']: {'list': 'callers:' + hunk['id'], 'queries': ['re:\\bcancel\\('], 'missing': [],
                                          'verdict': 'complete', 'reason': 'Every call found.'},
                'trace.consumers': {'list': 'trace.consumers', 'queries': ['order.status'], 'missing': [],
                                    'verdict': 'complete', 'reason': 'Both uses found.'}}
        self.assertEqual(check(list(rows.values())), ([], []))
        callers = rows['callers:' + hunk['id']]
        again = ': add each with its effect and why, and verify again'
        for row, needle in (({**callers, 'queries': ['expire(']}, "the reviewer's search expire( finds (src/jobs.py:4)" + again),
                            ({**callers, 'missing': ['src/jobs.py:4 the expiry job defines its own entry']},
                             'places the reviewer names (src/jobs.py:4)' + again),
                            ({**callers, 'verdict': 'incomplete', 'reason': 'Calls through the job registry.'},
                             'judged incomplete by the independent review: Calls through the job registry.')):
            with self.subTest(needle=needle):
                blocked, _ = check([row, rows['trace.consumers']])
                self.assertTrue(any(needle in item for item in blocked), blocked)
        found = 'Evidence check: callers:' + hunk['id'] + " leaves out 1 place(s) the reviewer's search expire( finds (src/jobs.py:4)"
        for packet, verdict, blocks in (({'src/jobs.py': CHANGED['src/jobs.py']}, 'complete', False),
                                        ({'src/jobs.py': 'left out of this packet'}, 'complete', True),
                                        ({'src/jobs.py': CHANGED['src/jobs.py']}, 'incomplete', True)):
            with self.subTest(packet=packet, verdict=verdict), patch.object(justification, 'reviewed_files', return_value=packet):
                blocked, notes = check([{**callers, 'queries': ['expire('], 'verdict': verdict}, rows['trace.consumers']])
                self.assertEqual((found + again in blocked, notes), (blocks, [] if blocks else [
                    found + '; the reviewer judges the list complete']))
        odd = tracing.Corpus({'`a.md': 'cancel(order)\n'})
        self.assertTrue(all(justification._shows(odd.texts, odd, key) for key in odd.hits(['cancel('])))
        blocked, _ = check([rows['trace.consumers']])
        self.assertEqual(blocked, ['Evidence check: callers:' + hunk['id'] + ' was not checked by the independent '
                                   'review; run verification again'])
        blocked, notes = check([{**callers, 'queries': ['re:.']}, rows['trace.consumers']])
        self.assertEqual(blocked, [])
        self.assertIn('matches any text and was not run', notes[0])
        trace = {**rows['trace.consumers'], 'queries': ['expire(']}
        blocked, notes = check([callers, trace])
        self.assertEqual(blocked, [])
        self.assertEqual(notes, ["Evidence check: trace.consumers leaves out 1 place(s) the reviewer's search expire( finds "
                                 '(src/jobs.py:4); the reviewer judges the list complete'])
        blocked, notes = check([callers, {**trace, 'verdict': 'incomplete'}])
        revise = ': add each with `ase task revise`, then run `ase task run t` again'
        self.assertTrue(any("the reviewer's search expire( finds (src/jobs.py:4)" + revise in item for item in blocked), blocked)
        self.assertEqual((len(blocked), notes), (2, []))
        blocked, notes = check([callers, {**trace, 'missing': ['src/jobs.py:4 the expiry job']}])
        self.assertEqual(blocked, ['Evidence check: trace.consumers leaves out places the reviewer names (src/jobs.py:4)' + revise])
        # A trace place named as the packet shows the base copy counts; one that does not exist is reported.
        before_copy = {**rows['trace.consumers'], 'missing': ['_ase_before/src/api.py:5 the endpoint reads the status',
                                                              'src/api.py:90 a line that is not there']}
        blocked, notes = check([callers, before_copy])
        self.assertEqual(blocked, ['Evidence check: trace.consumers leaves out places the reviewer names (src/api.py:5)' + revise])
        self.assertIn('places the reviewer names that do not exist in the base version: src/api.py:90', notes[0])

    def test_cited_lines_of_a_search_record_must_exist_in_the_task_or_elsewhere_in_the_workspace(self):
        hunk, current, before = self.changed()
        with tempfile.TemporaryDirectory() as folder:
            store = type('Store', (), {'repo': Path(folder).resolve() / 'workspace'})
            (store.repo / 'src' / 'billing').mkdir(parents=True)
            for path in (store.repo / 'src' / 'billing' / 'states.py', store.repo.parent / 'outside.py'):
                path.write_text('OPEN = 1\n', encoding='utf-8')
            for cited, missing in (('src/api.py:5', False), ('src/api.py:40', True), ('src/billing/states.py:1', False),
                                   ('src/billing/states.py:9', True), ('../outside.py:1', True)):
                entry = {**IMPLEMENTS, 'callers': CALLERS, 'search': {**SEARCH, 'checked': [cited + ' the guard']}}
                with self.subTest(cited=cited):
                    self.assertEqual(justification.evidence_problems(store, hunk, entry, current, before),
                                     ['search checked cites lines that do not exist: ' + cited] if missing else [])

    def test_the_intent_trace_walks_the_path_and_lists_its_entry_points_and_consumers(self):
        justification.validate_intent({**INTENT, 'trace': TRACE})
        for trace, needle in (({key: value for key, value in TRACE.items() if key != 'unverified'}, 'or an empty list'),
                              ({**TRACE, 'path': ['the endpoint calls cancel']}, 'each citing path:line'),
                              ({**TRACE, 'entry_points': {**CALLERS, 'query': []}}, 'query lists 1 to'),
                              ({**TRACE, 'entry_points': {**CALLERS, 'query': ['re:(']}}, 'not a valid regular expression'),
                              ({**TRACE, 'consumers': {'query': ['x'], 'places': [{'at': 'src/a.py:1', 'effect': 'maybe',
                                                                                   'why': 'x'}]}}, 'effect is one of'),
                              ({**TRACE, 'consumers': {'query': ['x'], 'places': [CALLERS['places'][0]] * 2}}, 'unique')):
            with self.subTest(needle=needle), self.assertRaisesRegex(ValueError, needle):
                justification.validate_intent({**INTENT, 'trace': trace})
        with self.assertRaisesRegex(ValueError, 'intent.trace is required'):
            justification.require_trace(INTENT)
        before, current = tracing.Corpus(PROJECT), tracing.Corpus(CHANGED)
        self.assertEqual(justification.trace_problems({**INTENT, 'trace': TRACE}, before, current, {'src/orders.py'}), [])
        empty = {**TRACE, 'consumers': {'query': ['refund('], 'places': []}}
        self.assertEqual(justification.trace_problems({**INTENT, 'trace': empty}, before, current),
                         ['Change justification: intent.trace consumers query finds no place in any version: search for text '
                          "that is there, or, when nothing uses the result yet, say so in the list's own unverified"])
        new = {**empty, 'consumers': {**empty['consumers'], 'unverified': 'A new function; nothing calls it yet.'}}
        self.assertEqual(justification.trace_problems({**INTENT, 'trace': new}, before, current), [])
        for field, value in (('entry_points', new['consumers']), ('consumers', {**new['consumers'], 'places': CALLERS['places']})):
            with self.subTest(field=field):
                self.assertIn('a list of nothing proves nothing',
                              justification.trace_problems({**INTENT, 'trace': {**TRACE, field: value}}, before, current)[0])
        saved = {**INTENT, 'trace': TRACE, 'pattern': 'src/none.py:7 named before patterns were checked'}
        self.assertEqual(justification.trace_problems(saved, before, current, {'src/orders.py'}), [])
        self.assertIn('does not reach the code the diff changes',
                      justification.trace_problems({**INTENT, 'trace': TRACE}, before, current, {'src/billing.py'})[0])
        broken = {**TRACE, 'path': ['src/api.py:9 the endpoint'], 'entry_points': {**CALLERS, 'places': CALLERS['places'][:2]}}
        found = justification.trace_problems({**INTENT, 'trace': broken}, before, current)
        self.assertEqual(found, ['Change justification: intent.trace path cites lines that do not exist: src/api.py:9',
                                 'Change justification: intent.trace entry_points leaves out 1 place(s) its own query '
                                 'finds (src/orders.py:1): give each its effect and why (unrelated when the match is '
                                 'not a use of the traced code)'])

    def test_shared_code_changes_only_after_the_change_at_the_requesting_place_is_weighed(self):
        def intent(**row):
            return {**INTENT, 'trace': TRACE, 'requirements': [{'id': 'R1', 'text': 'Cancel a held order.', **row}]}
        reason = 'src/api.py:5 could cancel the held order itself, but the batch job at src/orders.py:1 would still refuse it.'
        for category in ('shared_files', 'signatures'):
            with self.subTest(category=category), self.assertRaisesRegex(ValueError, 'R1 changes shared code'):
                justification.require_in_place(intent(changes=[category]))
        for plan in (intent(), intent(changes=['messages']), intent(changes=['signatures'], in_place=reason)):
            justification.require_in_place(justification.validate_intent(plan))
        for value, needle in (('Nothing smaller fits.', 'citing|cites the place'), ('', 'bounded'), (['x'], 'bounded')):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, needle):
                justification.validate_intent(intent(changes=['shared_files'], in_place=value))
        before, current = tracing.Corpus(PROJECT), tracing.Corpus(CHANGED)
        accepted = intent(changes=['signatures'], in_place=reason)
        self.assertEqual(justification.trace_problems(accepted, before, current, {'src/orders.py'}), [])
        self.assertEqual(justification.trace_problems(intent(changes=['signatures'], in_place='src/api.py:90 is enough'),
                                                      before, current),
                         ['Change justification: intent in_place cites lines that do not exist: src/api.py:90'])
        self.assertEqual(justification.shared_code_notes(accepted), ['R1 changes signatures; in place: ' + reason])
        self.assertEqual(justification.shared_code_notes(intent(changes=['messages'])), [])

    def test_the_review_receives_the_in_place_record_and_an_old_contract_stays_valid_but_unverified(self):
        old = {**INTENT, 'trace': TRACE, 'requirements': [{'id': 'R1', 'text': 'Cancel.', 'changes': ['shared_files']}]}
        new = {**old, 'requirements': [{**old['requirements'][0], 'in_place': 'src/api.py:5 cannot reach the job.'}]}
        justification.validate_intent(old)
        self.assertIn('R1 changes shared code with no in_place record', justification.unverified(old, {})[1])
        self.assertEqual(len(justification.unverified(new, {})), 1)
        packets = []
        for intent in (old, new):
            contract = {**packet_contract('ev'), 'change_justification': dict(justification.POLICY), 'intent': intent}
            with patch.object(justification, 'ledger', return_value={'version': 1, 'entries': []}):
                packets.append(json.loads(justification.evidence_file(None, contract, 'ev')['content']))
        self.assertNotIn('in_place', packets[0])
        self.assertNotIn('in_place', packets[0]['note'])
        self.assertEqual(packets[1]['in_place'], {'R1': 'src/api.py:5 cannot reach the job.'})
        self.assertIn('look yourself for a change at the place', packets[1]['note'])

    def test_what_was_not_checked_is_listed_and_a_missing_trace_is_named(self):
        self.assertEqual(justification.unverified(INTENT, {}), [justification.LEGACY_TRACE])
        entries = {'src/orders.py#1': {'callers': {**CALLERS, 'unverified': 'Callers through the job registry.'}}}
        self.assertEqual(justification.unverified({**INTENT, 'trace': TRACE}, entries),
                         ['Clients of the public endpoint outside this repository.',
                          'src/orders.py#1: Callers through the job registry.'])

    def test_the_gate_search_reads_text_files_and_skips_binary_and_large_ones(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for path, content in PROJECT.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(content, encoding='utf-8', newline='\n')
            (root / 'logo.png').write_bytes(b'\x89PNG\0cancel(')
            (root / 'big.js').write_text('cancel(order)\n' * 10, encoding='utf-8')
            with patch.object(tracing, 'MAX_FILE_BYTES', 120):
                corpus = tracing.read_corpus(root, sorted([*PROJECT, 'logo.png', 'big.js', 'missing.py']),
                                             {'src/jobs.py': None})
                corpus.texts  # Files are read on first use.
        self.assertEqual(corpus.hits(['cancel(']), ['src/api.py:5', 'src/orders.py:1'])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / 'proc.sql').write_bytes('select 1\r\nexec cancel(1)\r\n'.encode('utf-16'))
            (Path(folder) / 'bare.sql').write_bytes('exec cancel(2)\r\n'.encode('utf-16-le'))
            self.assertEqual(tracing.read_corpus(Path(folder), ['bare.sql', 'proc.sql']).hits(['cancel(']),
                             ['bare.sql:1', 'proc.sql:2'])
        spaced = tracing.Corpus({'docs/Release Notes.md': 'a\nb\n', 'Dockerfile': 'FROM base\nRUN make\n'})
        self.assertEqual(tracing.missing_citations('see `docs/Release Notes.md:2` and `Dockerfile:2`, `Dockerfile:9`',
                                                   spaced), ['Dockerfile:9'])
        with self.assertRaisesRegex(ValueError, 'repeats a repeated group'):
            tracing.validate_enumeration({'query': ['re:(\\w+\\s?)+$'], 'places': []}, 'callers')
        for pattern in (r'((\w+)\s?)+$', r'(a{1,3})+b', r'(?:\w+\.)+cancel\('):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, 'repeats a repeated group'):
                tracing.validate_enumeration({'query': ['re:' + pattern], 'places': []}, 'callers')
        tracing.validate_enumeration({'query': [r're:\bcancel\(', 're:(open|held)+'], 'places': []}, 'callers')
        self.assertEqual(corpus.hits(['re:^from ']), ['src/api.py:1'])
        # A regular expression reads the start of a long line only; a literal reads all of it.
        long_line = tracing.Corpus({'app.min.js': 'x' * (tracing.MAX_PATTERN_LINE + 10) + 'cancel(1)'})
        self.assertEqual((long_line.hits(['re:cancel\\(']), long_line.hits(['cancel('])), ([], ['app.min.js:1']))
        self.assertEqual(corpus.skipped, ['big.js'])
        self.assertTrue(corpus.exists('src/orders.py', 4) and not corpus.exists('src/orders.py', 5))

    def test_an_answer_to_a_ticket_author_question_needs_cited_evidence(self):
        class Store:
            db = None
        row = {'question': 1, 'answer': 'The ticket asks for it.', 'grounds': 'R1'}
        with patch.object(sessions, 'read_record', return_value={'payload': {'r': 1}}):
            for answer, needle in ((row, 'answer, grounds and evidence'), ({**row, 'evidence': []}, 'evidence lists'),
                                   ({**row, 'evidence': ['the guard already handles it']}, 'evidence lists')):
                with self.subTest(answer=answer), self.assertRaisesRegex(ValueError, needle):
                    sessions.record_answers(Store(), 't', None, {'answers': [answer]})


class ConventionCheckTests(unittest.TestCase):
    """Comments, code in another language held in a string, and a change to a project's shape, read from the diff."""

    def test_an_added_code_comment_is_found_and_no_ledger_approval_lifts_it(self):
        for path, before, after, flagged in (
                ('src/Orders/OrderService.cs', 'int Total() {\n    return Sum();\n}\n',
                 'int Total() {\n    // Sums the open orders only.\n    return Sum();\n}\n', ['// Sums the open orders only.']),
                ('src/Orders/Order.cs', 'public class Order\n{\n}\n',
                 'public class Order\n{\n    /// <summary>The paid total.</summary>\n    public decimal Paid { get; init; }\n}\n',
                 ['/// <summary>The paid total.</summary>']),
                ('web/orders.service.ts', 'load() {\n  return this.http.get(url);\n}\n',
                 'load() {\n  /* cached by the interceptor */\n  return this.http.get(url);\n}\n',
                 ['/* cached by the interceptor */']),
                ('src/orders.py', 'def total(orders):\n    return sum(orders)\n',
                 'def total(orders):\n    # open orders only\n    return sum(orders)\n', ['# open orders only']),
                ('web/orders.component.html', '<ul>\n</ul>\n', '<ul>\n  <!-- one row per order -->\n</ul>\n',
                 ['<!-- one row per order -->']),
                ('db/orders.sql', 'SELECT 1;\n', '-- totals per customer\nSELECT 1;\n', ['-- totals per customer']),
                # Commented-out code is a comment too.
                ('src/orders.py', 'def total(orders):\n    log(orders)\n    return sum(orders)\n',
                 'def total(orders):\n    # log(orders)\n    return sum(orders)\n', ['# log(orders)']),
                # Code that holds the characters is no comment: a URL, a preprocessor line, a shebang, a decrement.
                ('src/Orders/Client.cs', 'var a = 1;\n', 'var a = 1;\nvar url = "https://example.test/orders";\n', []),
                ('src/Orders/Client.cs', 'var a = 1;\n', 'var a = 1;\n#region Paging\n#endregion\n', []),
                ('scripts/run.py', None, '#!/usr/bin/env python3\nprint(1)\n', []),
                ('src/count.ts', 'let n = 1;\n', 'let n = 1;\nn--;\n', []),
                ('src/orders.py', 'def total(orders):\n    # sum of all orders\n    return sum(orders)\n',
                 'def total(orders):\n    # sum of the open orders\n    return sum(o for o in orders if o.open)\n',
                 ['# sum of the open orders']),
                ('src/orders.py', 'def total(orders):\n    # sum of all open orders\n    return sum(orders)\n',
                 'def total(orders):\n    # sum of open orders\n    return sum(o for o in orders if o.open)\n', []),
                ('src/orders.py', 'def a():\n    # keep\n    return 1\n', 'def a():\n    if x:\n        # keep\n        return 1\n', []),
                # Arrange/Act/Assert markers in tests, generated code, documentation and configuration.
                ('tests/OrderTests.cs', 'void T() {\n}\n', 'void T() {\n    // Arrange\n    var o = new Order();\n'
                 '    // Act\n    o.Pay();\n    // Assert\n    Assert.True(o.Paid);\n}\n', []),
                ('src/Migrations/20240101_AddPaid.cs', None, '/// <inheritdoc />\npublic partial class AddPaid { }\n', []),
                ('src/Orders/Order.Designer.cs', None, '// <auto-generated />\npartial class Order { }\n', []),
                ('docs/orders.md', 'Orders\n', 'Orders\n# Totals\n', []),
                ('config/app.yaml', 'a: 1\n', 'a: 1\n# the paging size\nb: 2\n', []),
                # Comment lines a tool reads are code for that tool: build constraints, pragmas, encodings, markers.
                ('cmd/run.go', None, '//go:build linux\n\npackage main\n', []),
                ('cmd/names.go', None, '// Code generated by a generator. DO NOT EDIT.\n// names\npackage main\n', []),
                ('web/app.ts', 'let a = 1;\n', 'let a = 1;\n// @ts-expect-error\nlet b: number = "x";\n', []),
                ('web/app.ts', 'let a = 1;\n', 'let a = 1;\n// eslint-disable-next-line no-console\nconsole.log(a);\n', []),
                ('web/types.d.ts', None, '/// <reference types="node" />\nexport {};\n', []),
                ('src/orders.py', None, '# -*- coding: utf-8 -*-\nx = 1\n', []),
                ('src/orders.py', 'x = 1\n', 'x = 1\ny = f()  \n# type: ignore\nz = 2  \n# pragma: no cover\n', []),
                ('lib/order.rb', None, '# frozen_string_literal: true\nclass Order; end\n', []),
                ('scripts/run.ps1', None, '#Requires -Version 7\n#region Setup\n$a = 1\n#endregion\n', []),
                ('tests/test_orders.py', 'def test_a():\n    pass\n',
                 'def test_a():\n    # Given an order\n    order = 1\n    # When paid\n    # Then it is closed\n', []),
                ('web/app.ts', 'let a = 1;\n', 'let a = 1;\n// #region Paging\nlet b = 2;\n// #endregion\n', []),
                ('ios/List.swift', 'let a = 1\n', 'let a = 1\n// MARK: - Helpers\nlet b = 2\n', []),
                ('src/scan.cpp', 'int a;\n', 'int a;\nint b; \n// NOLINTNEXTLINE\nint c;\n', []),
                ('web/app.css', '.a {}\n', '.a {}\n/* stylelint-disable */\n.b {}\n', []),
                ('web/app.test.ts', None, '/** @jest-environment jsdom */\nit("a", () => {});\n', []),
                # Prose that starts with a pragma's word is prose; a marker inside a doc comment marks no file.
                ('src/fees.py', 'x = 1\n', 'x = 1\n# type of order decides the fee\ny = fee(x)\n',
                 ['# type of order decides the fee']),
                ('src/tax.py', 'x = 1\n', 'x = 1\n# Requires a paid order before refund\ny = tax(x)\n',
                 ['# Requires a paid order before refund']),
                ('web/tax.ts', 'let a = 1;\n', 'let a = 1;\n// region lookup falls back to the default\nlet b = a;\n',
                 ['// region lookup falls back to the default']),
                ('web/tax.ts', 'let a = 1;\n', 'let a = 1;\n// Code generated totals are cached here\nlet b = a;\n',
                 ['// Code generated totals are cached here']),
                ('src/Orders/Order.cs', 'class O {\n}\n', 'class O {\n    /** Id @generated by the database */\n'
                 '    int Id;\n}\n', ['/** Id @generated by the database */']),
                # A folder that only names migration in a package path holds hand-written code.
                ('internal/migrate/runner.go', 'package migrate\n', 'package migrate\n// runs pending steps\nfunc run() {}\n',
                 ['// runs pending steps'])):
            with self.subTest(path=path, after=after):
                found, _ = comments.added([(path, before, after)], PATTERNS)
                self.assertEqual([row['text'] for row in found], flagged)
                hunk, = hunks_of(before, after, path, PATTERNS)
                approved = problems(hunk, {**IMPLEMENTS, 'owner_approval': APPROVAL})
                self.assertFalse(any('comment' in item for item in approved), approved)

    def test_a_comment_that_only_moved_is_no_new_comment(self):
        method = 'def a():\n    # explains a\n    return 1\n'
        filler = ''.join(f'x{number} = {number}\n' for number in range(20))

        def texts(files):
            return [row['text'] for row in comments.added(files, PATTERNS)[0]]
        # Moved below twenty unchanged lines of the same file.
        self.assertEqual(texts([('src/orders.py', method + filler, filler + method)]), [])
        # Moved with its type to another file.
        self.assertEqual(texts([('src/a.py', method + 'b = 2\n', 'b = 2\n'), ('src/moved.py', None, method)]), [])
        # A line removed from documentation is no comment that moved.
        self.assertEqual(texts([('README.md', '# Usage\nRun it.\n', 'Run it.\n'),
                                ('scripts/run.py', 'x = 1\n', 'x = 1\n# Usage\ny = 2\n')]), ['# Usage'])
        # A new comment beside a moved one is still new.
        self.assertEqual(texts([('src/a.py', method + 'b = 2\n', 'b = 2\n'),
                                ('src/moved.py', None, method + '# a new note\n')]), ['# a new note'])

    def test_a_project_can_turn_a_convention_check_off(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / '.devframework' / 'config.toml'
            config.parent.mkdir()
            config.write_text('[change_justification]\nhash_comments = []\nembedded_code = []\n', encoding='utf-8')
            patterns = load_patterns(folder)
            after = 'x = 1\n# why x\nSQL = """\nSELECT a\nFROM b\n"""\n'
            hunk, = hunks_of('x = 1\n', after, patterns=patterns)
            self.assertEqual((comments.added([('src/feature.py', 'x = 1\n', after)], patterns), hunk['embedded_code']),
                             (([], []), []))

    def test_code_in_another_language_held_in_a_string_needs_a_search_record(self):
        query = ('public Task<int> Count() => _db.QueryAsync<int>(@"\n    SELECT COUNT(*)\n    FROM Orders\n'
                 '    WHERE Paid = 1");\n')
        for path, before, after, flagged in (
                ('src/Orders/OrderRepository.cs', 'class R {\n}\n', 'class R {\n' + query + '}\n', True),
                ('src/report.py', 'x = 1\n', 'x = 1\nSQL = """\nSELECT name\nFROM customers\nWHERE active = 1\n"""\n', True),
                ('web/badge.ts', 'const a = 1;\n',
                 'const a = 1;\nconst style = `\n  .badge {\n    font-size: 12px;\n    background-color: #eee;\n  }\n`;\n', True),
                ('src/Mail/Body.cs', 'class B {\n}\n',
                 'class B {\n    const string Html = @"\n<table>\n  <tr><td>{0}</td></tr>\n</table>";\n}\n', True),
                # One line, a file of that language, a migration, a test and plain code are not flagged.
                ('src/Orders/OrderRepository.cs', 'class R {\n}\n',
                 'class R {\n    const string Sql =\n        "SELECT COUNT(*) FROM Orders WHERE Paid = 1";\n}\n', False),
                ('db/report.sql', None, 'SELECT name\nFROM customers\nWHERE active = 1;\n', False),
                ('web/badge.component.html', None, '<table>\n  <tr><td>{{ name }}</td></tr>\n</table>\n', False),
                ('src/Migrations/20240101_Paid.cs', None,
                 'migrationBuilder.Sql(@"\nUPDATE Orders\nSET Paid = 0\nWHERE Paid IS NULL");\n', False),
                ('tests/test_report.py', None, 'SQL = """\nSELECT name\nFROM customers\n"""\n', False),
                ('web/order.ts', 'x;\n', 'x;\nexport interface Order {\n  id: number;\n  total: number;\n}\n', False),
                # A container build, configuration, a template file and a schema migration hold their own language.
                ('Dockerfile', 'FROM node:20\n', 'FROM node:22 AS build\nRUN npm ci\nFROM nginx:1.27\n', False),
                ('deploy/app.yaml', 'a: 1\n', 'a: 1\nquery: |\n  SELECT name\n  FROM customers\n', False),
                ('views/orders.php', None, '<table>\n  <tr><td><?= $name ?></td></tr>\n</table>\n', False),
                ('src/Repository/OrderRepository.php', '<?php\n',
                 '<?php\n$sql = "\n  SELECT id\n  FROM orders\n  WHERE paid = 0";\n', True),
                ('templates/mail.j2', None, '<table>\n  <tr><td>{{ name }}</td></tr>\n</table>\n', False),
                ('db/migrate/20240101_paid.rb', None, 'execute <<~SQL\n  UPDATE orders\n  SET paid = 0\nSQL\n', False),
                # Keys named like SQL words, markup inside a doc comment and a comparison are no other language.
                ('web/actions.ts', 'x;\n', "x;\nconst Actions = {\n  SELECT: 'select',\n  UPDATE: 'update',\n  "
                 "DELETE: 'delete',\n};\n", False),
                ('src/Orders/Order.java', 'class O {\n}\n', 'class O {\n    /**\n     * <p>One order.</p>\n'
                 '     * <p>Paid or open.</p>\n     */\n    int id;\n}\n', False),
                ('web/scan.js', 'x;\n', 'x;\nfor(i=0;i<p.length;i++){if(a>b){c()}}\nfor(j=0;j<p.size;j++){if(a>b){d()}}\n',
                 False)):
            with self.subTest(path=path, after=after):
                hunk, = hunks_of(before, after, path, PATTERNS)
                self.assertEqual(bool(hunk['embedded_code']), flagged, hunk['embedded_code'])
                found = problems(hunk, IMPLEMENTS)
                self.assertEqual(any('code in another language' in item and 'without a valid search record' in item
                                     for item in found), flagged, found)
                if flagged:
                    self.assertEqual(problems(hunk, {**IMPLEMENTS, 'search': SEARCH}), [])

    def test_a_change_to_a_projects_shape_needs_an_implements_chain(self):
        project = '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup>\n    <TargetFramework>net8.0</TargetFramework>\n'
        for path, before, after, flagged in (
                ('src/Infrastructure/Infrastructure.csproj', project + '  </PropertyGroup>\n</Project>\n',
                 project.replace('Microsoft.NET.Sdk"', 'Microsoft.NET.Sdk.Web"') + '  </PropertyGroup>\n</Project>\n', True),
                ('src/Infrastructure/Infrastructure.csproj', project + '  </PropertyGroup>\n</Project>\n',
                 project.replace('net8.0', 'net9.0') + '  </PropertyGroup>\n</Project>\n', True),
                ('src/Infrastructure/Infrastructure.csproj', project + '  </PropertyGroup>\n</Project>\n',
                 project + '  </PropertyGroup>\n  <ItemGroup>\n    <FrameworkReference Include="Microsoft.AspNetCore.App" />\n'
                 '  </ItemGroup>\n</Project>\n', True),
                ('src/Core/Core.csproj', project + '  </PropertyGroup>\n</Project>\n',
                 project + '  </PropertyGroup>\n  <ItemGroup>\n    <InternalsVisibleTo Include="Shop.Web" />\n'
                 '  </ItemGroup>\n</Project>\n', True),
                ('src/Core/AssemblyInfo.cs', 'using System;\n', 'using System;\n[assembly: InternalsVisibleTo("Shop.Web")]\n', True),
                ('src/Core/Core.csproj', project + '  </PropertyGroup>\n</Project>\n',
                 project + '    <TargetFramework Condition="\'$(Os)\' == \'win\'">net8.0-windows</TargetFramework>\n'
                 '  </PropertyGroup>\n</Project>\n', True),
                # Test support and benchmarks are tests' assemblies; documentation only mentions a setting.
                ('src/Core/AssemblyInfo.cs', 'using System;\n',
                 'using System;\n[assembly: InternalsVisibleTo("Shop.Core.Testing")]\n[assembly: InternalsVisibleTo("Shop.Benchmarks")]\n',
                 False),
                ('docs/upgrade.md', 'Upgrade\n', 'Upgrade\nSet `<TargetFramework>net9.0</TargetFramework>` in each project.\n', False),
                # Internals for a test assembly, or a package added, keep the project's shape.
                ('src/Core/Core.csproj', project + '  </PropertyGroup>\n</Project>\n',
                 project + '  </PropertyGroup>\n  <ItemGroup>\n    <InternalsVisibleTo Include="Shop.Core.UnitTests" />\n'
                 '  </ItemGroup>\n</Project>\n', False),
                ('src/Core/Core.csproj', project + '  </PropertyGroup>\n</Project>\n',
                 project + '  </PropertyGroup>\n  <ItemGroup>\n    <PackageReference Include="Shop.Retry" Version="8.0.0" />\n'
                 '  </ItemGroup>\n</Project>\n', False)):
            with self.subTest(after=after):
                hunks = hunks_of(before, after, path, PATTERNS)
                self.assertEqual(any('project_shape' in hunk['structural'] for hunk in hunks), flagged)
                for hunk in hunks:
                    found = problems(hunk, {'reason': 'while here', 'why': 'Lets the web project render views.'})
                    self.assertEqual(any("a change to the project's shape" in item for item in found),
                                     'project_shape' in hunk['structural'], found)
                    self.assertFalse(any("project's shape" in item for item in problems(hunk, IMPLEMENTS)))


class SessionSchemaTests(unittest.TestCase):
    def test_blind_schema_requires_one_judgment_per_hunk_and_the_lead_at_most_five_questions(self):
        base = {'type': 'object', 'properties': {'findings': {}}, 'required': ['findings']}
        blind = sessions.schema(base, sessions.BLIND, ['a#1', 'b#2'], ['R1'])
        rows = blind['properties']['hunk_justifications']
        self.assertEqual((rows['minItems'], rows['maxItems']), (2, 2))
        self.assertEqual(rows['items']['properties']['justification']['enum'], ['R1', sessions.CANNOT_JUSTIFY])
        author = sessions.schema(base, sessions.AUTHOR, ['a#1'], ['R1'])
        self.assertEqual(author['properties']['author_questions']['maxItems'], sessions.MAX_QUESTIONS)
        things = [{'hunk': 'a#1', 'kind': 'types', 'line': 'class A'}]
        complexity = sessions.schema(base, sessions.COMPLEXITY, ['a#1'], ['R1'], things)
        self.assertNotIn('existing_mechanisms', complexity['properties'])
        self.assertIn('workarounds', complexity['required'])
        self.assertEqual(base['required'], ['findings'])
        self.assertIn('elsewhere', rows['items']['required'])
        self.assertEqual(rows['items']['properties']['expected_elsewhere'], {'type': 'boolean'})
        gaps = complexity['properties']['pattern_gaps']
        self.assertIn('pattern_gaps', complexity['required'])
        self.assertEqual(gaps['items']['properties']['kind']['enum'], list(sessions.PATTERN_GAPS))
        self.assertEqual(gaps['items']['required'], ['hunk_id', 'kind', 'pattern', 'reason'])

    def test_every_validator_asks_where_the_codebase_handles_the_concern(self):
        for purpose in sessions.PURPOSES:
            with self.subTest(purpose=purpose):
                self.assertIn(sessions.ELSEWHERE, sessions.INSTRUCTIONS[purpose])
                self.assertIn(sessions.IN_PLACE, sessions.INSTRUCTIONS[purpose])
                self.assertIn('path:line', sessions.INSTRUCTIONS[purpose])

    def test_blind_reader_places_a_hunk_elsewhere_only_with_a_cited_pattern(self):
        hunk, = hunks_of('LIMIT = 10\n', 'LIMIT = 20\n', 'src/app/upload.ts')
        entries = {hunk['id']: {'hunk': hunk['id'], **IMPLEMENTS}}

        def judged(elsewhere, expected=True, approval=None):
            row = {'hunk_id': hunk['id'], 'justification': 'R1', 'behaviour_changing': True, 'categories': [],
                   'reason': 'r', 'expected_elsewhere': expected, 'elsewhere': elsewhere}
            current = {key: {**entry, **({'owner_approval': approval} if approval else {})} for key, entry in entries.items()}
            with patch.object(sessions, '_payload', return_value={'hunk_justifications': [row]}):
                return sessions.blind_gate({'intent': INTENT}, current, [hunk], {})

        cited = 'src/Options/UploadOptions.cs:7 holds every upload limit; the client reads it from settings.'
        self.assertEqual(judged('', expected=False), [])
        self.assertEqual(judged('The limit belongs in configuration.'), [])
        self.assertEqual(judged('Keep the ratio at 1.5:1 like the others.'), [])
        found = judged(cited)
        self.assertEqual(len(found), 1)
        self.assertIn('src/Options/UploadOptions.cs:7', found[0])
        # A "no" that cites the inline precedent it follows is not a finding.
        self.assertEqual(judged('No: src/digest.py:7 and src/feed.py:2 filter inline, so this is in place.', expected=False), [])
        self.assertEqual(judged(cited, approval=APPROVAL), [])
        legacy = {'hunk_id': hunk['id'], 'justification': 'R1', 'behaviour_changing': True, 'categories': [], 'reason': 'r'}
        with patch.object(sessions, '_payload', return_value={'hunk_justifications': [legacy, {**legacy, 'elsewhere': cited}]}):
            self.assertEqual(sessions.blind_gate({'intent': INTENT}, entries, [hunk], {}), [])

    def test_complexity_pattern_gap_needs_a_cited_pattern_and_the_owner_can_decide_it(self):
        gap = {'hunk_id': 'a#1', 'kind': sessions.PATTERN_GAPS[1], 'reason': 'Only the dialog checks the limit.'}
        payload = {'existing_alternatives': [], 'workarounds': [],
                   'pattern_gaps': [{**gap, 'pattern': 'The server validates such rules.'},
                                    {**gap, 'pattern': 'src/Api/UploadsController.cs:31 rejects oversized batches'}]}
        with patch.object(sessions, '_payload', return_value=payload):
            found, noted = sessions.complexity_gate({}, [])
        self.assertEqual((len(found), noted), (1, []))
        self.assertIn('UploadsController.cs:31', found[0])
        self.assertIn(sessions.PATTERN_GAPS[1], found[0])
        entries = {'a#1': {'hunk': 'a#1', 'reason': 'implements:R1', 'why': 'w', 'owner_approval': APPROVAL}}
        with patch.object(sessions, '_payload', return_value=payload):
            found, noted = sessions.complexity_gate({}, [], entries, None)
        self.assertEqual((found, len(noted)), ([], 1))

    def test_packet_carries_ticket_and_intent_but_withholds_plan_and_ledger(self):
        logical = {'requirements': ['plan text'], 'coverage': {'included': []},
                   'files': [{'path': 'src/a.py', 'content': 'x', 'sha256': 's'},
                             {'path': '_ase_context/contract.json', 'content': '{}', 'sha256': 's'},
                             {'path': '_ase_context/source_changes.json', 'content': '{}', 'sha256': 's'}]}
        view = sessions.packet(logical, {'request': 'Ticket text.', 'intent': INTENT})
        self.assertEqual(view['requirements'][0], 'Ticket text.')
        self.assertIn('R1: Saving a draft shows a clear message.', view['requirements'])
        self.assertEqual({row['path'] for row in view['files']}, {'src/a.py', '_ase_context/source_changes.json'})
        self.assertEqual(view['coverage']['blind'], sessions.WITHHELD)


if __name__ == '__main__':
    unittest.main()


from test_review_packet import PacketFixture, contract as packet_contract  # noqa: E402
import test_review_packet  # noqa: E402

PROVIDER = test_review_packet.PROVIDER.replace(
    " payload = {'findings':findings,'summary':'Protocol-only boundary fixture for ' + part + ', not semantic review'}\n",
    " payload = {'findings':findings,'summary':'Protocol-only boundary fixture for ' + part + ', not semantic review'}\n"
    " purpose = request['handoff'].get('purpose')\n"
    " if purpose == 'blind_justification':\n"
    "  payload['hunk_justifications'] = [{'hunk_id': row['id'], 'justification': 'R1', 'behaviour_changing': True,\n"
    "   'categories': [], 'reason': 'The rename the ticket asks for.', 'expected_elsewhere': False, 'elsewhere': ''}\n"
    "   for row in request['handoff']['hunks']]\n"
    " if purpose == 'ticket_author_view':\n"
    "  payload['author_questions'] = [{'hunk_id': request['handoff']['hunks'][0]['id'], 'question': 'Why this file?'}]\n"
    " if request['handoff'].get('evidence_lists'):\n"
    "  payload['evidence_check'] = [{'list': name, 'queries': ['new_helper('], 'missing': [], 'verdict': 'complete',\n"
    "   'reason': 'Scripted protocol fixture, not a semantic check.'} for name in request['handoff']['evidence_lists']]\n"
    " if purpose == 'complexity_review':\n"
    "  payload.update(existing_alternatives=[], workarounds=[], pattern_gaps=[], rejected_simplifications=[])\n")
# Review format v2 replies; the ticket-author view also lists what it could not verify.
NOTING_PROVIDER = PROVIDER + (
    " payload.update(inspected=['src/svc'], limits=[], unverified_material=(\n"
    "  ['callers outside the repository'] if purpose == 'ticket_author_view' else []))\n")
# The whole-task review reports a P1 while the marker exists, then closes it as fixed in the change evidence.
CLOSING_PROVIDER = PROVIDER + (
    " history = request['handoff'].get('finding_history') or []\n"
    " mixed = pathlib.Path('mixed').exists()\n"
    " repeat_whole = pathlib.Path('repeat-whole').exists()\n"
    " if not purpose and part == 'whole':\n"
    "  if pathlib.Path('p1-whole').exists():\n"
    "   payload['findings'] = [{'severity': 'P1', 'path': 'src/svc/alpha/m000.py', 'line': 11,\n"
    "    'message': 'The ledger leaves out a caller.'}]\n"
    "   if mixed:\n"
    "    payload['findings'].append({**payload['findings'][0], 'message': 'Another call lacks a check.'})\n"
    "  for item in (payload['findings'] if history else []):\n"
    "   item['same_finding_id'] = ''\n"
    "  opened = [row['id'] for row in history if row['status'] == 'OPEN']\n"
    "  if opened:\n"
    "   payload['finding_followup'] = [{'id': key, 'outcome': 'FIXED', 'source': '_ase_context/change_evidence.json',\n"
    "    'evidence': 'The ledger now explains every caller.'} for key in opened]\n"
    "   for item in payload['finding_followup']:\n"
    "    if any(row['id'] == item['id'] and row['finding']['message'].startswith('Additional') for row in history):\n"
    "     item.update(outcome='UNVERIFIED', source='', evidence='No evidence for this caller.')\n"
    "   if mixed:\n"
    "    for item in payload['finding_followup']:\n"
    "     if any(row['id'] == item['id'] and row['finding']['message'].startswith('Another') for row in history):\n"
    "      item['outcome'] = 'UNVERIFIED'\n"
    "   if pathlib.Path('uncertain').exists():\n"
    "    payload['finding_followup'][0]['outcome'] = 'UNVERIFIED'\n"
    "   if pathlib.Path('relocate').exists():\n"
    "    payload['findings'] = [{**history[0]['finding'], 'same_finding_id': opened[0],\n"
    "      'path': pathlib.Path('relocate').read_text(encoding='utf-8')}]\n"
    "    payload['finding_followup'][0]['outcome'] = 'UNVERIFIED'\n"
    "   if repeat_whole:\n"
    "    repeated = next(row for row in history if row['finding']['message'].startswith('The ledger'))\n"
    "    payload['findings'] = [{**repeated['finding'], 'same_finding_id': repeated['id']}]\n"
    "    payload['findings'].append({**repeated['finding'], 'same_finding_id': '', 'message': 'Additional caller is missing.'})\n"
    "    for item in payload['finding_followup']:\n"
    "     if item['id'] == repeated['id']: item['outcome'] = 'STILL_OPEN'\n"
    "     else: item.update(outcome='FIXED', source='absent.txt')\n"
    "   if pathlib.Path('standalone').exists():\n"
    "    previous = next(row for row in history if row['finding']['message'].startswith('Another'))\n"
    "    payload['findings'] = [{**previous['finding'], 'same_finding_id': '', 'message': 'Additional path is unsafe.'}]\n"
    "    payload['finding_followup'] = [{'id': previous['id'], 'outcome': 'FIXED', 'source': 'absent.txt',\n"
    "      'evidence': 'Outside the packet.'}]\n"
    "  if pathlib.Path('waiver').exists():\n"
    "   phase = pathlib.Path('waiver').read_text(encoding='utf-8')\n"
    "   if opened: payload['finding_followup'] = []\n"
    "   if phase == 'open':\n"
    "    payload['findings'] = [{**payload['findings'][0], 'line': line, 'severity': severity}\n"
    "                           for line, severity in ((11, 'P2'), (12, 'P2'), (13, 'P1'))]\n"
    "   elif phase == 'lower':\n"
    "    prior = next(row for row in history if row['finding']['line'] == 13)\n"
    "    payload['findings'] = [{**prior['finding'], 'severity': 'P2', 'same_finding_id': prior['id']}]\n"
    "   elif phase == 'repeat':\n"
    "    for row in history:\n"
    "     prior = '' if row['finding']['line'] == 13 else row['id']\n"
    "     issue = {**row['finding'], 'severity': 'P1', 'same_finding_id': prior}\n"
    "     payload['findings'].extend([issue, issue])\n"
    " elif not purpose and history and pathlib.Path('duplicate-prior').exists():\n"
    "  original = history[0]\n"
    "  repeated = {**original['finding'], 'same_finding_id': original['id']}\n"
    "  payload['findings'] = [repeated, repeated]\n"
    "  if any(row['status'] == 'OPEN' for row in history): payload['finding_followup'] = []\n"
    " elif not purpose and history:\n"
    "  if pathlib.Path('duplicate').exists():\n"
    "   item = {**history[0]['finding'], 'same_finding_id': '', 'message': 'Unrelated duplicate.'}\n"
    "   payload['findings'] = [item, item]\n"
    "  for row in history:\n"
    "   if row['status'] != 'OPEN': continue\n"
    "   if pathlib.Path('p1-part').exists():\n"
    "    payload['findings'].append({**row['finding'], 'same_finding_id': row['id']})\n"
    "   if mixed and not repeat_whole and row['finding']['message'].startswith('Another'):\n"
    "    outcome, source, proof = 'FIXED', 'absent.txt', 'A file outside the packet.'\n"
    "   elif pathlib.Path('still-open').exists():\n"
    "    outcome, source, proof = 'STILL_OPEN', row['finding']['path'], 'A caller is missing.'\n"
    "   else:\n"
    "    outcome, source, proof = 'UNVERIFIED', '', 'The ledger is outside this packet.'\n"
    "   payload.setdefault('finding_followup', []).append({'id': row['id'], 'outcome': outcome,\n"
    "    'source': source, 'evidence': proof})\n")


@unittest.skipUnless(shutil.which('git'), 'git required')
class GateFixture(PacketFixture):
    FILES_PER_FOLDER = 1
    LINES_PER_FILE = 20

    def approve(self, task_id, **extra):
        from ase.tasks import record_baseline
        calls = [{'at': 'src/svc/%s/m000.py:11' % folder, 'effect': 'requested', 'why': 'A call the ticket renames.'}
                 for folder in test_review_packet.FOLDERS]
        value = {**packet_contract(task_id), **extra, 'change_justification': dict(justification.POLICY),
                 'intent': {**INTENT, 'problem': 'Callers still reach the retired helper through every module.',
                            'requirements': [{'id': 'R1', 'text': 'Every call uses new_helper.'},
                                             {'id': 'R2', 'text': 'The release note names the rename.'}],
                            'trace': {'path': ['src/svc/alpha/m000.py:11 each module calls the retired helper'],
                                      'entry_points': {'query': ['old_helper('], 'places': calls},
                                      'consumers': {'query': ['value = '], 'places': [
                                          {**row, 'why': 'The value the call returns.'} for row in calls]},
                                      'unverified': []}}}
        task = self.tasks.create(value)
        task = self.tasks.propose(task_id, {'summary': 'Rename', 'stage_ids': ['change']}, expected_revision=task['revision'])
        task = self.tasks.approve(task_id, proposal_hash=task['proposal_hash'], user_message_ref='test:owner-approved',
                                  approved_stage_ids=['change'])
        record_baseline(self.store, task_id, task['contract'])
        return task

    def controller(self, task_id):
        with patch.object(test_review_packet, 'PROVIDER', PROVIDER):
            return super().controller(task_id)

    def command(self, action, task_id, **extra):
        import argparse
        from ase.__main__ import _justification_command
        return _justification_command(self.store, self.tasks, self.tasks.snapshot(task_id), action,
                                      argparse.Namespace(task_id=task_id, **extra))

    def reasons(self, task_id, prefix):
        verdict = self.gate_at_protocol_boundary(task_id)
        return [reason for reason in verdict['reasons'] if reason.startswith(prefix)]

    def record_ledger(self, task_id, why):
        listed = self.command('hunks', task_id)
        ledger_file = self.base / ('ledger-' + task_id + '.json')
        ledger_file.write_text(json.dumps({'version': 1, 'entries': [
            {'hunk': row['id'], 'reason': 'implements:R1', 'why': why} for row in listed['hunks']]}), encoding='utf-8')
        self.command('ledger', task_id, file=str(ledger_file))

    def verify_with(self, task_id, provider, *, journal=False):
        with patch.object(test_review_packet, 'PROVIDER', provider):
            controller = PacketFixture.controller(self, task_id)
            if not journal:
                controller.verify(task_id)
                return
            from ase.adapters.codex import CodexAdapter
            real_probe = CodexAdapter.probe

            def independent_fixture(adapter, *args, **kwargs):
                # Only a protocol seam so the finding journal records the fixture's reply; no model judges anything.
                return {**real_probe(adapter, *args, **kwargs), 'protocol_only': False}

            controller.check(task_id)
            with patch.object(CodexAdapter, 'probe', new=independent_fixture):
                controller.verify(task_id)


class GateIntegrationTests(GateFixture):
    def test_gate_requires_ledger_ablation_and_both_independent_passes(self):
        self.approve('cj')
        # The search the gate runs: the trace describes the base version, a callers list the current one.
        self.assertEqual([row['at'] for row in self.command('find', 'cj', queries=['old_helper('], before=True)['places']],
                         ['src/svc/%s/m000.py:11' % folder for folder in test_review_packet.FOLDERS])
        self.assertEqual(self.command('find', 'cj', queries=['old_helper('], before=False)['places'], [])
        listed = self.command('hunks', 'cj')
        self.assertTrue(listed['hunks'])
        self.assertEqual({row['problems'][0] for row in listed['hunks']}, {'no ledger entry'})
        self.assertTrue(self.reasons('cj', 'Change justification: hunk'))
        self.assertIn('Blind reader: independent review session missing', self.reasons('cj', 'Blind reader'))
        ledger_file = self.base / 'ledger.json'
        ledger_file.write_text(json.dumps({'version': 1, 'entries': [
            {'hunk': row['id'], 'reason': 'implements:R1', 'why': 'Renames the call the ticket names.'}
            for row in listed['hunks']]}), encoding='utf-8')
        self.command('ledger', 'cj', file=str(ledger_file))
        self.assertEqual(self.reasons('cj', 'Change justification: hunk'), [])
        self.assertTrue(self.reasons('cj', 'Hunk ablation: missing or stale'))
        record = self.command('ablate', 'cj')
        self.assertEqual(record['status'], 'NO_ACCEPTANCE_CHECKS')
        self.assertTrue(self.reasons('cj', 'Hunk ablation: no automated acceptance check'))
        # Without a test check every chain records the requirement that stays unchecked, and that gap is reported.
        ledger_file.write_text(json.dumps({'version': 1, 'entries': [
            {'hunk': row['id'], 'reason': 'implements:R1', 'why': 'Renames the call the ticket names.',
             'coverage_gap': 'R1 is checked only by a print command, not by a test.'} for row in listed['hunks']]}),
            encoding='utf-8')
        self.command('ledger', 'cj', file=str(ledger_file))
        self.assertEqual(self.reasons('cj', 'Hunk ablation'), [])
        self.assertTrue(self.gate_at_protocol_boundary('cj')['change_justification']['coverage_gaps'])
        self.controller('cj').verify('cj')
        from ase.state import read_record
        receipt = read_record(self.store.db, 'verification_justification', sessions.key('cj', None, sessions.BLIND))['payload']
        request = json.loads(Path(receipt['artifacts']['request']['path']).read_text(encoding='utf-8'))
        self.assertEqual(request['handoff']['task_proposal'], {'withheld': sessions.WITHHELD})
        self.assertIn('R1: Every call uses new_helper.', request['source_packet']['requirements'])
        self.assertEqual([row['id'] for row in request['handoff']['hunks']], [row['id'] for row in listed['hunks']])
        self.assertEqual(self.reasons('cj', 'Blind reader'), [])
        self.assertEqual(len(self.reasons('cj', 'Ticket-author view: question 1')), 1)
        answer = {'question': 1, 'answer': 'The ticket renames the helper in every module.', 'grounds': 'R1',
                  'evidence': ['src/svc/alpha/m999.py:11 calls new_helper']}
        answers_file = self.base / 'answers.json'
        for wrong, reason in (({'grounds': 'owner:prompt:1'}, 'Ticket-author view: question 1'),
                              ({}, 'cited lines do not exist: src/svc/alpha/m999.py:11')):
            answers_file.write_text(json.dumps({'answers': [{**answer, **wrong}]}), encoding='utf-8')
            with patch('ase.__main__.GateService') as service:
                service.return_value.gate = self.gate_at_protocol_boundary
                told = self.command('author-answers', 'cj', file=str(answers_file))
                service.return_value.gate = lambda task_id: {'status': 'REJECTED', 'blocked_reasons': [], 'reasons': ['A finding']}
                self.assertEqual(self.command('author-answers', 'cj', file=str(answers_file))['reasons'], ['A finding'])
            self.assertIn(reason, ' '.join(told['reasons']))
            self.assertIn('need no `ase task verify`', told['next_action'])
            self.assertNotIn('status', told)
        sessions.record_answers(self.store, 'cj', None, {'answers': [
            {**answer, 'evidence': ['src/svc/alpha/m000.py:11 calls new_helper']}]})
        verdict = self.gate_at_protocol_boundary('cj')
        self.assertEqual([r for r in verdict['reasons'] if r.startswith('Ticket-author view')], [])
        self.assertEqual(verdict['change_justification']['author_questions'][0]['grounds'], 'R1')
        self.assertEqual([r for r in verdict['reasons'] if r.startswith('Change justification')], [])
        self.assertEqual(verdict['change_justification']['unverified'], [])
        # The independent code review got the trace and the ledger it must check; the blind passes did not.
        review = read_record(self.store.db, 'verification', 'cj:review')['payload']
        reviewed = json.loads(justification.reviewed_evidence(review))
        self.assertEqual(reviewed['trace']['entry_points']['query'], ['old_helper('])
        self.assertEqual(len(reviewed['entries']), len(listed['hunks']))
        self.assertNotIn('owner_approval', json.dumps(reviewed))
        self.assertNotIn(justification.EVIDENCE_FILE, [row['path'] for row in request['source_packet']['files']])
        ledger_file.write_text(json.dumps({'version': 1, 'entries': [
            {'hunk': row['id'], 'reason': 'implements:R2', 'why': 'Renames the call the ticket names.'}
            for row in listed['hunks']]}), encoding='utf-8')
        self.command('ledger', 'cj', file=str(ledger_file))
        self.assertTrue(self.reasons('cj', 'Hunk ablation: missing or stale'))
        self.assertEqual(self.reasons('cj', 'Change justification: hunk'), [])
        # The review judged the earlier ledger: evidence changed after an independent check is checked again.
        self.assertTrue(self.reasons('cj', 'Change justification: the independent code review did not judge'))
        self.assertTrue(self.reasons('cj', 'Ticket-author view: question 1'))  # R1 no longer matches the hunk's ledger R2
        self.assertEqual(self.reasons('cj', 'Blind reader'), [])

    def test_before_the_first_run_the_gate_reads_the_change_from_the_source_recorded_at_approval(self):
        self.approve('early')
        self.record_ledger('early', 'Renames the call the ticket names.')
        self.command('ablate', 'early')
        PacketFixture.controller(self, 'early')._save('baseline', 'early', None)
        reasons = self.reasons('early', '')
        self.assertIn('Stage incomplete: change', reasons)
        self.assertEqual([reason for reason in reasons if 'baseline missing' in reason or reason.startswith('Hunk ablation: missing')], [])
        self.assertTrue([reason for reason in reasons if reason.startswith('Hunk ablation: no automated acceptance check')])

    def test_a_cut_off_verification_keeps_the_sessions_that_ended_unless_their_inputs_change(self):
        from ase import runtime_policy
        from ase.obligations import DISPOSITIONS_KIND
        from ase.review import blind, service
        from ase.state import read_record
        self.approve('cut', blind_review=dict(blind.POLICY))
        self.record_ledger('cut', 'Renames the call the ticket names.')
        controller = self.controller('cut')
        controller.check('cut')
        started, saved, asked, cut_off, too_slow = [], threading.Event(), {}, [True], [True]
        actual_run, actual_save, actual_request = service._run_first_available, controller._save, controller._request

        def cut_off_run(chain, request, *args):
            started.append(request['handoff'].get('purpose') or request['role'])
            if request['handoff'].get('purpose') == sessions.COMPLEXITY and cut_off and cut_off.pop():
                self.assertTrue(saved.wait(60), 'the answer of the blind reader waits for its neighbour')
                raise OSError('the session was cut off')
            if request['role'] == 'ac' and too_slow and too_slow.pop():
                return actual_run(chain, request, 0.001, *args[1:])
            return actual_run(chain, request, *args)

        def watched_save(kind, key, value):
            actual_save(kind, key, value)
            if key == sessions.key('cut', None, sessions.BLIND):
                saved.set()

        def remembered_request(task_id, role, schema, handoff=None):
            asked[handoff.get('purpose') or role] = (task_id, role, schema, handoff)
            return actual_request(task_id, role, schema, handoff)

        def kept():
            return service._finished(controller, 'cut', 'verification_blind', blind.key('cut', None),
                                     actual_request(*asked[blind.PURPOSE]), lambda: [])

        def changed_plan():
            plan = self.tasks.execution_plan('cut')
            added = {'id': 'second', 'kind': 'command', 'argv': [sys.executable, '-c', "print('ok')"]}
            self.tasks.update_execution_plan('cut', {'checks': [*plan['checks'], added]}, expected_revision=plan['revision'])

        with (patch.object(service, '_run_first_available', cut_off_run), patch.object(controller, '_save', watched_save),
              patch.object(controller, '_request', remembered_request)):
            with self.assertRaisesRegex(OSError, 'cut off'):
                controller.verify('cut')
            self.assertCountEqual(started, [blind.PURPOSE, *sessions.PURPOSES])
            for kind, change in (
                    ('checks', lambda: controller.check('cut')), ('execution_plan', changed_plan),
                    ('task', lambda: actual_save('task', 'cut', {**before, 'proposal_hash': 'c' * 64})),
                    (DISPOSITIONS_KIND, lambda: actual_save(DISPOSITIONS_KIND, 'cut', {'lint': {'decision': 'accepted'}}))):
                before = read_record(self.store.db, kind, 'cut')['payload']
                change()
                self.assertIsNone(kept(), kind)
                actual_save(kind, 'cut', before)
            source = self.root / 'src/svc/alpha/m000.py'
            before = source.read_bytes()
            source.write_bytes(before + b'extra = 1\n')
            self.assertIsNone(kept(), 'the code changed')
            source.write_bytes(before)
            with patch.object(runtime_policy, '_identity', return_value='b' * 64):
                self.assertIsNone(kept(), 'the policy changed')
            del started[:]
            controller.verify('cut')
            self.assertCountEqual(started, [sessions.COMPLEXITY, 'ac', 'review'], 'every input is as it was at the cut')
            del started[:]
            controller.verify('cut')
            self.assertCountEqual(started, ['ac', 'review'], 'the acceptance session ran out of time')
            actual_gate = service.GateService.gate
            for reason, asked_again in ((None, []), (sessions.QUESTION + '9 needs an answer', []),
                                        (blind.TITLE + ': P1: a defect', [blind.PURPOSE]),
                                        (sessions.TITLES[sessions.COMPLEXITY] + ': a workaround', [sessions.COMPLEXITY])):
                def real_session_gate(gate, *args, **options):
                    verdict = actual_gate(gate, *args, **options)
                    return {**verdict, 'reasons': [*filter(None, [reason]), *(
                        row for row in verdict['reasons'] if 'protocol fixtures are not' not in row)]}
                del started[:]
                with self.subTest(reason=reason), patch.object(service.GateService, 'gate', real_session_gate):
                    controller.verify('cut')
                    self.assertCountEqual(started, [*asked_again, 'ac', 'review'], 'only a pass that still blocks is asked again')

    def test_a_verification_has_ended_only_when_its_required_adequacy_session_has_ended_too(self):
        from ase.protocol import canonical, sha256
        from ase.review import blind, service
        self.approve('ended')
        controller = self.controller('ended')
        for stage_id, lead in ((None, {'lead_review_sha256': 'b' * 64}), ('change', {})):
            bindings = {'check_sha256': 'a' * 64}
            request = {'handoff': {'stage_id': stage_id, 'purpose': blind.PURPOSE}, 'bindings': {**bindings, **lead}}
            controller._save('verification_blind', 'ended', {'request_sha256': sha256(canonical(request))})
            for role in ('ac', 'review'):
                controller._save('verification', 'ended:' + role, {'status': 'COMPLETE', 'bindings': request['bindings']})
            for required, status, kept in ((True, 'FAILED', True), (True, 'COMPLETE', False), (False, 'FAILED', False)):
                controller._save('verification', 'ended:adequacy' + (':change' if stage_id else ''), {'status': status, 'bindings': bindings})
                with self.subTest(stage_id=stage_id, required=required, status=status), patch('ase.runner.verify_receipt'), \
                        patch('ase.testing.adequacy.required', return_value=required):
                    self.assertEqual(bool(service._finished(
                        controller, 'ended', 'verification_blind', 'ended', request, lambda: [blind.TITLE + ': P1: a defect'])), kept)

    def test_a_justification_pass_reports_its_unverified_material_and_its_own_fields_still_block(self):
        self.approve('uv', review_format={'version': 2})
        self.record_ledger('uv', 'Renames the call the ticket names.')
        self.verify_with('uv', NOTING_PROVIDER)
        verdict = self.gate_at_protocol_boundary('uv')
        self.assertEqual([r for r in verdict['reasons'] if 'could not verify material change' in r], [])
        self.assertIn('Ticket-author view: could not verify material change: callers outside the repository',
                      verdict['change_justification']['unverified'])
        # The pass was judged on its own field: its question needs a grounded answer.
        self.assertTrue([r for r in verdict['reasons'] if r.startswith('Ticket-author view: question 1')])

    def test_a_review_closes_its_finding_about_the_ledger_once_the_ledger_changed(self):
        from ase.findings import JOURNAL, Findings
        from ase.state import read_record, transaction, write_record
        self.approve('fx')
        self.record_ledger('fx', 'Renames the call the ticket names.')
        marker = self.base / 'provider' / 'p1-whole'
        marker.parent.mkdir(exist_ok=True)
        marker.write_text('', encoding='utf-8')
        self.verify_with('fx', CLOSING_PROVIDER, journal=True)
        (key, row), = {row['id']: row for row in Findings(self.store).journal('fx')}.items()
        self.assertEqual(row['status'], 'OPEN')
        marker.unlink()
        # The same records: the review's FIXED is refused and the finding stays open.
        self.verify_with('fx', CLOSING_PROVIDER, journal=True)
        self.assertEqual(Findings(self.store).journal('fx')[0]['status'], 'OPEN')
        receipt = read_record(self.store.db, 'verification', 'fx:review')['payload']
        self.assertIn('requires changed records', Findings(self.store).projection_error('fx', None, receipt))
        # A row from before the records were tracked takes them from the review that last reported it.
        with transaction(self.store.db) as db:
            stored = read_record(db, JOURNAL, 'fx:')
            rows = {name: {field: value for field, value in item.items() if field != 'open_evidence_sha256'}
                    for name, item in stored['payload'].items()}
            write_record(db, JOURNAL, 'fx:', rows, expected_revision=stored['revision'])
        self.record_ledger('fx', 'Renames the call the ticket names, at every caller the search lists.')
        self.verify_with('fx', CLOSING_PROVIDER, journal=True)
        closed = Findings(self.store).journal('fx')[0]
        self.assertEqual((closed['id'], closed['status']), (key, 'RESOLVED'))
        self.assertEqual(closed['resolution']['source'], justification.EVIDENCE_FILE)

    def test_a_plan_is_proposed_only_after_the_path_is_traced(self):
        value = {**packet_contract('nt'), 'change_justification': dict(justification.POLICY), 'intent': INTENT}
        task = self.tasks.create(value)
        # Before approval there is no baseline: the base is the contract's base ref (this branch already holds the work).
        self.assertEqual(len(self.command('find', 'nt', queries=['old_helper('], before=True)['places']),
                         len(test_review_packet.FOLDERS))
        self.assertEqual(self.command('find', 'nt', queries=['old_helper('], before=False)['places'], [])
        with self.assertRaisesRegex(ValueError, 'intent.trace is required'):
            self.tasks.propose('nt', {'summary': 'Rename', 'stage_ids': ['change']}, expected_revision=task['revision'])
        # The trace is checked against that base before the plan is approved, not only at the gate.
        stale = {'path': ['src/svc/alpha/m000.py:11 calls the helper'],
                 'entry_points': {'query': ['old_helper('], 'places': [
                     {'at': 'src/svc/alpha/m000.py:11', 'effect': 'requested', 'why': 'One of the calls.'}]},
                 'consumers': {'query': ['value = '], 'places': []}, 'unverified': []}
        task = self.tasks.revise('nt', {**value, 'intent': {**INTENT, 'trace': stale}}, expected_revision=task['revision'])
        with self.assertRaisesRegex(ValueError, 'entry_points leaves out 2 place'):
            self.tasks.propose('nt', {'summary': 'Rename', 'stage_ids': ['change']}, expected_revision=task['revision'])

    def test_a_plan_that_changes_shared_code_shows_the_smaller_change_to_the_owner(self):
        requirement = {**INTENT['requirements'][0], 'changes': ['shared_files']}
        value = {**packet_contract('sp'), 'change_justification': dict(justification.POLICY),
                 'intent': {**INTENT, 'requirements': [requirement]}}
        task = self.tasks.create(value)
        found = self.command('find', 'sp', queries=['old_helper('], before=True)['places']
        places = [{'at': row['at'], 'effect': 'requested', 'why': 'One of the calls.'} for row in found]
        trace = {'path': [places[0]['at'] + ' calls the helper'], 'unverified': [],
                 'entry_points': {'query': ['old_helper('], 'places': places},
                 'consumers': {'query': ['old_helper('], 'places': places}}
        value['intent'] = {**value['intent'], 'trace': trace}
        task = self.tasks.revise('sp', value, expected_revision=task['revision'])
        proposal = {'summary': 'Rename', 'stage_ids': ['change']}
        with self.assertRaisesRegex(ValueError, 'without in_place'):
            self.tasks.propose('sp', proposal, expected_revision=task['revision'])
        reason = places[0]['at'] + ' could call the new name itself, but the other folders would keep the old one.'
        value['intent'] = {**value['intent'], 'requirements': [{**requirement, 'in_place': reason}]}
        task = self.tasks.revise('sp', value, expected_revision=task['revision'])
        proposed = self.tasks.propose('sp', proposal, expected_revision=task['revision'])
        self.assertEqual(proposed['tell_owner_in_plan'],
                         ['Nearest existing code: ' + INTENT['pattern'], 'R1 changes shared_files; in place: ' + reason])
        self.assertNotIn('tell_owner_in_plan', self.tasks.snapshot('sp'))

    def test_contract_needs_intent_when_justification_is_on(self):
        from ase.tasks import validate_contract_v2
        with self.assertRaisesRegex(ValueError, 'requires intent'):
            validate_contract_v2({**packet_contract('x'), 'change_justification': dict(justification.POLICY)})
        with self.assertRaisesRegex(ValueError, 'change_justification'):
            validate_contract_v2({**packet_contract('x'), 'change_justification': {'version': 2}, 'intent': INTENT})
