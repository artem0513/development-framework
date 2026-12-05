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
cancellation check), the sibling members for a shared helper's new member named with a word of the task, and the
callers checked where a throw, raise or null return appears in or disappears from an existing code file; a change of
what those callers see is the owner's decision. Independent blind justification, hunk ablation and the skeptical-lead pass add
their own verdicts (see review/justification_sessions.py and review/ablation.py).
Opt in with `change_justification: {"version": 1}`; new CLI tasks set it.
"""
import re

from ..profiles import has_software
from ..state import read_record, text
from .hunks import CATEGORIES, REPEATED_CONDITION, STRUCTURAL, identifier_words
from .justification_sessions import PATTERN_CITATION

POLICY = {'version': 1}
LEDGER_KIND = 'justification_ledger'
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
MAX_TEXT_CHARACTERS = 2000
MAX_REQUIREMENTS = 50
MAX_ENTRIES = 2000


def validate_policy(value):
    if value != POLICY:
        raise ValueError('change_justification must be {"version": 1}')
    return value


def enabled(contract):
    return contract.get('change_justification') == POLICY and has_software(contract)


def validate_intent(value):
    """The intent contract: problem, how the codebase handles the concern, requirements R1..Rn and what must stay unchanged."""
    if not isinstance(value, dict) or set(value) - {'problem', 'pattern', 'requirements', 'unchanged'}:
        raise ValueError('intent holds problem, pattern, requirements and unchanged')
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
        if (not isinstance(row, dict) or set(row) - {'id', 'text', 'changes'} or not isinstance(row.get('id'), str)
                or not REQUIREMENT_ID.fullmatch(row['id']) or row['id'] in seen):
            raise ValueError('Each intent requirement needs a unique id R1..Rn and text')
        seen.add(row['id'])
        text(row.get('text'), 'intent requirement ' + row['id'], limit=MAX_TEXT_CHARACTERS)
        changes = row.get('changes', [])
        if not isinstance(changes, list) or any(item not in CATEGORIES for item in changes):
            raise ValueError('intent requirement ' + row['id'] + ' changes may name only: ' + ', '.join(CATEGORIES))
    unchanged = value.get('unchanged')
    if not isinstance(unchanged, list) or not all(isinstance(item, str) and item.strip() for item in unchanged):
        raise ValueError('intent.unchanged lists the default categories plus any project-specific items')
    missing = [name for name in CATEGORIES if name not in unchanged]
    if missing:
        raise ValueError('intent.unchanged must keep the default categories: ' + ', '.join(missing))
    return value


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
        raise ValueError('The change ledger is {"version": 1, "entries": [...]} with an optional "held" list')
    entries = value['entries']
    if not isinstance(entries, list) or len(entries) > MAX_ENTRIES:
        raise ValueError('Ledger entries must be a list of at most ' + str(MAX_ENTRIES))
    seen = set()
    for row in entries:
        if (not isinstance(row, dict) or set(row) - {'hunk', 'reason', 'why', 'owner_approval', 'coverage_gap', 'search'}
                or not {'hunk', 'reason', 'why'} <= set(row) or not isinstance(row['hunk'], str) or row['hunk'] in seen):
            raise ValueError('Each ledger entry needs a unique hunk, a reason and why')
        seen.add(row['hunk'])
        for field in ('reason', 'why'):
            text(row[field], 'ledger ' + field, limit=MAX_TEXT_CHARACTERS)
        if 'coverage_gap' in row:
            text(row['coverage_gap'], 'ledger coverage_gap', limit=MAX_TEXT_CHARACTERS)
        if 'search' in row:
            validate_search(row['search'])
    held = value.get('held', [])
    if not isinstance(held, list) or len(held) > MAX_HELD:
        raise ValueError('Ledger held must be a list of at most ' + str(MAX_HELD) + ' findings')
    for row in held:
        if not isinstance(row, dict) or not set(HELD_FIELDS) <= set(row) <= {*HELD_FIELDS, 'owner_answer'}:
            raise ValueError('Each held finding needs finding, evidence, question and recommendation '
                             '(and owner_answer once the owner answered)')
        for field in HELD_FIELDS:
            text(row[field], 'held ' + field, limit=MAX_TEXT_CHARACTERS)
        if not PATTERN_CITATION.search(row['evidence']):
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
            or not all(isinstance(item, str) and PATTERN_CITATION.search(item) for item in checked)):
        raise ValueError('search checked lists 1 to ' + str(MAX_SEARCHED) + ' places, each citing path:line')
    for field in ('found', 'decision'):
        text(value[field], 'search ' + field, limit=MAX_TEXT_CHARACTERS)
    return value


def _task_words(intent):
    """The words of the task as its intent states it (problem and requirements), compared like identifier words."""
    texts = [intent.get('problem', '')] + [row.get('text', '') for row in intent.get('requirements', [])]
    return {word for text in texts for token in re.findall(r'[A-Za-z]+', text) for word in identifier_words(token)}


def _search_problems(store, intent, hunk, entry):
    """Problems of a hunk that introduces a value, a condition over members of a known set, defensive code, a
    task-named member of a shared helper or a change to what callers see on failure without a search record, or
    repeats a new value or such a condition per consumer."""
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
    if hunk.get('failure_lines'):
        added.append('a change to what callers see on failure (' + ', '.join(hunk['failure_lines']) + ')')
        guidance.append("before changing what code returns or throws on failure, find its callers and what they rely "
                        "on; a change for callers outside the ticket's flow is the owner's decision unless the ticket "
                        "asks for that contract to change: name those callers and the options with their trade-offs, "
                        "hold the dependent code and record the reply as owner_approval")
    if added:
        try:
            validate_search(entry.get('search'))
        except ValueError as error:
            problems.append('adds ' + ' and '.join(added) + ' without a valid search record (' + str(error) + '): '
                            + '; '.join(guidance) + '; record in the entry\'s search where you looked (the source, '
                            'the callee, the callers or two or three siblings in the same file, class or module), what '
                            'you found and why the change reuses or follows it, or why it departs or there is none')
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


def _comment_problems(store, hunk, entry):
    """The problem of a hunk that adds code comments, commented-out code included, unless the owner approved them."""
    if not hunk.get('comments') or _approval_problem(store, entry.get('owner_approval')) is None:
        return []
    return ['adds code comments (' + '; '.join(hunk['comments'][:3]) + '): remove them, since the owner allows no new '
            "comment in code (commented-out code included), or record the owner's approval as owner_approval"]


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
        return (['no ledger entry'] + _structural(hunk) + _search_problems(store, intent, hunk, {})
                + _comment_problems(store, hunk, {}))
    problems = []
    why = entry['why'].strip()
    if len(why) > MAX_WHY_CHARACTERS or FREE_FORM_WHY.fullmatch(why):
        problems.append('why must be one concrete sentence a lead can check against the ticket')
    if REFACTOR.match(entry['reason'].strip()):
        return problems + ['refactoring is done only when the owner asks for it (record that request as a requirement); revert this hunk and name the place as a suggestion in the report']
    if FINDING.match(entry['reason'].strip()):
        return problems + [HELD]
    problems += _search_problems(store, intent, hunk, entry) + _comment_problems(store, hunk, entry)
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
        approval = (entries.get(hunk['id']) or {}).get('owner_approval')
        if approval is not None:
            verified = isinstance(approval, str) and _approval_problem(store, approval) is None
            rows.append({'hunk': hunk['id'], 'categories': hunk['categories'], 'approval': approval, 'verified': verified})
    return rows


def task_repository(store, contract):
    from ..repositories import repository_path
    from ..tasks import contract_repository
    return repository_path(store.repo, contract_repository(store, contract)['path'])


def ledger_gate(store, contract, task_id, hunks):
    """Blocked reasons: one line per unjustified hunk, naming the hunk and why it is blocked."""
    intent = contract.get('intent')
    if intent is None:
        return ['Change justification: intent contract missing; add intent (problem, requirements, unchanged) '
                'before implementation']
    entries = current_entries(store, task_id, hunks)
    blocked = []
    for hunk in hunks:
        problems = entry_problems(store, intent, entries, hunk, hunks)
        if problems:
            blocked.append('Change justification: hunk ' + hunk['id'] + ' (' + hunk['header'] + ') blocked: '
                           + '; '.join(problems))
    return blocked


def current_hunks(store, contract, task_id, baseline, source):
    """(hunks, {path: (before, after)}, problems) of the task's diff against its recorded baseline."""
    import subprocess
    from ..evidence.packets import _BaselineBlobs
    from .hunks import diff_hunks, load_patterns, opaque_hunk, project_enums
    if not baseline:
        return [], {}, ['Change justification: source baseline missing; the diff cannot be computed']
    try:
        patterns = load_patterns(store.repo)
    except ValueError as error:
        return [], {}, ['Change justification: ' + str(error)]
    blobs, files, opaque = _BaselineBlobs(store.repo, baseline), {}, []
    changed = sorted(path for path in set(baseline['files']) | set(source['files'])
                     if baseline['files'].get(path) != source['files'].get(path))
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
            # Binary, non-UTF-8, oversized or unavailable: one opaque hunk that still needs its ledger entry.
            opaque.append(opaque_hunk(path, before_hash, after_hash, patterns))
            continue
        files[path] = (before, after)
    hunks = diff_hunks([(path, before, after) for path, (before, after) in files.items()], patterns,
                       project_enums(store.repo, patterns, list(source['files'])))
    # A mode-only or line-ending-only change alters the file hash but no line: it is a hunk too.
    texts = {hunk['path'] for hunk in hunks}
    opaque.extend(opaque_hunk(path, baseline['files'].get(path), source['files'].get(path), patterns)
                  for path in files if path not in texts)
    return sorted(hunks + opaque, key=lambda hunk: hunk['path']), files, []


def justification_gate(store, contract, task_id, current, baseline, source):
    """(blocked, rejected, report) of all deterministic and independent justification checks at the whole-task gate."""
    if not enabled(contract):
        return [], [], None
    from ..evidence.representation import known_sessions, review_session_verdict
    from .ablation import ablation_gate
    from . import justification_sessions as sessions
    from ..evidence.representation import part_key, parts
    from .complexity import count
    from .hunks import load_patterns
    hunks, _, problems = current_hunks(store, contract, task_id, baseline, source)
    blocked = problems + ledger_gate(store, contract, task_id, hunks)
    entries = current_entries(store, task_id, hunks)
    try:
        new_things, totals = count(hunks, load_patterns(store.repo))
    except ValueError:
        new_things, totals = [], {}  # The pattern error is already a blocked reason from current_hunks.
    ablation_blocked, gaps = ablation_gate(store, task_id, current['fingerprint'], current['checks'], hunks, entries)
    blocked += ablation_blocked
    rejected = []
    report = {'hunks': [hunk['id'] for hunk in hunks], 'coverage_gaps': gaps, 'author_questions': [],
              'new_things': totals, 'approvals': approvals(store, hunks, entries), 'held': held(store, task_id),
              'note': 'Ablation is relative to the task\'s own tests; author answers and quote-only approvals are '
                      'implementer-recorded claims, reported for the human reviewer.'}
    keys = {purpose: sessions.key(task_id, None, purpose) for purpose in sessions.PURPOSES}
    from .blind import key as blind_key
    # Each pass must be its own session: never the implementation's, another verifier's or the other pass's.
    executions, seen = known_sessions(store, task_id, None, current, extra=[
        ('verification_blind', blind_key(task_id, None)),
        *(('verification_part', part_key(task_id, None, part['id'])) for part in parts(contract))])
    for purpose, item in keys.items():
        receipt = read_record(store.db, 'verification_justification', item)['payload']
        label = sessions.TITLES[purpose]
        session_blocked, session_rejected = review_session_verdict(store, contract, current, receipt, label,
                                                                   executions, seen, {})
        blocked += session_blocked
        rejected += session_rejected
        if session_blocked or session_rejected:
            continue
        if purpose == sessions.BLIND:
            rejected += sessions.blind_gate(contract, entries, hunks, receipt, store)
        elif purpose == sessions.COMPLEXITY:
            found, report['owner_decided'] = sessions.complexity_gate(receipt, new_things, entries, store)
            rejected += found
        else:
            author_blocked, report['author_questions'] = sessions.author_gate(store, contract, task_id, receipt, entries)
            blocked += author_blocked
    return blocked, rejected, report
