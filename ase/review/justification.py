"""Change justification: intent contract, change ledger and their deterministic gate.

Every diff hunk needs a reason that traces to a confirmed requirement. The intent contract
(`intent` in the task contract) states the problem, the requirements R1..Rn and what must not
change; approval binds it like the rest of the contract. During
implementation the change ledger maps each hunk id to `implements:Rk` or `required_by:<hunk>`
with one sentence of why. The gate recomputes the hunks from the actual diff and blocks a
hunk without a valid entry, and a hunk that touches an unchanged category without an owner
approval. A finding the ticket did not name (`finding:` reason) is held: its hunk is blocked until
reverted, and the ledger's `held` list carries it to the owner as a question with evidence and a
recommendation. A new file, registration or global handler without an implements chain is named
as such. A hunk that introduces a value (a constant, a setting) or a condition over members of a known set (an enum
or fixed set) records in its `search` where it looked for the existing source; the same new value in several
consumers is blocked until one shared component, helper, mapping or list holds it, and the same condition until it is
derived from the definition the project already keeps for that set, or the owner approves (where the project keeps
none, a new shared definition is the owner's decision). The
same search record names the callee path and sibling call sites a hunk followed for new defensive code (a catch, a
cancellation check) and the sibling members for a shared helper's new member named with a word of the task. Claims
about code carry their evidence (review/tracing.py): the intent's `trace` walks the path from entry points to consumers
before code; a hunk that changes an existing function, or makes a throw, raise or null return appear in or disappear
from an existing code file, lists in `callers` every place its search finds with the effect there; the gate runs those
searches again and checks that every cited line exists. A caller whose behaviour changes outside the ticket's flow is
the owner's decision. Independent blind justification, hunk ablation and the skeptical-lead pass add their own verdicts (see
review/justification_sessions.py and review/ablation.py); the independent code review gets the trace and the ledger
(`EVIDENCE_FILE`) to look for places they miss.
Opt in with `change_justification: {"version": 1}`; new CLI tasks set it.
"""
import functools
import re

from ..profiles import has_software
from ..state import read_record, text
from .hunks import CATEGORIES, REPEATED_CONDITION, STRUCTURAL, identifier_words
from . import tracing

POLICY = {'version': 1}
LEDGER_KIND = 'justification_ledger'
LEDGER_EXAMPLE = ('{"version": 1, "entries": [{"hunk": "<id from ase task hunks>", "reason": "implements:R1", '
                  '"why": "One sentence for the ticket author"}]}')
REQUIREMENT_ID = re.compile(r'R[1-9]\d{0,2}')
IMPLEMENTS = re.compile(r'implements:(R[1-9]\d{0,2})')
REQUIRED_BY = re.compile(r'required_by:(\S+#[0-9a-f]+(?:\.\d+)?)')
# Refactoring happens only on the owner's request, recorded as a requirement; this reason is refused with that advice.
REFACTOR = re.compile(r'refactor\b')
# A finding the ticket did not name (a new edge case, a defect, a broader mechanism) goes to the owner as a question.
FINDING = re.compile(r'finding\b')
HELD = ('held: a finding the ticket did not name stays out of this diff; revert this hunk and record it in the ledger\'s '
        'held list (finding, evidence with path:line, question, recommendation) for the owner; it returns only as a '
        'requirement after the owner\'s recorded answer')
HELD_FIELDS = ('finding', 'evidence', 'question', 'recommendation')
# Held findings are owner questions for one task; more than this is a task to split, not a list to read.
MAX_HELD = 20
STRUCTURAL_NAMES = dict(zip(STRUCTURAL, ('a new file', 'a new registration', 'a new global handler',
                                          "a change to the project's shape (its SDK, target framework, framework "
                                          'references or internals exposed to another assembly)')))
# Where a hunk that introduces a value or a condition over a known set looked for its existing source: the places
# checked, what was found, and why that source is reused or why there is none.
SEARCH_FIELDS = ('checked', 'found', 'decision')
# A search names the few places a reader checks; a longer list is a scan, not a decision.
MAX_SEARCHED = 10
# required_by links from a hunk to the hunk that implements a requirement; deeper chains hide scope growth.
MAX_CHAIN_LINKS = 2
# A `why` that only names a motive of its own is not a reason a lead can check against the ticket.
FREE_FORM_WHY = re.compile(r'(?i)^\W*(cleanup|clean[- ]up|consistency|while (i was )?here|improve\w*|refactor\w*|tidy\w*|'
                           r'robust\w*|best practice|for safety|just in case)\W*$')
MAX_WHY_CHARACTERS = 300
# intent.pattern: one line naming the concern's class and two or three `path:line` references, not a document.
MAX_PATTERN_CHARACTERS = 500
NO_PATTERN = re.compile(r'(?i)(?:^|->)\s*none found\W+\w')
MAX_TEXT_CHARACTERS = 2000
MAX_REQUIREMENTS = 50
MAX_ENTRIES = 2000
# The trace and ledger as the independent code review receives them, to check their completeness against the code.
EVIDENCE_FILE = '_ase_context/change_evidence.json'
# The review's own searches per list: run by the gate, so its check of the evidence is itself evidence.
EVIDENCE_CHECK = 'evidence_check'
MAX_REVIEW_QUERIES = 5
EVIDENCE_INSTRUCTION = (
    ' _ase_context/change_evidence.json holds the implementer\'s intent trace and callers lists, named in '
    'handoff.evidence_lists. After your own reading of the code, fill evidence_check with one row per list: in queries the '
    'searches that would find every place the list must cover that its own queries may miss (literal text, or re: and a '
    'regular expression: an interface or base method, a registration key, an event or message name, a configuration '
    'key), in missing the places you saw in the packet that the list leaves out (path:line and why; trace lists use '
    'lines of the base version, as in _ase_before/, callers lists those of the current version), then verdict and '
    'reason. The gate runs your queries over the whole repository, which you cannot search: a place they find that the '
    'list does not hold sends the work back, except that for a list you judge complete it is only reported to the owner '
    'when your packet holds that file whole (not only its diff or an excerpt) or the list is a trace list. So read the '
    'lines your queries would find in the packet before you judge a list complete, and name in missing each use the list '
    'leaves out.')
IN_PLACE_CATEGORIES = ('shared_files', 'signatures')
LEGACY_TRACE = 'intent.trace not recorded: the contract predates the requirement, so no path walk backs the analysis'


def validate_policy(value):
    if value != POLICY:
        raise ValueError('change_justification must be {"version": 1}')
    return value


def enabled(contract):
    return contract.get('change_justification') == POLICY and has_software(contract)


def validate_intent(value):
    """The intent contract: problem, how the codebase handles the concern, requirements R1..Rn and what must stay unchanged."""
    if not isinstance(value, dict) or set(value) - {'problem', 'pattern', 'requirements', 'unchanged', 'trace'}:
        raise ValueError('intent holds problem, pattern, requirements, unchanged and trace')
    text(value.get('problem'), 'intent.problem', limit=MAX_TEXT_CHARACTERS)
    if '\n' in value['problem'].strip():
        raise ValueError('intent.problem is one line: who is harmed, what happens, through which entry point')
    if 'pattern' in value:
        text(value['pattern'], 'intent.pattern', limit=MAX_PATTERN_CHARACTERS)
        if '\n' in value['pattern'].strip():
            raise ValueError('intent.pattern is one line: <class> -> where the codebase handles it, with path:line references')
    requirements = value.get('requirements')
    if not isinstance(requirements, list) or not 1 <= len(requirements) <= MAX_REQUIREMENTS:
        raise ValueError('intent.requirements lists 1 to ' + str(MAX_REQUIREMENTS) + ' requirements')
    seen = set()
    for row in requirements:
        if (not isinstance(row, dict) or set(row) - {'id', 'text', 'changes', 'in_place'} or not isinstance(row.get('id'), str)
                or not REQUIREMENT_ID.fullmatch(row['id']) or row['id'] in seen):
            raise ValueError('Each intent requirement needs a unique id R1..Rn and text')
        seen.add(row['id'])
        text(row.get('text'), 'intent requirement ' + row['id'], limit=MAX_TEXT_CHARACTERS)
        changes = row.get('changes', [])
        if not isinstance(changes, list) or any(item not in CATEGORIES for item in changes):
            raise ValueError('intent requirement ' + row['id'] + ' changes may name only: ' + ', '.join(CATEGORIES))
        if 'in_place' in row:
            text(row['in_place'], 'intent requirement ' + row['id'] + ' in_place', limit=MAX_TEXT_CHARACTERS)
            if not tracing.cites(row['in_place']):
                raise ValueError('intent requirement ' + row['id'] + ' in_place cites the place it is about as path:line')
    unchanged = value.get('unchanged')
    if not isinstance(unchanged, list) or not all(isinstance(item, str) and item.strip() for item in unchanged):
        raise ValueError('intent.unchanged lists the default categories plus any project-specific items')
    missing = [name for name in CATEGORIES if name not in unchanged]
    if missing:
        raise ValueError('intent.unchanged must keep the default categories: ' + ', '.join(missing))
    if 'trace' in value:
        tracing.validate_trace(value['trace'])
    return value


def require_trace(value):
    """A proposed plan rests on the walked path: without the intent's trace the analysis is an unproven claim."""
    if 'trace' not in value:
        raise ValueError('intent.trace is required: walk the path before code and record it (path: each step from '
                         'entry point to consumer as path:line and what happens there; entry_points and consumers: '
                         'the searches you ran and every place they find; unverified: what you could not check)')


def _without_in_place(value):
    return [row for row in value['requirements'] if 'in_place' not in row
            and any(name in IN_PLACE_CATEGORIES for name in row.get('changes', []))]


def require_in_place(value):
    missing = _without_in_place(value)
    if missing:
        raise ValueError('intent requirement ' + ', '.join(row['id'] for row in missing) + ' changes shared code '
                         '(shared_files, signatures) without in_place: write there the smallest change at the place the '
                         'ticket names (its own code, configuration or styles, an option the shared code already has) '
                         'as path:line and what it leaves unmet; or, when the shared code itself gives a wrong result '
                         '(also when only this place runs into it today), that fault as path:line: it is fixed there. '
                         'When the requirement is itself this change of a signature or of shared code (the ticket demands '
                         'the result, not only suggests where to write it), say so and cite that code as path:line. '
                         'Otherwise a change at that place that touches neither is the plan')


def _in_workspace(root, citation):
    from ..source_coverage import source_path
    found = tracing.place(citation)
    try:
        return bool(found and source_path(root, found[0])) and tracing.read_corpus(root, [found[0]]).exists(*found)
    except ValueError:
        return False


def require_pattern(value, root=None, *versions):
    pattern = value.get('pattern', '')
    if not tracing.cites(pattern) and not NO_PATTERN.search(pattern):
        raise ValueError('intent.pattern is required: search the repository for code that already does this or part of it '
                         '(helpers, siblings of the place you change) and name the nearest one as path:line, or write '
                         '"none found: " and where you looked')
    missing = [item for item in tracing.missing_citations(pattern, *versions) if not _in_workspace(root, item)] if root else []
    if missing:
        raise ValueError('intent.pattern cites lines that do not exist: ' + ', '.join(missing) + '; name existing code')


def shared_code_notes(value):
    return [row['id'] + ' changes ' + ', '.join(row['changes']) + '; in place: ' + row['in_place']
            for row in value['requirements'] if 'in_place' in row and row.get('changes')]


def _approval_problem(store, approval):
    """None when the reference is acceptable: a captured `prompt:<id>` or a ref with the owner's exact words."""
    if isinstance(approval, str) and approval.startswith('prompt:'):
        from ..prompts import resolve
        try:
            resolve(store, approval)
        except ValueError as error:
            return str(error)
        return None
    if (isinstance(approval, dict) and set(approval) == {'ref', 'quote'} and isinstance(approval['ref'], str)
            and approval['ref'].strip() and isinstance(approval['quote'], str) and approval['quote'].strip()):
        return None
    return 'owner_approval must be prompt:<id> or {"ref": ..., "quote": the owner\'s exact words}'


def validate_ledger(value):
    """Structure only; reasons and chains are judged against the current diff by `ledger_gate`."""
    if (not isinstance(value, dict) or not {'version', 'entries'} <= set(value) <= {'version', 'entries', 'held'}
            or value['version'] != 1):
        raise ValueError('The change ledger is ' + LEDGER_EXAMPLE + ' with an optional "held" list')
    entries = value['entries']
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise ValueError('Ledger entries must be a list of at most ' + str(MAX_ENTRIES))
    seen = set()
    for row in entries:
        if (not isinstance(row, dict) or set(row) - {'hunk', 'reason', 'why', 'owner_approval', 'coverage_gap', 'search',
                                                     'callers'}
                or not {'hunk', 'reason', 'why'} <= set(row) or not isinstance(row['hunk'], str) or row['hunk'] in seen):
            raise ValueError('Each ledger entry needs a unique hunk, a reason and why')
        seen.add(row['hunk'])
        for field in ('reason', 'why'):
            text(row[field], 'ledger ' + field, limit=MAX_TEXT_CHARACTERS)
        if 'coverage_gap' in row:
            text(row['coverage_gap'], 'ledger coverage_gap', limit=MAX_TEXT_CHARACTERS)
        if 'search' in row:
            validate_search(row['search'])
        if 'callers' in row:
            tracing.validate_enumeration(row['callers'], 'ledger callers', approvable=True)
    held = value.get('held', [])
    if not isinstance(held, list) or len(held) > MAX_HELD:
        raise ValueError('Ledger held must be a list of at most ' + str(MAX_HELD) + ' findings')
    for row in held:
        if not isinstance(row, dict) or not set(HELD_FIELDS) <= set(row) <= {*HELD_FIELDS, 'owner_answer'}:
            raise ValueError('Each held finding needs finding, evidence, question and recommendation '
                             '(and owner_answer once the owner answered)')
        for field in HELD_FIELDS:
            text(row[field], 'held ' + field, limit=MAX_TEXT_CHARACTERS)
        if not tracing.cites(row['evidence']):
            raise ValueError('Held evidence cites the code it is about as path:line')
        answer = row.get('owner_answer')
        if answer is not None and not (isinstance(answer, str) and answer.startswith('prompt:')
                                       or isinstance(answer, dict) and set(answer) == {'ref', 'quote'}):
            raise ValueError('owner_answer must be prompt:<id> or {"ref": ..., "quote": the owner\'s exact words}')
    return value


def validate_search(value):
    """A hunk's search for the existing source of a value it introduces."""
    if not isinstance(value, dict) or set(value) != set(SEARCH_FIELDS):
        raise ValueError('search holds checked (the places looked at, each path:line), found and decision')
    checked = value['checked']
    if (not isinstance(checked, list) or not 1 <= len(checked) <= MAX_SEARCHED
            or not all(tracing.cites(item) for item in checked)):
        raise ValueError('search checked lists 1 to ' + str(MAX_SEARCHED) + ' places, each citing path:line')
    for field in ('found', 'decision'):
        text(value[field], 'search ' + field, limit=MAX_TEXT_CHARACTERS)
    return value


def _task_words(intent):
    """The words of the task as its intent states it (problem and requirements), compared like identifier words."""
    texts = [intent.get('problem', '')] + [row.get('text', '') for row in intent.get('requirements', [])]
    return {word for text in texts for token in re.findall(r'[A-Za-z]+', text) for word in identifier_words(token)}


def _search_problems(store, intent, hunk, entry):
    """Problems of a hunk that introduces a value, a condition over members of a known set, defensive code or a
    task-named member of a shared helper without a search record, or repeats a new value or such a condition per
    consumer."""
    problems = []
    added, guidance = [], []
    if hunk.get('new_values') or hunk.get('member_conditions'):
        added += ([f'the value {", ".join(hunk["new_values"])}'] if hunk.get('new_values') else []) + (
            [f'a condition on {", ".join(hunk["member_conditions"])}'] if hunk.get('member_conditions') else [])
        guidance.append('before adding a value or a condition over members of a set, look for its existing source '
                        '(options or configuration classes, settings endpoints and services, shared components or '
                        'helpers; for a set, the mapping, switch, list or helper that already defines it; a settings '
                        'channel or options class that already carries values of this kind is that source, even '
                        'before it carries this one)')
    if hunk.get('defensive'):
        added.append('defensive code (' + ', '.join(hunk['defensive']) + ')')
        guidance.append('before adding defensive code, read how two or three sibling call sites and the callee path '
                        'handle the condition; follow what the siblings share, and beyond that add it only where the '
                        'callee path does not handle it and a requirement needs it')
    task = _task_words(intent) if hunk.get('helper_names') else set()
    named = {name: sorted(set(words) & task) for name, words in (hunk.get('helper_names') or {}).items()}
    named = {name: words for name, words in named.items() if words}
    if named:
        added.append('to a shared helper ' + ', '.join(f'{name} (the task\'s {", ".join(words)})'
                                                       for name, words in sorted(named.items())))
        guidance.append('name a member of a shared or base-type helper for the scope where it is declared (what it '
                        'does to its type), not for the caller or the task, or place it where the feature lives')
    if hunk.get('embedded_code'):
        added.append('code in another language held in a string (' + hunk['embedded_code'][0] + ' ...)')
        guidance.append('before writing SQL, markup or styles into a string, find where the project keeps code in that '
                        'language (procedures, migrations, query files, style sheets, view templates) and follow its '
                        "siblings; where that form needs access you lack, the fallback is the owner's decision")
    if added:
        try:
            validate_search(entry.get('search'))
        except ValueError as error:
            problems.append('adds ' + ' and '.join(added) + ' without a valid search record (' + str(error) + '): '
                            + '; '.join(guidance) + '; record in the entry\'s search where you looked (the source, '
                            'the callee or two or three siblings in the same file, class or module), what you found and '
                            'why the change reuses or follows it, or why it departs or there is none')
    if hunk.get('duplicated_values') and _approval_problem(store, entry.get('owner_approval')) is not None:
        notes = hunk['duplicated_values']
        fixes = []
        if any(not note.startswith(REPEATED_CONDITION) for note in notes):
            fixes.append('set a value once in the shared component, helper, mapping or list they use, or get '
                         'owner_approval')
        if any(note.startswith(REPEATED_CONDITION) for note in notes):
            fixes.append('derive a condition from the mapping, list or helper the project already keeps for that set; '
                         'where it keeps none, leave it inline in each place in its siblings\' style and get '
                         'owner_approval, because adding a shared definition is the owner\'s decision')
        problems.append('repeats a new value or condition in several consumers (' + '; '.join(notes) + '): '
                        + '; '.join(fixes))
    return problems


def evidence_problems(store, hunk, entry, current=None, before=None):
    """What the entry's evidence for this hunk lacks: the complete callers of an existing function it changes or of a
    failure line it adds or removes, with the owner's approval where a caller outside the ticket's flow sees another
    result; with the source versions, also every place the recorded searches find and lines the citations name."""
    entry = entry or {}
    problems = []
    units, failures = hunk.get('changed_units') or [], hunk.get('failure_lines') or []
    if units or failures:
        changes = ', '.join(filter(None, ['existing ' + ', '.join(units) if units else '',
                                          'what callers see on failure (' + ', '.join(failures) + ')' if failures else '']))
        callers = entry.get('callers')
        try:
            tracing.validate_enumeration(callers, 'callers', approvable=True)
        except ValueError as error:
            problems.append('changes ' + changes + ' without the list of its callers (' + str(error) + '): search the '
                            'repository for the changed code (`ase task find`), give every place found its effect '
                            '(requested, unchanged, changed or unrelated) and why, and name in unverified what the '
                            'search cannot reach (calls through an interface, a registration, reflection or '
                            'configuration, other repositories, stored data)')
            callers = None
        if callers is not None:
            problems += tracing.subject_problems(callers, 'callers', hunk['removed'] + hunk['added'], units)
            changed = [row['at'] for row in callers['places'] if row['effect'] == 'changed']
            approved = _approval_problem(store, entry.get('owner_approval')) is None
            if changed and not approved:
                problems.append('changes behaviour for callers outside the ticket\'s flow (' + ', '.join(changed[:10])
                                + "): that is the owner's decision unless the ticket asks for this contract to change; "
                                'name those callers and the options with their trade-offs, hold the dependent code and '
                                'record the reply as owner_approval')
            if current is not None:
                # Broad impact the owner approved for this list is not listed place by place; its unverified note
                # says so.
                broad = (_approval_problem(store, callers.get('owner_approval')) is None
                         and bool(callers.get('unverified')))
                # Only a removal may leave a search with no place in the current version.
                problems += tracing.enumeration_problems(callers, 'callers', current, *filter(None, [before]),
                                                         broad=broad, removal=_names_removed(callers, hunk))
                found = current.hits(callers['query'])
                # Finding only the changed code itself is no list of callers: who calls it is still unknown.
                if found and set(found) <= _own_lines(hunk) and not callers.get('unverified'):
                    problems.append('callers query finds only the changed code itself (' + ', '.join(found[:5])
                                    + '): search for its uses, or name in unverified what calls it (a framework route '
                                    'or registration, reflection, another repository)')
    if current is not None and isinstance(entry.get('search'), dict):
        missing = [item for text_value in entry['search'].get('checked') or [] if isinstance(text_value, str)
                   for item in tracing.missing_citations(text_value, current, *filter(None, [before]))
                   if not _in_workspace(store.repo, item)]
        if missing:
            problems.append('search checked cites lines that do not exist: ' + ', '.join(missing[:10]))
    return problems


def _names_removed(callers, hunk):
    """True when the list searches for a function the hunk removes: only then may it find no current place."""
    return any(re.search(r'(?<!\w)' + re.escape(unit) + r'(?!\w)', query)
               for unit in hunk.get('removed_units') or [] for query in callers['query'])


def _own_lines(hunk):
    """`path:line` of the hunk's own lines in the current version and of the changed functions' declarations."""
    groups = [row for row in hunk.get('opcodes') or []]
    lines = set(range(groups[0][3] + 1, groups[-1][4] + 1)) if groups else set()
    return {hunk['path'] + ':' + str(line) for line in lines | set(hunk.get('unit_lines') or [])}


def broad_notes(store, entries, current):
    """What an owner-approved broad callers list leaves unlisted: its place count and whether the approval is
    verified, so the owner sees the decision claimed in their name."""
    notes = []
    for hunk_id, entry in sorted(entries.items()):
        callers = entry.get('callers')
        if not isinstance(callers, dict) or 'owner_approval' not in callers:
            continue
        approval = callers['owner_approval']
        found = len(current.hits(callers['query']))
        if found > tracing.MAX_PLACES:
            reference = approval if isinstance(approval, str) else str(approval.get('ref')) + ' (quote: '
            reference += '' if isinstance(approval, str) else str(approval.get('quote'))[:120] + ')'
            notes.append(hunk_id + ': callers not listed one by one (' + str(found) + ' places), broad impact approved '
                         'by the owner (' + reference + ', ' + ('verified' if isinstance(approval, str) and
                         _approval_problem(store, approval) is None else 'owner-asserted, not verified') + ')')
    return notes


def trace_problems(intent, before, current, changed_paths=()):
    """What the intent's trace lacks against the code it analysed (the baseline): citations that name no line, places
    its own searches find that it leaves out, and, once there is a diff, any link to the files it changes."""
    uncited = [item for row in intent['requirements']
               for item in tracing.missing_citations(row.get('in_place', ''), before, current)]
    located = ['Change justification: intent in_place cites lines that do not exist: ' + ', '.join(uncited[:10])
               ] if uncited else []
    trace = intent.get('trace')
    if trace is None:
        return located
    problems = []
    missing = [item for step in trace['path'] for item in tracing.missing_citations(step, before, current)]
    if missing:
        problems.append('path cites lines that do not exist: ' + ', '.join(missing[:10]))
    cited = {found[0] for found in (
        [tracing.place(item) for step in trace['path'] for item in tracing.citations(step)]
        + [tracing.place(row['at']) for field in ('entry_points', 'consumers') for row in trace[field]['places']])
        if found}
    if changed_paths and not cited & set(changed_paths):
        problems.append('does not reach the code the diff changes: cite at least one changed file ('
                        + ', '.join(sorted(changed_paths)[:5]) + ') in its path or places')
    for field in ('entry_points', 'consumers'):
        value = trace[field]
        if field == 'consumers' and not value['places'] and not any(v.hits(value['query']) for v in (before, current)):
            if not value.get('unverified'):
                problems.append('consumers query finds no place in any version: search for text that is there, or, when '
                                "nothing uses the result yet, say so in the list's own unverified")
            continue
        problems += tracing.enumeration_problems(value, field, before, current)
    return located + ['Change justification: intent.trace ' + item for item in problems]


def unverified(intent, entries):
    """What the implementer states was not checked: the trace's list, each callers record's, or a missing trace."""
    trace = intent.get('trace')
    items = [LEGACY_TRACE] if trace is None else list(trace['unverified'])
    items += [row['id'] + ' changes shared code with no in_place record: nothing shows whether a change at the place '
              'the ticket names was enough' for row in _without_in_place(intent)]
    items += [field + ': ' + trace[field]['unverified'] for field in ('entry_points', 'consumers')
              if trace is not None and trace[field].get('unverified')]
    items += [hunk_id + ': ' + entry['callers']['unverified'] for hunk_id, entry in sorted(entries.items())
              if isinstance(entry.get('callers'), dict) and entry['callers'].get('unverified')]
    return items


def corpora(store, baseline, source, files):
    """(current, base) text of the repository the gate searches; `files` holds the changed paths' (before, after)."""
    from ..repositories import left_out
    absent = left_out(store.repo, baseline, source['files'])

    def now():
        texts, skipped = tracing.read_texts(store.repo, sorted({*source['files'], *absent}),
                                            {path: files[path][0] for path in absent if path in files})
        return texts, skipped + sorted(absent - files.keys())
    current = tracing.Corpus(now)
    changed = {path for path in set(baseline['files']) | set(source['files'])
               if baseline['files'].get(path) != source['files'].get(path)}

    def base():
        # An unchanged file is the same text in both versions: read once, shared.
        texts = {path: current.texts[path] for path in baseline['files'] if path not in changed and path in current.texts}
        texts.update((path, files[path][0]) for path in changed if path in files and files[path][0] is not None)
        return texts, [path for path in current.skipped if path in baseline['files'] and path not in changed]
    # Read only when a record is checked: listing hunks without evidence reads no file.
    return current, tracing.Corpus(base)


def base_versions(store, contract, task_id=None):
    """(current, base): the base is the task's recorded baseline (taken at the first run or at approval; edits may
    already follow it), else the contract's base ref (the branch may already hold work), else the tree itself."""
    from ..gates import source_snapshot
    from ..repositories import base_baseline
    from ..tasks import contract_repository
    source = source_snapshot(store, contract, task_id=task_id)
    recorded = None
    if task_id is not None:
        recorded = (read_record(store.db, 'baseline', task_id)['payload']
                    or read_record(store.db, 'approval_baseline', task_id)['payload'])
    wanted = contract_repository(store, contract)
    if recorded and recorded.get('files'):
        baseline = recorded
    elif wanted['base']:
        baseline = {**source, **base_baseline(store.repo, wanted['path'], wanted['base'], source['files'])}
    else:
        tree = tracing.read_corpus(store.repo, sorted(source['files']))
        return tree, tree
    _, files, _ = current_hunks(store, contract, task_id, baseline, source)
    return corpora(store, baseline, source, files)


def evidence_file(store, contract, task_id):
    """The trace and the ledger as the independent code review receives them (None when justification is off)."""
    if not enabled(contract):
        return None
    import hashlib
    from ..state import encode
    recorded = ledger(store, task_id)
    in_place = {row['id']: row['in_place'] for row in (contract.get('intent') or {}).get('requirements', [])
                if 'in_place' in row}
    # The claims the review judges: owner approvals and answers recorded later do not make it stale, while a list's
    # claim of an owner-approved broad impact (a marker, not the words) does, because the review should see it.
    content = encode({'note': 'The implementer\'s evidence records: claims to verify, not verdicts. Check that the '
                              'trace and each callers list miss no entry point, caller or consumer of the changed code.'
                              + (' in_place says why shared code changes: look yourself for a change at the place the '
                                 'ticket names that meets the requirement.' if in_place else ''),
                      'trace': (contract.get('intent') or {}).get('trace'),
                      **({'in_place': in_place} if in_place else {}),
                      'entries': [_claims(row) for row in recorded['entries']],
                      'held': [{name: value for name, value in row.items() if name != 'owner_answer'}
                               for row in recorded.get('held') or []]})
    return {'path': EVIDENCE_FILE, 'content': content, 'sha256': hashlib.sha256(content.encode('utf-8')).hexdigest()}


def _claims(entry):
    """A ledger entry without the owner's approvals: the implementer's claims, which the review judges."""
    row = {name: value for name, value in entry.items() if name != 'owner_approval'}
    if isinstance(row.get('callers'), dict):
        broad = 'owner_approval' in row['callers']
        row['callers'] = {name: value for name, value in row['callers'].items() if name != 'owner_approval'}
        if broad:
            row['callers']['owner_approved_broad_impact'] = True  # The reviewer sees that the list claims it.
    return row


def evidence_lists(store, contract, task_id):
    """{list id: (enumeration, version)} the independent review checks with its own searches: the trace's lists
    (base version) and each recorded callers list (current version)."""
    trace = (contract.get('intent') or {}).get('trace')
    lists = {'trace.' + field: (trace[field], 'base') for field in ('entry_points', 'consumers')} if trace else {}
    lists.update(('callers:' + row['hunk'], (row['callers'], 'current')) for row in ledger(store, task_id)['entries']
                 if isinstance(row.get('callers'), dict))
    return lists


def evidence_check_schema(schema, list_ids):
    """The review result with one evidence_check row per list: the reviewer's own searches, the places it saw the list
    miss, and its verdict."""
    import copy
    schema = copy.deepcopy(schema)
    bounded = {'type': 'string', 'minLength': 1, 'maxLength': 1000}
    schema['properties'][EVIDENCE_CHECK] = {
        'type': 'array', 'minItems': len(list_ids), 'maxItems': len(list_ids), 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['list', 'queries', 'missing', 'verdict', 'reason'],
            'properties': {
                'list': {'type': 'string', 'enum': list(list_ids)},
                'queries': {'type': 'array', 'minItems': 1, 'maxItems': MAX_REVIEW_QUERIES, 'items': {
                    'type': 'string', 'minLength': 1, 'maxLength': tracing.MAX_QUERY_CHARACTERS}},
                'missing': {'type': 'array', 'maxItems': MAX_REVIEW_QUERIES * 4, 'items': bounded},
                'verdict': {'type': 'string', 'enum': ['complete', 'incomplete']}, 'reason': bounded}}}
    schema['required'].append(EVIDENCE_CHECK)
    return schema


def evidence_check_problems(store, contract, task_id, receipt, versions):
    from ..evidence.representation import BEFORE_PREFIX
    from .justification_sessions import _payload
    lists = evidence_lists(store, contract, task_id)
    if not lists or not receipt or versions is None:
        return [], []
    rows = {row.get('list'): row for row in _payload(receipt).get(EVIDENCE_CHECK) or [] if isinstance(row, dict)}
    packet = functools.cache(lambda: reviewed_files(receipt))
    blocked, notes = [], []
    for list_id, (value, version) in sorted(lists.items()):
        row, label = rows.get(list_id), 'Evidence check: ' + list_id
        if row is None:
            blocked.append(label + ' was not checked by the independent review; run verification again')
            continue
        corpus = versions[1] if version == 'base' else versions[0]
        remedy = ': add each with ' + ('`ase task revise`, then run `ase task run ' + task_id + '` again'
                                       if list_id.startswith('trace.') else 'its effect and why, and verify again')
        listed = {tracing.at_key(place['at']) for place in value['places']}
        complete, trace = row.get('verdict') == 'complete', list_id.startswith('trace.')
        for query in row.get('queries') or []:
            try:
                tracing.validate_queries([query], 'review')
            except ValueError as error:
                notes.append(label + ': the reviewer\'s query was not run (' + str(error) + ')')
                continue
            if tracing.general(query):
                notes.append(label + ': the reviewer\'s query ' + query + ' matches any text and was not run')
                continue
            found = corpus.hits([query])
            if len(found) > tracing.MAX_PLACES:
                notes.append(label + ': the reviewer\'s query ' + query + ' finds ' + str(len(found)) + ' places, '
                             'too many to compare')
                continue
            left_out = [key for key in found if key not in listed]
            judged = [key for key in left_out if complete and (trace or _shows(packet(), corpus, key))]
            for keys, target, ending in ((judged, notes, '; the reviewer judges the list complete'),
                                         ([key for key in left_out if key not in judged], blocked, remedy)):
                if keys:
                    target.append(label + ' leaves out ' + str(len(keys)) + ' place(s) the reviewer\'s search ' + query
                                  + ' finds (' + ', '.join(keys[:10]) + ')' + ending)
        cited = [(path.removeprefix(BEFORE_PREFIX), line) for item in row.get('missing') or []
                 for path, line in filter(None, map(tracing.place, tracing.citations(item)))]
        named = [found for found in cited if corpus.exists(*found) and found[0] + ':' + str(found[1]) not in listed]
        unknown = [path + ':' + str(line) for path, line in cited if not corpus.exists(path, line)]
        if unknown:
            notes.append(label + ': places the reviewer names that do not exist in the ' + version + ' version: '
                         + ', '.join(unknown[:10]))
        if named:
            blocked.append(label + ' leaves out places the reviewer names ('
                           + ', '.join(path + ':' + str(line) for path, line in named[:10]) + ')' + remedy)
        elif row.get('verdict') == 'incomplete':
            blocked.append(label + ' is judged incomplete by the independent review: ' + str(row.get('reason'))[:300])
    return blocked, notes


def _shows(packet, corpus, key):
    path, _, line = key.rpartition(':')
    return corpus.lines(path)[int(line) - 1] in packet.get(path, '')


def reviewed_evidence(receipt):
    """The evidence records the independent code review was given, or None when its packet carried none."""
    return reviewed_files(receipt).get(EVIDENCE_FILE)


def reviewed_files(receipt):
    from ..evidence.compact import expand_packet
    from ..protocol import decode_json
    from ..runner import verify_receipt
    try:
        verify_receipt(receipt, require_current_policy=False)
        with open(receipt['artifacts']['request']['path'], 'rb') as stream:
            request = decode_json(stream.read())
        files = expand_packet(request['source_packet'])['files']
    except (ValueError, OSError, KeyError, TypeError):
        return {}
    return {row['path']: row['content'] for row in files}


def _structural(hunk):
    """The problem of a hunk that adds a file, registration or global handler, or changes a project's shape, without
    an implements chain."""
    kinds = [STRUCTURAL_NAMES[kind] for kind in hunk.get('structural') or [] if kind in STRUCTURAL_NAMES]
    if not kinds:
        return []
    return ['adds ' + ', '.join(kinds) + ' without an implements chain: trace it to the requirement it implements, or '
            'if it handles something the ticket did not name, revert it and hold it as an owner question']


def entry_problems(store, intent, entries, hunk, hunks=None):
    """Why this hunk's ledger entry does not justify it ([] when it does). hunks: the whole current diff."""
    entry = entries.get(hunk['id'])
    if entry is None:
        return ['no ledger entry'] + _structural(hunk) + _search_problems(store, intent, hunk, {})
    problems = []
    why = entry['why'].strip()
    if len(why) > MAX_WHY_CHARACTERS or FREE_FORM_WHY.fullmatch(why):
        problems.append('why must be one concrete sentence a lead can check against the ticket')
    if REFACTOR.match(entry['reason'].strip()):
        return problems + ['refactoring is done only when the owner asks for it (record that request as a requirement); revert this hunk and name the place as a suggestion in the report']
    if FINDING.match(entry['reason'].strip()):
        return problems + [HELD]
    problems += _search_problems(store, intent, hunk, entry)
    requirements = {row['id']: row for row in intent['requirements']}
    reason, chain, implemented = entry['reason'].strip(), [hunk['id']], None
    while True:
        match = IMPLEMENTS.fullmatch(reason)
        if match:
            implemented = match.group(1)
            if implemented not in requirements:
                problems.append('reason names unknown requirement ' + implemented)
                implemented = None
            break
        match = REQUIRED_BY.fullmatch(reason)
        if not match and FINDING.match(reason):
            problems.append('required_by a held finding (' + chain[-1] + '): revert this hunk with it')
            break
        if not match:
            problems.append('reason must be implements:Rk or required_by:<hunk id>, not "' + reason[:80] + '"')
            break
        target = match.group(1)
        if target in chain:
            problems.append('required_by chain is circular')
            break
        chain.append(target)
        if len(chain) - 1 > MAX_CHAIN_LINKS:
            problems.append('required_by chain is deeper than ' + str(MAX_CHAIN_LINKS))
            break
        if target not in entries:
            problems.append('required_by names a hunk that is not in the current diff or has no ledger entry: ' + target)
            break
        reason = entries[target]['reason'].strip()
    if implemented is None:
        problems += _structural(hunk)
    allowed = set(requirements[implemented].get('changes', [])) if implemented else set()
    needing = [name for name in hunk['categories'] if name not in allowed]
    if hunk.get('opaque') and _approval_problem(store, entry.get('owner_approval')) is not None:
        # Lines were not compared, so no unchanged category can be ruled out: fail closed.
        problems.append('a whole-file change not compared by line needs owner_approval')
    if needing:
        approval = entry.get('owner_approval')
        if approval is None:
            problems.append('touches unchanged ' + ', '.join(needing) + ' without owner_approval')
        else:
            problem = _approval_problem(store, approval)
            if problem:
                problems.append(problem)
    return problems


def chain_root(entries, hunk_id):
    """The hunk at the end of this hunk's required_by chain (itself when it implements a requirement)."""
    seen = [hunk_id]
    while hunk_id in entries:
        match = REQUIRED_BY.fullmatch(entries[hunk_id]['reason'].strip())
        if not match or match.group(1) in seen or len(seen) > MAX_CHAIN_LINKS + 1:
            break
        hunk_id = match.group(1)
        seen.append(hunk_id)
    return hunk_id


def ledger(store, task_id):
    return (read_record(store.db, LEDGER_KIND, task_id)['payload'] or {}).get('ledger') or {'version': 1, 'entries': []}


def held(store, task_id):
    """The findings held for the owner, each with whether an owner answer is recorded and a captured prompt backs it."""
    rows = []
    for row in ledger(store, task_id).get('held') or []:
        answer = row.get('owner_answer')
        answered = answer is not None and _approval_problem(store, answer) is None
        rows.append({**row, 'answered': answered, 'verified': answered and isinstance(answer, str)})
    return rows


def current_entries(store, task_id, hunks):
    """Ledger entries of hunks in the current diff: an entry for a vanished or invented hunk justifies nothing."""
    current = {hunk['id'] for hunk in hunks}
    return {row['hunk']: row for row in ledger(store, task_id)['entries'] if row['hunk'] in current}


def approvals(store, hunks, entries):
    """Every owner approval the ledger cites, with whether a captured prompt backs it (quotes are not verified)."""
    rows = []
    for hunk in hunks:
        entry = entries.get(hunk['id']) or {}
        for approval, categories in ((entry.get('owner_approval'), hunk['categories']),
                                     ((entry.get('callers') or {}).get('owner_approval'), ['broad callers'])):
            if approval is not None:
                verified = isinstance(approval, str) and _approval_problem(store, approval) is None
                rows.append({'hunk': hunk['id'], 'categories': categories, 'approval': approval, 'verified': verified})
    return rows


def task_repository(store, contract):
    from ..repositories import repository_path
    from ..tasks import contract_repository
    return repository_path(store.repo, contract_repository(store, contract)['path'])


def ledger_gate(store, contract, task_id, hunks, versions=None):
    """Blocked reasons: one line per unjustified hunk, naming the hunk and why it is blocked, then what the intent's
    trace and the held findings' evidence lack. versions: (current, base) corpora the recorded searches run on."""
    intent = contract.get('intent')
    if intent is None:
        return ['Change justification: intent contract missing; add intent (problem, requirements, unchanged, trace) '
                'before implementation']
    current, before = versions or (None, None)
    entries = current_entries(store, task_id, hunks)
    blocked = []
    for hunk in hunks:
        problems = (entry_problems(store, intent, entries, hunk, hunks)
                    + evidence_problems(store, hunk, entries.get(hunk['id']), current, before))
        if problems:
            blocked.append('Change justification: hunk ' + hunk['id'] + ' (' + hunk['header'] + ') blocked: '
                           + '; '.join(problems))
    if versions is not None:
        blocked += trace_problems(intent, before, current, {hunk["path"] for hunk in hunks})
        for row in ledger(store, task_id).get('held') or []:
            missing = tracing.missing_citations(row['evidence'], current, before)
            if missing:
                blocked.append('Change justification: held finding "' + row['finding'][:80] + '" cites lines that do '
                               'not exist: ' + ', '.join(missing[:10]))
    return blocked


def changed_texts(store, baseline, source):
    import subprocess
    from ..evidence.packets import _BaselineBlobs
    blobs, files, unreadable = _BaselineBlobs(store.repo, baseline), {}, []
    changed = sorted(path for path in set(baseline['files']) | set(source['files'])
                     if baseline['files'].get(path) != source['files'].get(path))
    blobs.prefetch(path for path in changed if path in baseline['files'])
    for path in changed:
        before_hash, after_hash = baseline['files'].get(path), source['files'].get(path)
        before = after = None
        try:
            if before_hash is not None:
                before = blobs.blob(path, before_hash.removesuffix(':x').rsplit(':', 1)[-1])['content']
            if after_hash is not None:
                with open(store.repo / path, encoding='utf-8', newline='') as stream:
                    after = stream.read()
                if '\0' in after:
                    raise ValueError('binary content')
        except (ValueError, OSError, UnicodeError, subprocess.SubprocessError):
            unreadable.append(path)
            continue
        files[path] = (before, after)
    return files, unreadable


def current_hunks(store, contract, task_id, baseline, source):
    """(hunks, {path: (before, after)}, problems) of the task's diff against its recorded baseline."""
    from .hunks import diff_hunks, load_patterns, opaque_hunk, project_enums
    if not baseline:
        return [], {}, ['Change justification: source baseline missing; the diff cannot be computed']
    try:
        patterns = load_patterns(store.repo)
    except ValueError as error:
        return [], {}, ['Change justification: ' + str(error)]
    files, unreadable = changed_texts(store, baseline, source)
    from ..repositories import left_out
    absent = left_out(store.repo, baseline, source['files'])
    own = {path: versions for path, versions in files.items() if path not in absent}
    # Binary, non-UTF-8, oversized or unavailable: one opaque hunk that still needs its ledger entry.
    opaque = [opaque_hunk(path, baseline['files'].get(path), source['files'].get(path), patterns)
              for path in unreadable if path not in absent]
    hunks = diff_hunks([(path, before, after) for path, (before, after) in own.items()], patterns,
                       project_enums(store.repo, patterns, list(source['files'])))
    # A mode-only or line-ending-only change alters the file hash but no line: it is a hunk too.
    texts = {hunk['path'] for hunk in hunks}
    opaque.extend(opaque_hunk(path, baseline['files'].get(path), source['files'].get(path), patterns)
                  for path in own if path not in texts)
    return sorted(hunks + opaque, key=lambda hunk: hunk['path']), files, []


def merged_work(store, contract, baseline):
    from ..inspection import safe_git
    from ..repositories import repository_path
    from ..tasks import contract_repository
    commit = (baseline or {}).get('commit')
    repo = repository_path(store.repo, contract_repository(store, contract)['path'])
    if not commit or not safe_git(repo, 'rev-list', '--merges', '--max-count=1', commit + '..HEAD', check=False):
        return None
    return ('The branch merged other commits after this task started (' + commit[:12] + '), so hunks in files you did not '
            'change come from that merge. To leave them out, set `repository` to {path, base} with `ase task revise`, where '
            'base is the commit `git merge-base <the merged branch> HEAD` prints, and have the plan approved again')


def justification_gate(store, contract, task_id, current, baseline, source):
    """(blocked, rejected, report) of all deterministic and independent justification checks at the whole-task gate."""
    if not enabled(contract):
        return [], [], None
    from ..evidence.representation import known_sessions, review_session_verdict
    from .ablation import ablation_gate
    from . import justification_sessions as sessions
    from ..evidence.representation import part_key, parts
    from ..findings import _journal_request
    from .complexity import count
    from .hunks import load_patterns
    hunks, files, problems = current_hunks(store, contract, task_id, baseline, source)
    versions = corpora(store, baseline, source, files) if baseline else None
    blocked = problems + ledger_gate(store, contract, task_id, hunks, versions)
    merged = merged_work(store, contract, baseline) if blocked and hunks else None
    blocked += ['Change justification: ' + merged] if merged else []
    entries = current_entries(store, task_id, hunks)
    stale = _review_evidence_problems(store, contract, task_id)
    blocked += stale
    review_notes = []
    if not stale:
        checked, review_notes = evidence_check_problems(
            store, contract, task_id, read_record(store.db, 'verification', task_id + ':review')['payload'], versions)
        blocked += checked
    try:
        _, totals = count(hunks, load_patterns(store.repo))
    except ValueError:
        totals = {}  # The pattern error is already a blocked reason from current_hunks.
    ablation_blocked, gaps = ablation_gate(store, task_id, current['fingerprint'], current['checks'], hunks, entries)
    blocked += ablation_blocked
    rejected = []
    report = {'hunks': [hunk['id'] for hunk in hunks], 'coverage_gaps': gaps, 'author_questions': [],
              'new_things': totals, 'approvals': approvals(store, hunks, entries), 'held': held(store, task_id),
              'unverified': ((unverified(contract['intent'], entries) if 'intent' in contract else []) + review_notes
                             + (broad_notes(store, entries, versions[0]) if versions is not None else [])),
              'note': 'Ablation is relative to the task\'s own tests; author answers and quote-only approvals are '
                      'implementer-recorded claims, reported for the human reviewer. The gate reruns the recorded '
                      'searches and checks cited lines exist; whether a search was the right one is the independent '
                      'review\'s judgment, and unverified lists what the implementer states was not checked.'}
    if versions is not None and versions[0].skipped:
        report['unverified'].append('the gate\'s searches skipped ' + str(len(versions[0].skipped)) + ' file(s) over '
                                    '1 MiB or not UTF-8 text, for example ' + ', '.join(versions[0].skipped[:3]))
    keys = {purpose: sessions.key(task_id, None, purpose) for purpose in sessions.PURPOSES}
    from .blind import key as blind_key
    # Each pass must be its own session: never the implementation's, another verifier's or the other pass's.
    executions, seen = known_sessions(store, task_id, None, current, extra=[
        ('verification_blind', blind_key(task_id, None)),
        *(('verification_part', part_key(task_id, None, part['id'])) for part in parts(contract))])
    for purpose, item in keys.items():
        receipt = read_record(store.db, 'verification_justification', item)['payload']
        label = sessions.TITLES[purpose]
        # These sessions never see the ledger that would settle their open questions: report them, do not block.
        session_blocked, session_rejected = review_session_verdict(store, contract, current, receipt, label,
                                                                   executions, seen, {},
                                                                   unverified_notes=report['unverified'])
        blocked += session_blocked
        rejected += session_rejected
        if session_blocked or session_rejected:
            continue
        if purpose == sessions.BLIND:
            rejected += sessions.blind_gate(contract, entries, hunks, receipt, store)
        elif purpose == sessions.COMPLEXITY:
            judged = _journal_request(receipt)['handoff']['new_things']
            found, report['owner_decided'] = sessions.complexity_gate(receipt, judged, entries, store)
            report['rejected_simplifications'] = sessions.rejected_simplifications(receipt)
            rejected += found
        else:
            author_blocked, report['author_questions'] = sessions.author_gate(store, contract, task_id, receipt, entries,
                                                                             versions)
            blocked += author_blocked
    report['open_findings'] = rejected
    return blocked, rejected, report


def _review_evidence_problems(store, contract, task_id):
    """The independent code review must have judged the current trace and ledger, not earlier or no records."""
    receipt = read_record(store.db, 'verification', task_id + ':review')['payload']
    current = evidence_file(store, contract, task_id)
    reviewed = reviewed_evidence(receipt) if receipt and current is not None else None
    if not receipt or current is None or reviewed == current['content']:
        return []
    if reviewed is None:
        return ['Change justification: the independent code review ran without the trace and ledger (an earlier '
                'runtime, or a review before they were recorded); run verification again so it checks them']
    return ['Change justification: the independent code review did not judge the current trace and ledger (they were '
            'recorded or changed after it ran); run verification again so it checks them against the code']
