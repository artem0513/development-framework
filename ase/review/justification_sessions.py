"""Result validators that run as independent sessions over the ticket, the confirmed contract and the diff.

They get the original request, the confirmed intent, the changed source with its base versions,
the surrounding code and the host-computed hunk list; never the plan, proposal, change ledger or
the implementer's reasoning.
- The blind reader explains each hunk from the ticket alone: a requirement or `cannot justify`
  (restructuring the ticket does not ask for included). The gate compares that with the ledger.
- The ticket-author view asks the most uncomfortable questions; each needs an answer grounded in
  the questioned hunk's requirement or an owner approval, with the `path:line` evidence that settles
  it (`ase task author-answers`). Questions and answers go into the final report.
- The complexity validator gets the script's list of new things and flags workarounds and pattern gaps.
- All three ask whether the codebase owner would expect a value or rule to live, or be enforced,
  elsewhere given the codebase's existing pattern for its class. From the blind reader and the
  complexity validator such a claim is a finding only with a cited `path:line` of that pattern.
"""
import copy
import re

from ..state import hash_value, read_record, transaction, write_record
from .hunks import CATEGORIES

BLIND = 'blind_justification'
AUTHOR = 'ticket_author_view'
COMPLEXITY = 'complexity_review'
PURPOSES = (BLIND, AUTHOR, COMPLEXITY)
LABELS = {BLIND: 'justification_blind', AUTHOR: 'justification_author', COMPLEXITY: 'justification_complexity'}
TITLES = {BLIND: 'Blind reader', AUTHOR: 'Ticket-author view', COMPLEXITY: 'Complexity check'}
ANSWERS_KIND = 'justification_author_answers'
CANNOT_JUSTIFY = 'cannot justify'
NONE_FOUND = 'none found'
WORKAROUNDS = ('consumer compensates for a source fault', 'flag compensates for the change\'s own side effect',
               'patches a symptom instead of the cause')
PATTERN_GAPS = ('value hardcoded or repeated where the codebase has a configuration or settings pattern for its class',
                'rule enforced on one tier where the pattern enforces it on the server too')
# A claim that the codebase keeps or enforces something elsewhere names that place: a file with an
# extension and a line, as in "src/Options/UploadOptions.cs:12". Without one it is a hunch, not a finding.
# The extension starts with a letter, so a ratio such as "1.5:1" is no citation.
PATTERN_CITATION = re.compile(r'[\w.\\/-]+\.[A-Za-z]\w*:\d+')
MAX_QUESTIONS = 5
# An answer cites the few lines that settle its question; a longer list is a scan, not an answer.
MAX_EVIDENCE = 10
MAX_FIELD_CHARACTERS = 1000
MAX_HUNK_LINES = 400
WITHHELD = ('Validation pass: the plan, proposal, change ledger, implementation notes and earlier verdicts are '
            'withheld. Judge the diff against the ticket, its confirmed contract and the surrounding code only.')
ELSEWHERE = ('would the codebase owner expect this value or rule to live, or be enforced, elsewhere given how the '
             'codebase already handles its class of concern (an options class or configuration, a settings endpoint or '
             'service, a server-side check, one shared default)?')
IN_PLACE = ('Search for two or three places handling the same class. Where that pattern is an inline condition at the '
            'producer, an inline condition is in place; a condition derived from an existing mapping or other single '
            'source of truth is in place, not over-engineering.')
# The gate reports these sessions' unverified material instead of blocking on it (justification_gate).
UNVERIFIED_NOTE = (' What you list in unverified_material reaches the owner as a note and does not block; anything '
                   'that must block belongs in the fields this pass defines.')
INSTRUCTIONS = {
    BLIND: ('Blind reader. Explain every hunk in handoff.hunks from the ticket and its confirmed requirements (R1..Rn) '
            'alone. Give the requirement it serves; a test, or code a requirement\'s hunks need, takes that requirement. '
            'Refactoring is done only when a requirement asks for it: a hunk that restructures code no requirement needs, '
            'or any other hunk the ticket does not need, is "' + CANNOT_JUSTIFY + '", however reasonable it looks. '
            'Mark whether it changes behaviour and which unchanged categories it touches; a changed observable contract '
            '(null versus throw, the errors it throws, its side effects) of an existing method touches signatures. '
            'Also ask for each hunk: ' + ELSEWHERE + ' ' + IN_PLACE + ' Set expected_elsewhere to true only when the '
            'answer is yes, and then put that existing pattern as path:line and why in elsewhere; otherwise set it to '
            'false and leave elsewhere empty. Leave findings empty.' + UNVERIFIED_NOTE),
    AUTHOR: ('Ticket-author view. You wrote this ticket and see only it, its confirmed contract and the diff '
             '(handoff.hunks). Ask the most uncomfortable questions you would ask before accepting it, up to five, each '
             'tied to one hunk: why was this moved, why can everyone see this now, why a new type here, why does this '
             'signature change, why is this needed for my ticket at all. Ask about what looks least justified. When '
             'you can cite the existing pattern as path:line, one question may also be: ' + ELSEWHERE + ' ' + IN_PLACE
             + ' Leave findings empty.' + UNVERIFIED_NOTE),
    COMPLEXITY: ('Complexity and workaround check. handoff.new_things lists what the diff adds (types, exceptions, '
                 'functions, parameters, flags, conditions, endpoints, extension points), counted by a script that '
                 'also searched the whole repository: hits are places that repeat its lines, literals or calls, '
                 'similar_names only a hint. For each, cite as path:line the existing mechanism (a hit or another place in the '
                 'supplied code) that already does the same, or answer "' + NONE_FOUND + '". Answer every hit in '
                 'hit_answers: fits is true when that place could replace the new thing, else false with the concrete reason '
                 'in why. Cite one only when it could replace '
                 'the new thing; when the new thing already uses or extends that existing mechanism (a field added to the '
                 'existing settings record, a condition derived from the existing mapping), answer "' + NONE_FOUND + '" '
                 'and say so in reason. List in existing_alternatives any '
                 'hunk that an existing way in the codebase (a sibling endpoint, guard, helper or pattern) does more '
                 'simply, citing it as path:line; that includes shared code changed for one place when a change at that '
                 'place (its own code, configuration or styles, an option the shared code already has) meets the '
                 'requirement without copying the shared code, unless the shared code itself gave a wrong result. '
                 'Read the diff as a whole for duplicated rules, repeated traversals or '
                 'lookups by id, several sources of one state, temporary collections, needless branches, unused '
                 'parameters and wrappers without a responsibility of their own: such a row names the change in existing '
                 'and, in reason, the test or trace (path:line) showing that access checks, validation, exact responses, '
                 'the order of actions and errors, the number of queries, limits, partial failures, transactions and side '
                 'effects stay. A simpler variant that loses one of them is no alternative: list it in '
                 'rejected_simplifications with the concrete regression. Every list may stay empty. Separately list '
                 'workarounds (timers, retries, unagreed fallbacks, swallowed errors, weaker types and disabled checks '
                 'or tests that hide a fault count): a '
                 'consumer compensating instead of a fix at the source, a flag that compensates for the change\'s own '
                 'side effect, or a symptom patched instead of its cause. Separately list pattern_gaps, asking for each '
                 'hunk: ' + ELSEWHERE + ' ' + IN_PLACE + ' A gap is a value hardcoded or repeated per consumer where the codebase keeps '
                 'values of its class in configuration or an options class exposed through its settings channel, or a '
                 'rule users can bypass by calling the server that the diff enforces on one tier only where the codebase '
                 'enforces such rules on the server too (not when the server already enforces it or the ticket limits '
                 'the scope to the client). Cite the existing pattern as path:line in pattern. Leave findings empty.'
                 + UNVERIFIED_NOTE),
}


def hunk_view(hunks):
    """What the sessions get of each hunk: id, place, removed and added lines (bounded)."""
    return [{'id': hunk['id'], 'path': hunk['path'], 'header': hunk['header'],
             'removed': hunk['removed'][:MAX_HUNK_LINES], 'added': hunk['added'][:MAX_HUNK_LINES]} for hunk in hunks]


def packet(logical, contract):
    """The blind review's packet, with the ticket and confirmed intent as its requirements."""
    from .blind import blind_packet
    view = blind_packet(logical)
    intent = contract.get('intent') or {}
    requirements = [contract.get('request', ''), 'Problem: ' + str(intent.get('problem', '')),
                    *(row['id'] + ': ' + row['text'] for row in intent.get('requirements', [])),
                    'Must stay unchanged: ' + '; '.join(CATEGORIES.get(item, item) for item in intent.get('unchanged', []))]
    return {**view, 'requirements': requirements, 'coverage': {**view['coverage'], 'blind': WITHHELD}}


def schema(base, purpose, hunk_ids, requirement_ids, new_things=()):
    value = copy.deepcopy(base)
    bounded = {'type': 'string', 'minLength': 1, 'maxLength': MAX_FIELD_CHARACTERS}
    hunk = {'type': 'string', 'enum': list(hunk_ids)}
    fields = {}
    if purpose == BLIND:
        row = {'hunk_id': hunk, 'justification': {'type': 'string', 'enum': [*requirement_ids, CANNOT_JUSTIFY]},
               'behaviour_changing': {'type': 'boolean'},
               'categories': {'type': 'array', 'items': {'type': 'string', 'enum': list(CATEGORIES)}}, 'reason': bounded,
               'expected_elsewhere': {'type': 'boolean'}, 'elsewhere': {'type': 'string', 'maxLength': MAX_FIELD_CHARACTERS}}
        fields['hunk_justifications'] = (row, {'minItems': len(hunk_ids), 'maxItems': len(hunk_ids)})
    elif purpose == AUTHOR:
        fields['author_questions'] = ({'hunk_id': hunk, 'question': bounded},
                                      {'minItems': 1 if hunk_ids else 0, 'maxItems': MAX_QUESTIONS})
    else:
        fields['existing_mechanisms'] = ({'item': {'type': 'integer', 'minimum': 1, 'maximum': max(1, len(new_things))},
                                          'existing': bounded, 'reason': bounded},
                                         {'minItems': len(new_things), 'maxItems': len(new_things)})
        hits = [hit['at'] for thing in new_things for hit in thing.get('hits', [])]
        if hits:
            fields['hit_answers'] = ({'item': {'type': 'integer', 'minimum': 1, 'maximum': len(new_things)},
                                      'at': {'type': 'string', 'enum': sorted(set(hits))}, 'fits': {'type': 'boolean'},
                                      'why': bounded}, {'minItems': len(hits), 'maxItems': len(hits)})
        fields['existing_alternatives'] = ({'hunk_id': hunk, 'existing': bounded, 'reason': bounded},
                                           {'maxItems': len(hunk_ids)})
        fields['workarounds'] = ({'hunk_id': hunk, 'kind': {'type': 'string', 'enum': list(WORKAROUNDS)}, 'reason': bounded},
                                 {'maxItems': len(hunk_ids)})
        fields['pattern_gaps'] = ({'hunk_id': hunk, 'kind': {'type': 'string', 'enum': list(PATTERN_GAPS)},
                                   'pattern': bounded, 'reason': bounded}, {'maxItems': len(hunk_ids)})
        fields['rejected_simplifications'] = ({'hunk_id': hunk, 'simpler': bounded, 'regression': bounded},
                                              {'maxItems': len(hunk_ids)})
    for name, (row, limits) in fields.items():
        value['properties'][name] = {'type': 'array', **limits, 'items': {
            'type': 'object', 'properties': row, 'required': list(row), 'additionalProperties': False}}
        value['required'].append(name)
    return value


def key(task_id, stage_id, purpose):
    return task_id + ':' + LABELS[purpose] + ((':' + stage_id) if stage_id else '')


def _payload(receipt):
    from ..runner import verify_receipt
    try:
        return verify_receipt(receipt)['result'].get('payload') or {}
    except (ValueError, OSError, KeyError, TypeError):
        return {}


def _ledger_reason(entries, hunk_id):
    """('implements', Rk) or (None, None) for the hunk's ledger chain root."""
    from .justification import IMPLEMENTS, chain_root
    root = entries.get(chain_root(entries, hunk_id)) if hunk_id in entries else None
    match = IMPLEMENTS.fullmatch(root['reason'].strip()) if root else None
    return ('implements', match.group(1)) if match else (None, None)


def blind_gate(contract, entries, hunks, receipt, store=None):
    """Findings from the blind reader, compared with the ledger, and its cited pattern placements (receipt currency is
    checked separately)."""
    from .justification import _approval_problem
    rows = {row.get('hunk_id'): row for row in (_payload(receipt).get('hunk_justifications') or []) if isinstance(row, dict)}
    requirements = {row['id']: row for row in (contract.get('intent') or {}).get('requirements', [])}
    rejected = []
    for hunk in hunks:
        row, label = rows.get(hunk['id']), 'Blind reader: hunk ' + hunk['id']
        if row is None:
            rejected.append(label + ' was not judged')
            continue
        derived, ledger = row.get('justification'), _ledger_reason(entries, hunk['id'])
        if derived == CANNOT_JUSTIFY:
            rejected.append(label + ' cannot be justified from the ticket: ' + str(row.get('reason', ''))[:300]
                            + ' (remove it, or raise it to the owner and update the contract)')
            continue
        if ledger[0] == 'implements' and ledger[1] != derived:
            rejected.append(label + ' derives ' + str(derived) + ' from the ticket, the ledger says ' + ledger[1])
        allowed = set(requirements.get(ledger[1], {}).get('changes', [])) if ledger[0] == 'implements' else set()
        touched = [name for name in row.get('categories') or [] if name not in allowed]
        approval = (entries.get(hunk['id']) or {}).get('owner_approval')
        approved = approval is not None and _approval_problem(store, approval) is None
        if row.get('behaviour_changing') and touched and not approved:
            rejected.append(label + ' changes behaviour in unchanged ' + ', '.join(touched) + ' without owner approval')
        elsewhere = str(row.get('elsewhere') or '')
        if row.get('expected_elsewhere') is True and PATTERN_CITATION.search(elsewhere) and not approved:
            rejected.append(label + ' belongs where the codebase handles its class of concern: ' + elsewhere[:300]
                            + ' (follow that pattern, or raise it to the owner)')
    return rejected


def complexity_gate(receipt, new_things, entries=None, store=None):
    """(findings, owner-dispositioned notes): a new thing an existing mechanism could replace, each workaround and
    each cited pattern gap.

    A finding on a hunk whose ledger entry carries a valid owner approval is the owner's recorded decision: it is
    reported, not blocking.
    """
    from .justification import _approval_problem
    payload = _payload(receipt)
    rows = []  # (hunk id, finding)
    cited = set()
    for row in payload.get('existing_mechanisms') or []:
        if not isinstance(row, dict) or str(row.get('existing', '')).strip().lower().startswith(NONE_FOUND):
            continue
        index = row.get('item')
        cited.add(index)
        thing = new_things[index - 1] if isinstance(index, int) and 1 <= index <= len(new_things) else {}
        rows.append((thing.get('hunk'), 'Complexity check: new ' + str(thing.get('kind', 'item')) + ' in '
                     + str(thing.get('hunk')) + ' could use the existing ' + str(row.get('existing'))[:200] + ': '
                     + str(row.get('reason', ''))[:200]))
    answers = {(row.get('item'), row.get('at')): row for row in payload.get('hit_answers') or [] if isinstance(row, dict)}
    for index, thing in enumerate(new_things, 1):
        for hit in thing.get('hits', []) if index not in cited else ():
            answer = answers.get((index, hit['at'])) or {}
            why = str(answer.get('why', '')).strip()
            if answer.get('fits') is not False or not why:
                rows.append((thing['hunk'], 'Complexity check: new ' + thing['kind'] + ' in ' + thing['hunk'] + ' repeats '
                             + hit['at'] + ': ' + (why[:200] or 'the check does not say why that place does not fit')))
    for row in payload.get('existing_alternatives') or []:
        if isinstance(row, dict):
            rows.append((row.get('hunk_id'), 'Complexity check: hunk ' + str(row.get('hunk_id')) + ' has an existing '
                         'simpler way: ' + str(row.get('existing'))[:200] + ': ' + str(row.get('reason', ''))[:200]))
    for row in payload.get('workarounds') or []:
        if isinstance(row, dict):
            rows.append((row.get('hunk_id'), 'Complexity check: hunk ' + str(row.get('hunk_id')) + ' is a workaround ('
                         + str(row.get('kind')) + '): ' + str(row.get('reason', ''))[:300]))
    for row in payload.get('pattern_gaps') or []:
        if isinstance(row, dict) and PATTERN_CITATION.search(str(row.get('pattern', ''))):
            rows.append((row.get('hunk_id'), 'Complexity check: hunk ' + str(row.get('hunk_id')) + ' leaves the codebase '
                         'pattern (' + str(row.get('kind')) + '): ' + str(row.get('pattern'))[:200] + ': '
                         + str(row.get('reason', ''))[:200]))
    approved = {hunk_id for hunk_id, entry in (entries or {}).items() if entry.get('owner_approval') is not None
                and _approval_problem(store, entry['owner_approval']) is None}
    return ([text for hunk_id, text in rows if hunk_id not in approved],
            [text for hunk_id, text in rows if hunk_id in approved])


def rejected_simplifications(receipt):
    return [str(row.get('hunk_id')) + ': ' + str(row.get('simpler', ''))[:200] + ' would ' + str(row.get('regression', ''))[:200]
            for row in _payload(receipt).get('rejected_simplifications') or [] if isinstance(row, dict)]


def _grounded(store, grounds, requirement_ids, ledger):
    """The questioned hunk's own ledger requirement, or a valid owner approval."""
    from .justification import _approval_problem
    if isinstance(grounds, str) and grounds in requirement_ids:
        return ledger == ('implements', grounds)
    return grounds is not None and _approval_problem(store, grounds) is None


def author_gate(store, contract, task_id, receipt, entries, versions=None):
    """(blocked reasons, question-and-answer rows for the final report). An answer is grounded in the questioned hunk's
    requirement or an owner approval and shows its evidence: `path:line` citations of lines that exist (checked
    against `versions`, the current and base source, when given)."""
    from .tracing import cites, missing_citations
    questions = [row for row in (_payload(receipt).get('author_questions') or []) if isinstance(row, dict)]
    record = read_record(store.db, ANSWERS_KIND, task_id)['payload'] or {}
    answers = record.get('answers', []) if record.get('receipt_sha256') == hash_value(receipt) else []
    by_index = {row.get('question'): row for row in answers if isinstance(row, dict)}
    requirement_ids = {row['id'] for row in (contract.get('intent') or {}).get('requirements', [])}
    blocked, report = [], []
    for index, question in enumerate(questions, 1):
        answer = by_index.get(index)
        grounds = (answer or {}).get('grounds')
        grounded = _grounded(store, grounds, requirement_ids, _ledger_reason(entries, question.get('hunk_id')))
        evidence = (answer or {}).get('evidence')
        cited = isinstance(evidence, list) and bool(evidence) and all(
            cites(item) for item in evidence)
        missing = [item for text in evidence for item in missing_citations(text, *versions)] if cited and versions else []
        report.append({'question': question.get('question'), 'hunk': question.get('hunk_id'),
                       'answer': (answer or {}).get('answer'), 'grounds': grounds, 'evidence': evidence})
        if not answer or not grounded:
            blocked.append('Ticket-author view: question ' + str(index) + ' on hunk ' + str(question.get('hunk_id'))
                           + ' needs an answer grounded in the ledger reason of that hunk or an owner approval, '
                           'or remove the hunk: ' + str(question.get('question'))[:300])
        elif not cited or missing:
            blocked.append('Ticket-author view: the answer to question ' + str(index) + ' shows no evidence'
                           + (' (cited lines do not exist: ' + ', '.join(missing[:5]) + ')' if missing else '')
                           + ': first try to prove the question right, then cite the code that settles it as path:line '
                           'in evidence, or remove the hunk')
    return blocked, report


def record_answers(store, task_id, stage_id, value):
    """Store the implementer's answers to the current ticket-author questions."""
    from ..state import text
    from .tracing import cites
    receipt = read_record(store.db, 'verification_justification', key(task_id, stage_id, AUTHOR))['payload']
    if not receipt:
        raise ValueError('No ticket-author questions recorded; run verification first')
    if not isinstance(value, dict) or set(value) != {'answers'} or not isinstance(value['answers'], list):
        raise ValueError('Author answers are {"answers": [{"question": n, "answer": ..., "grounds": "Rk" '
                         'or owner approval, "evidence": ["path:line what it shows", ...]}]}')
    for row in value['answers']:
        if (not isinstance(row, dict) or set(row) != {'question', 'answer', 'grounds', 'evidence'}
                or type(row['question']) is not int):
            raise ValueError('Each author answer needs question (its number), answer, grounds and evidence')
        text(row['answer'], 'author answer', limit=MAX_FIELD_CHARACTERS)
        evidence = row['evidence']
        if (not isinstance(evidence, list) or not 1 <= len(evidence) <= MAX_EVIDENCE
                or not all(cites(item) for item in evidence)):
            raise ValueError('Author answer evidence lists 1 to ' + str(MAX_EVIDENCE) + ' items, each citing the '
                             'code that settles the question as path:line')
        for item in evidence:
            text(item, 'author answer evidence', limit=MAX_FIELD_CHARACTERS)
        grounds = row['grounds']
        if not ((isinstance(grounds, str) and grounds.strip()) or (isinstance(grounds, dict) and set(grounds) == {'ref', 'quote'})):
            raise ValueError('Author answer grounds are a requirement id, prompt:<id> or {"ref": ..., "quote": ...}')
    payload = {'receipt_sha256': hash_value(receipt), 'answers': value['answers']}
    with transaction(store.db) as db:
        old = read_record(db, ANSWERS_KIND, task_id)
        write_record(db, ANSWERS_KIND, task_id, payload, expected_revision=old['revision'])
    return payload
