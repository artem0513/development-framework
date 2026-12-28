"""Owner dispositions of independent review findings.

A blocking finding normally needs a fix and a fresh review. The owner may instead waive a P2
or disprove any finding. A disproof cites either a captured `prompt:<id>` recorded after the
review ran (verified) or, where prompt-capture hooks are not allowed (for example a workplace
that forbids agent hooks), the chat reference plus the owner's exact words (owner-asserted, not
verified); a P2 waiver needs the same. A disproof also shows its evidence: `path:line` citations of
existing lines that contradict the finding, so the owner decides on the code, not on an argument. The gate JSON
keeps the redacted excerpt or quote; the PR
body names the reference and whether it is verified. Neither is a separate human identity. A
captured prompt must postdate the review, so a decision made before a re-review is restated.
Dispositions match by finding content and the current contract, so an identical finding that a
later review repeats stays disposed, while a changed finding or contract needs a new decision.
"""
import hashlib
import copy
from pathlib import Path

from .protocol import canonical, decode_json, sha256
from .state import append_event, hash_value, read_record, write_record, transaction, text

KIND = 'finding_disposition'
DISPOSITIONS = {'waive', 'disprove'}
WAIVABLE = {'P2', 'P3'}
MATERIAL = {'P0', 'P1', 'P2'}
JOURNAL = 'review_findings'
ROUNDS = 'review_round'
FREE_ROUNDS = 2
LISTED = ('rare', 'proof', 'style')
LATE_ROUND = (' This is the third or a later round of this review. The owner agreed that from now on a P2 which ordinary use '
    'does not meet goes to the owner\'s list and does not stop the task. Judge severity as in every round; an open P0 or P1 '
    'keeps its severity until it is fixed or disproved. For every finding set occurrence and give the concrete input, state '
    'or gap behind it in occurrence_reason. Check "ordinary" first: what a normal user or the daily operation meets; anything '
    'the request, an acceptance criterion or an owner decision asks for and the change does not deliver, however rare the '
    'case; a broken rule of the owner or the project; a change nobody asked for, a missing owner decision or a fix in the '
    'wrong place; a leak of private data or access; a wrong statement, figure or state in the deliverable itself. Only '
    'otherwise use "rare" (the wrong result needs an unusual combination, such as a crash in the middle of a step, two '
    'processes at one moment, a clock jump or an answer the provider does not give in practice), "proof" (nothing wrong is '
    'shown, only evidence or an accompanying record is missing or inexact) or "style" (structure, naming, duplication or '
    'wording that breaks no stated rule). When in doubt choose "ordinary".')
SOURCE_CHANGES = '_ase_context/source_changes.json'


def finding_id(finding):
    body = {name: finding.get(name) for name in ('severity', 'path', 'line', 'message')}
    return hashlib.sha256(canonical(body)).hexdigest()[:16]


def substantive_review(payload):
    return (isinstance(payload, dict) and isinstance(payload.get('findings'), list)
            and isinstance(payload.get('summary'), str) and bool(payload['summary'].strip()))


def listed(finding):
    return finding.get('severity') == 'P2' and finding.get('occurrence') in LISTED


def owner_line(finding):
    return (f"Review finding for your decision, not blocking ({finding['occurrence']}: {finding['occurrence_reason']}): "
            f"{finding['path']}:{finding['line']} {finding['message']}")


def late_round_schema(schema):
    schema = copy.deepcopy(schema)
    item = schema['properties']['findings']['items']
    item['properties'].update(occurrence={'type': 'string', 'enum': ['ordinary', *LISTED]},
                              occurrence_reason={'type': 'string', 'minLength': 1})
    item['required'] = [*item['required'], 'occurrence', 'occurrence_reason']
    return schema


def _content_ids(history):
    by_content = {}
    for row in history:
        by_content.setdefault(finding_id(row['finding']), []).append(row['id'])
    return by_content


def _presented_id(finding, by_content):
    exact = by_content.get(finding_id(finding), ())
    return finding.get('same_finding_id') or (exact[0] if len(exact) == 1 else None)


def _journal_request(receipt):
    from .runner import _read
    raw = _read(receipt['artifacts']['request']['path'], 8388608)
    if sha256(raw) != receipt['request_sha256']:
        raise ValueError('Review journal request changed after verification')
    return decode_json(raw)


def _duplicate_objections(receipt, payload):
    from collections import Counter
    by_content = _content_ids(_journal_request(receipt)['handoff'].get('finding_history', []))
    counts = Counter(_presented_id(finding, by_content) or finding_id(finding)
                     for finding in payload['findings'] if finding['severity'] in MATERIAL)
    return {key for key, count in counts.items() if count > 1}


def _split_history(row):
    return 'open_snapshot_sha256' in row or row.get('part_id') is not None


def reconcile_review(rows, payload, receipt_sha256, source_sha256, presented, source_paths, part_id, *, deleted=(),
                     evidence_sha256=None, shared=(), objections=None, snapshot_sha256=None, recombined=False,
                     ordinary_source=None, dispositions=None):
    """Project an independent result while retaining older findings and their closure evidence."""
    from .review.justification import EVIDENCE_FILE
    current = copy.deepcopy(rows)
    reported = {}
    separated = {}

    def tracked(key):
        return snapshot_sha256 is not None and (not recombined or _split_history(rows.get(key, {})))

    def kept(key):
        repeats = {finding_id(claim) for claim in reported.get(key, ())} if len(reported.get(key, ())) > 1 else set()
        return key in shared or tracked(key) or (part_id is not None and any(
            key in history and finding_id(history[key]['finding']) in repeats for history in (rows, presented)))

    def owner_disposed(key):
        if key in presented:
            return presented[key]['status'] == 'OWNER_DISPOSED'
        return key in rows and _effective_row(rows[key], dispositions or {})['status'] == 'OWNER_DISPOSED'

    def classed_down(key, finding):
        held = rows.get(key, {})
        return listed(finding) and held.get('status') == 'OPEN' and not listed(held['finding'])

    def open_baseline(row):
        source = source_sha256 if tracked(row['id']) else ordinary_source or source_sha256
        if tracked(row['id']) and snapshot_sha256 != row.get('open_snapshot_sha256'):
            row.pop('open_part_source_sha256', None)
            row['open_source_sha256'] = source_sha256
            row['open_snapshot_sha256'] = snapshot_sha256
        sibling_closed = (part_id is not None and row.get('status') == 'RESOLVED'
                          and presented.get(row['id'], {}).get('status') == 'OPEN')
        if row.get('status') == 'RESOLVED' and not sibling_closed:
            if not tracked(row['id']):
                row.pop('open_snapshot_sha256', None)
            row.pop('open_part_source_sha256', None)
            row.pop('last_objection_in', None)
            row.pop('objection_receipts', None)
            row.pop('open_shared', None)
        if part_id is not None and row['id'] in shared and (row.get('status') == 'OPEN' or sibling_closed):
            row['open_part_source_sha256'] = source
            if sibling_closed:
                row['open_source_sha256'] = row['resolution']['source_sha256']
        else:
            row['open_source_sha256'] = source
        if row.get('status') == 'OPEN':
            if evidence_sha256 is not None:
                row['open_evidence_sha256'] = evidence_sha256
            return
        row['open_evidence_sha256'] = (row['resolution'].get('evidence_sha256') if sibling_closed
                                       else evidence_sha256)

    def independent_claim(key, content, owner):
        while True:
            key = hash_value({'same_finding_id': key, 'finding_id': content})[:16]
            existing = current.get(key)
            if not existing or (existing['part_id'] == owner and finding_id(existing['finding']) == content):
                return key

    def note_objection(row):
        row['last_objection_in'] = receipt_sha256
        row.setdefault('objection_receipts', {})['whole' if part_id is None else 'part'] = receipt_sha256

    def preserved_claim(key):
        row = copy.deepcopy(rows[key])
        if key in presented and finding_id(row['finding']) != finding_id(presented[key]['finding']):
            sibling = independent_claim(key, finding_id(row['finding']), row['part_id'])
            existing = current.get(sibling, {})
            row['id'] = sibling
            row['opened_in'] = existing.get('opened_in', row['last_reported_in'])
            for name in ('last_objection_in', 'objection_receipts', 'resolution'):
                if name in existing and (name == 'resolution' or existing['status'] == 'OPEN'):
                    row[name] = existing[name]
                else:
                    row.pop(name, None)
            current[sibling] = row
            separated[key] = sibling
            if objections is not None:
                objections[sibling] = copy.deepcopy(row)
            row = copy.deepcopy(presented[key])
            if part_id is not None:
                row['part_id'] = part_id
        elif part_id is not None and finding_id(row['finding']) in {finding_id(claim) for claim in reported.get(key, ())}:
            row['part_id'] = part_id
        return row

    def claim_objection(key, row):
        if row.get('status') != 'OPEN' or key in shared or snapshot_sha256 is not None:
            open_baseline(row)
        note_objection(row)
        row['status'] = 'OPEN'
        current[key] = row
        if objections is not None:
            objections[key] = copy.deepcopy(row)

    def retain_objection(key):
        claim_objection(key, preserved_claim(key))

    def repeat_revision(key, row):
        if part_id is not None:
            row['part_id'] = part_id
        claim_objection(key, row)

    def report(key, finding):
        issue = {name: value for name, value in finding.items() if name != 'same_finding_id'}
        row = current.setdefault(key, {'id': key, 'part_id': part_id, 'opened_in': receipt_sha256})
        if part_id is not None:
            row['part_id'] = part_id
        rediscovered = (row.get('status') == 'OPEN' and part_id is None and tracked(key)
                        and evidence_sha256 is not None and key not in presented)
        if row.get('status') != 'OPEN' or key in shared or tracked(key):
            open_baseline(row)
        row.update(status='OPEN', finding=issue, last_reported_in=receipt_sha256)
        if rediscovered:
            row['open_shared'] = True

    by_content = _content_ids(row for row in presented.values()
                              if part_id is None or row['status'] != 'OWNER_DISPOSED')
    followup = payload.get('finding_followup', [])
    disputed = {item['id'] for item in followup if item['outcome'] == 'STILL_OPEN'
                and presented.get(item['id'], {}).get('status') == 'OPEN'}
    invalid_report = None
    for finding in payload['findings']:
        if finding['severity'] not in MATERIAL:
            continue
        if (finding['severity'] == 'P2' and 'occurrence' in finding
                and rows.get(finding.get('same_finding_id'), {'finding': finding})['finding']['severity'] != 'P2'):
            finding = {**finding, 'same_finding_id': ''}
        related = finding.get('same_finding_id')
        if related and (related not in presented or related not in current):
            invalid_report = ValueError('A repeated finding must name a finding presented to this reviewer')
            continue
        key = _presented_id(finding, by_content)
        if key is None:
            content_id = finding_id(finding)
            key = content_id if part_id is None else hash_value({'part_id': part_id, 'finding_id': content_id})[:16]
            if (key in current and content_id != finding_id(current[key]['finding'])
                    and not owner_disposed(key)):
                key = independent_claim(key, content_id, part_id)
        if key not in presented and classed_down(key, finding) and not owner_disposed(key):
            continue
        claims = reported.setdefault(key, [])
        claims.append(finding)
        if len(claims) > 1:
            invalid_report = ValueError('Review reported the same finding more than once')

    seen = set()

    def apply_followup(resolution):
        key, outcome = resolution['id'], resolution['outcome']
        prior = presented.get(key) or {}
        if key in seen or prior.get('status') != 'OPEN':
            raise ValueError('Follow-up requires a distinct earlier open finding from this review scope')
        seen.add(key)
        row = current[key]
        if outcome in ('STILL_OPEN', 'UNVERIFIED'):
            return
        if key in reported:
            raise ValueError('A review cannot report and close the same finding')
        if (row['last_reported_in'] != prior['last_reported_in'] or row['status'] != 'OPEN'
                or row.get('last_objection_in') != prior.get('last_objection_in')):
            return  # A sibling re-reported or resolved it while these reviews were in flight.
        removal = resolution['source'] == SOURCE_CHANGES and outcome == 'FIXED' and row['finding']['path'] in deleted
        if resolution['source'] not in source_paths and not removal:
            raise ValueError('Finding closure requires a source or check log from the current packet')
        text(resolution['evidence'], 'finding closure evidence', limit=4000)
        if outcome not in ('FIXED', 'DISPROVED'):
            raise ValueError('Invalid finding follow-up outcome')
        source = source_sha256 if tracked(key) else ordinary_source or source_sha256
        if outcome == 'FIXED' and resolution['source'] == EVIDENCE_FILE:
            if 'open_evidence_sha256' not in row:
                raise ValueError('This finding was opened before the trace and ledger were tracked and its last review '
                                 'is unavailable: it closes as FIXED only through changed source; otherwise the owner '
                                 'decides')
            # A finding raised without the records in view, or records unchanged since, is not fixed in them.
            if row['open_evidence_sha256'] in (None, evidence_sha256):
                raise ValueError('A finding fixed in the trace or ledger requires changed records or an explicit disproof')
        elif outcome == 'FIXED' and (row.get('open_source_sha256') == source
                                     or (key in shared and row.get('open_part_source_sha256') == source)
                                     or (tracked(key)
                                         and row.get('open_snapshot_sha256') in (None, snapshot_sha256))):
            raise ValueError('A fixed finding requires different source evidence or an explicit disproof')
        row.update(status='RESOLVED', resolution={**resolution, 'receipt_sha256': receipt_sha256,
                                                   'source_sha256': source})
        if evidence_sha256 is not None and row.get('open_evidence_sha256') is not None:
            row['resolution']['evidence_sha256'] = evidence_sha256

    if not invalid_report:
        try:
            for resolution in followup:
                try:
                    apply_followup(resolution)
                except ValueError:
                    if not listed(rows.get(resolution['id'], {}).get('finding', {})):
                        raise
        except ValueError as error:
            current = copy.deepcopy(rows)
            invalid_report = error

    for key in disputed:
        if not kept(key):
            continue
        claims = reported.get(key, ())
        revision = finding_id(claims[0]) if len(claims) == 1 else None
        if revision is None or (revision != finding_id(rows[key]['finding'])
                                and (invalid_report or revision == finding_id(presented[key]['finding']))):
            retain_objection(key)

    material = set()
    retained = set()
    for key, claims in reported.items():
        prior = presented.get(key) or rows.get(key)
        disposed = owner_disposed(key)
        duplicate = len(claims) > 1 and key in rows
        if (len(claims) == 1 and key in shared and key not in disputed
                and presented.get(key, {}).get('status') == 'OPEN'
                and finding_id(claims[0]) == finding_id(prior['finding']) != finding_id(rows[key]['finding'])):
            current[key] = preserved_claim(key)
        if duplicate and not disposed:
            revision = finding_id(rows[key]['finding'])
            repeated = {finding_id(claim) for claim in claims}
            if key not in disputed and kept(key):
                disputed.add(key)
                if repeated == {revision} != {finding_id(prior['finding'])}:
                    repeat_revision(key, copy.deepcopy(rows[key]))
                else:
                    retain_objection(key)
            if revision in repeated and key in separated:
                repeat_revision(separated[key], current[separated[key]])
            if not tracked(key):
                continue
        unseen_report = (key in current and (tracked(key) or key in retained)
                         and (current[key]['last_reported_in'] != presented.get(key, {}).get('last_reported_in')
                              or rows.get(key, {}).get('last_objection_in') != presented.get(key, {}).get('last_objection_in')))
        for item in claims:
            content = finding_id(item)
            if disposed and content == finding_id(prior['finding']):
                if part_id is None:
                    report(key, item)
                    if invalid_report and objections is not None:
                        objections[key] = copy.deepcopy(current[key])
                continue
            if duplicate and content in (finding_id(rows[key]['finding']), finding_id(current[key]['finding'])):
                continue
            if not disposed or item.get('same_finding_id'):
                material.add(key)
            target = key
            conflicting = key in current and content != finding_id(current[key]['finding'])
            if disposed or duplicate or (conflicting and (unseen_report or invalid_report)):
                target = independent_claim(key, content, part_id)
            if target not in retained:
                report(target, item)
                if target == key and key in disputed and len(claims) == 1 and (key in shared or tracked(key)):
                    note_objection(current[target])
                retained.add(target)
                if disposed and duplicate and objections is not None:
                    objections[target] = copy.deepcopy(current[target])
    if (objections is not None and snapshot_sha256 is not None
            and (not recombined or any(tracked(key) for key in material | disputed))):
        for key in retained:
            if not (invalid_report and classed_down(key, current[key]['finding'])):
                objections[key] = copy.deepcopy(current[key])
    if invalid_report:
        raise invalid_report
    return current


def review_followup_schema(schema, history):
    """Add explicit follow-up only when the host supplies finding history."""
    if not history:
        return schema
    schema = copy.deepcopy(schema)
    item = schema['properties']['findings']['items']
    item['properties']['same_finding_id'] = {'type': 'string', 'enum': ['', *history]}
    item['required'].append('same_finding_id')
    opened = [key for key, row in history.items() if row['status'] == 'OPEN']
    if opened:
        fields = {'id': {'type': 'string', 'enum': opened},
                  'outcome': {'type': 'string', 'enum': ['FIXED', 'DISPROVED', 'STILL_OPEN', 'UNVERIFIED']},
                  'source': {'type': 'string'},
                  'evidence': {'type': 'string', 'minLength': 1, 'maxLength': 4000}}
        schema['properties']['finding_followup'] = {'type': 'array', 'maxItems': len(opened),
            'items': {'type': 'object', 'properties': fields, 'required': list(fields), 'additionalProperties': False}}
        schema['required'].append('finding_followup')
    return schema


def _disproof_evidence(root, evidence):
    """A disproof shows the code that contradicts the finding: `path:line` citations of lines that exist."""
    from .review.justification_sessions import MAX_EVIDENCE
    from .review.tracing import citations, cites, missing_citations, place, read_corpus
    if (not 1 <= len(evidence) <= MAX_EVIDENCE
            or not all(cites(item) for item in evidence)):
        raise ValueError('A disproof needs --evidence, 1 to ' + str(MAX_EVIDENCE) + ' times, each citing as path:line '
                         'the code that contradicts the finding; first try to prove the finding right')
    for item in evidence:
        text(item, 'evidence', limit=1000)
    root = Path(root).resolve()
    # Only files of this repository are evidence: a path that leaves it is never opened.
    paths = {found[0] for item in evidence for citation in citations(item)
             for found in [place(citation)] if found and (root / found[0]).resolve().is_relative_to(root)}
    missing = [citation for item in evidence for citation in missing_citations(item, read_corpus(root, sorted(paths)))]
    if missing:
        raise ValueError('Disproof evidence cites lines that do not exist: ' + ', '.join(missing[:10]))


def _excerpt(text, limit=300):
    """Credential-redacted tail of the owner prompt (decisions tend to come last); local JSON only."""
    from .core import redact
    text = redact(text)
    return text if len(text) <= limit else '…' + text[-limit:]


def applies(finding, disposition):
    """A waiver never covers P0/P1; a disproof covers any severity with a captured prompt or the owner's quote."""
    if not disposition:
        return False
    if disposition['disposition'] == 'disprove':
        return disposition.get('verified') is True or bool(disposition.get('owner_quote'))
    return finding.get('severity') in WAIVABLE  # waivers recorded before quotes were required stay valid


def disposition_result(finding, disposition):
    return {'id': finding_id(finding), 'severity': finding['severity'], 'message': finding.get('message'),
            'disposition': disposition['disposition'], 'user_message_ref': disposition['user_message_ref'],
            'verified': bool(disposition.get('verified')), 'prompt_excerpt': disposition.get('prompt_excerpt'),
            'owner_quote': disposition.get('owner_quote'), 'evidence': disposition.get('evidence', [])}


def _effective_row(row, dispositions):
    disposition = dispositions.get(finding_id(row['finding']))
    if row['part_id'] is None and row['status'] == 'OPEN' and applies(row['finding'], disposition):
        return {**row, 'status': 'OWNER_DISPOSED', 'disposition': disposition['disposition']}
    return row


def _review_evidence(files, action_context, *, changes_only=False):
    from .evidence.check_inputs import captured_hashes
    from .review.justification import EVIDENCE_FILE

    sources = {file['path']: file['sha256'] for file in files if not file['path'].startswith('_ase_')}
    paths = {*sources, *(file['path'] for file in files
                         if file['path'].startswith(('_ase_diff/', '_ase_context/logs/', '_ase_check_inputs/'))
                         or file['path'] == EVIDENCE_FILE)}
    manifest = next((decode_json(file['content']) for file in files if file['path'] == SOURCE_CHANGES), None)
    if changes_only and manifest is not None:
        sources = {}
    deleted = set()
    for change in (manifest or {}).get('changes', []):
        path, after = change['path'], change['after_sha256']
        sources[path] = after
        if after is None and change.get('before_sha256'):
            deleted.add(path)
    basis = hash_value({'files': sources, 'actions': action_context, 'check_inputs': captured_hashes(files)})
    return basis, paths, deleted


def _review_snapshot(bindings):
    return hash_value({'fingerprint': bindings['fingerprint'], 'actions': bindings.get('verification_context_sha256')})


def _comparison_snapshot(bindings, split, rows):
    if split or any(_split_history(row) for row in rows.values()):
        return _review_snapshot(bindings)
    return None


def _evidence_hash(content):
    return None if content is None else sha256(content.encode('utf-8'))


def _change_evidence_sha256(files):
    """The trace and ledger the review was given, or None when its packet carried none."""
    from .review.justification import EVIDENCE_FILE
    return _evidence_hash(next((file['content'] for file in files if file['path'] == EVIDENCE_FILE), None))


def capture_in_use(store, task_id):
    from .prompts import current_session, recent
    from .tasks import TaskService, current_approval_decisions
    task = TaskService(store).snapshot(task_id)
    refs = [*(s.get('locator') for s in (task.get('contract') or {}).get('sources', []) if isinstance(s, dict)),
            *(decision['user_message_ref'] for decision in current_approval_decisions(store.db, task))]
    session = current_session()
    return (any(str(ref).strip().startswith('prompt:') for ref in refs)
            or bool(session) and any(row['session_id'] == session for row in recent(store, None)))


class Findings:
    def __init__(self, store):
        self.store = store

    def _receipt(self, task_id):
        record = read_record(self.store.db, 'verification', task_id + ':review')['payload']
        if not record:
            raise ValueError('No independent review receipt for this task')
        return record

    def _review(self, task_id, receipt=None):
        from .runner import verify_receipt
        payload = verify_receipt(receipt or self._receipt(task_id), require_current_policy=False)['result']['payload']
        return [row for row in payload.get('findings', []) if isinstance(row, dict)]

    def current(self, task_id):
        """Dispositions bound to the current contract, keyed by finding id."""
        from .tasks import TaskService
        contract_hash = TaskService(self.store).snapshot(task_id)['contract_hash']
        payload = read_record(self.store.db, KIND, task_id)['payload'] or {}
        return {key: value for key, value in payload.items() if value.get('contract_hash') == contract_hash}

    def minor(self, task, fingerprint):
        from .framework import required_verdicts
        task_id, rows = task['task_id'], []
        for _, receipt in required_verdicts(self.store, task['contract'], task_id):
            if (receipt.get('bindings') or {}).get('fingerprint') != fingerprint:
                continue
            try:
                found = self._review(task_id, receipt)
            except (ValueError, OSError, KeyError, TypeError):
                continue
            dispositions = self.current(task_id)
            rows += [str(row['path']) + (':' + str(row['line']) if row.get('line') else '') + ' ' + str(row['message'])
                     for row in found
                     if row['severity'] == 'P3' and not applies(row, dispositions.get(finding_id(row)))]
        return [*dict.fromkeys(rows)]

    def list(self, task_id):
        dispositions = self.current(task_id)
        history = [_effective_row(row, dispositions) for row in self.journal(task_id)]
        rows = []
        receipt = read_record(self.store.db, 'verification', task_id + ':review')['payload']
        latest_error = {}
        try:
            latest = self._review(task_id, receipt) if receipt else []
        except (ValueError, OSError, KeyError, TypeError) as error:
            from .core import redact
            latest, latest_error = [], {'latest_review_error': redact(str(error))[:1000]}
        for finding in latest:
            key = finding_id(finding)
            disposition = dispositions.get(key)
            rows.append({'id': key, **finding, 'blocking': finding.get('severity') in MATERIAL and not listed(finding)
                         and not applies(finding, disposition), 'disposition': disposition})
        return {'task_id': task_id, 'findings': rows, 'journal': history, **latest_error}

    @staticmethod
    def _key(task_id, stage_id):
        return task_id + ':' + (stage_id or '')

    def journal(self, task_id):
        prefix = task_id + ':'
        records = self.store.db.execute(
            "SELECT key,payload FROM runtime_records WHERE kind=? AND substr(key,1,?)=? ORDER BY key",
            (JOURNAL, len(prefix), prefix))
        return [{**row, 'stage_id': key[len(prefix):] or None}
                for key, raw in records for row in decode_json(raw).values()]

    def review_obligations(self, task, stage_id, dispositions):
        stages = {stage_id} if stage_id is not None else {None, *(stage['id'] for stage in task['contract']['stages'])}
        opened, disposed = [], []
        for row in self.journal(task['task_id']):
            if row['stage_id'] not in stages or row['status'] != 'OPEN':
                continue
            finding = row['finding']
            decision = dispositions.get(finding_id(finding))
            if row['part_id'] is None and applies(finding, decision):
                disposed.append(disposition_result(finding, decision))
            else:
                opened.append(row)
        return opened, disposed

    @staticmethod
    def _round_prefix(task, stage_id):
        contract = task['contract']
        return ROUNDS + ':' + hash_value({'task': task['task_id'], 'stage': stage_id, 'request': contract['request'],
            'acceptance': [[row['id'], row['expected']] for row in contract['acceptance']]}) + ':'

    def earlier_rounds(self, task, stage_id, fingerprint):
        prefix = self._round_prefix(task, stage_id)
        return self.store.db.execute(
            'SELECT COUNT(*) FROM runtime_events WHERE kind=? AND substr(event_key,1,?)=? AND event_key<>?',
            (ROUNDS, len(prefix), prefix, prefix + fingerprint)).fetchone()[0]

    def count_round(self, task, stage_id, fingerprint):
        with transaction(self.store.db) as db:
            append_event(db, self._round_prefix(task, stage_id) + fingerprint, ROUNDS, task['task_id'], {'stage_id': stage_id})

    def for_review(self, task, stage_id, part_id=None):
        from .evidence.representation import owners, parts

        stored = read_record(self.store.db, JOURNAL, self._key(task['task_id'], stage_id))['payload'] or {}
        split_whole_task = stage_id is None and part_id is None and bool(parts(task['contract']))
        if split_whole_task:
            stored = self._evidence_baselines(task['task_id'], stored)
        dispositions = self.current(task['task_id'])
        selected = {}
        for key, row in stored.items():
            covering = owners(task['contract'], row['finding']['path'])
            with_records = isinstance(row.get('open_evidence_sha256'), str)
            if part_id == (covering[0] if len(covering) == 1 else None) or (split_whole_task and with_records):
                selected[key] = _effective_row(row, dispositions)
        closed = [key for key, row in selected.items() if row['status'] != 'OPEN']
        return {key: row for key, row in selected.items() if row['status'] == 'OPEN' or key in closed[-40:]}

    def seed_current_review(self, task, stage_id, part_id):
        """Keep the last independent finding from older installations when it is still available."""
        from .evidence.representation import part_key
        task_id = task['task_id']
        kind, key = (('verification', task_id + ':review') if part_id is None
                     else ('verification_part', part_key(task_id, stage_id, part_id)))
        previous = read_record(self.store.db, kind, key)['payload']
        if previous:
            try:
                self.record_review(task, stage_id, part_id, previous)
            except (ValueError, OSError, KeyError, TypeError):
                # A legacy latest receipt may belong to another stage, lack
                # authentic independent proof, or be unavailable.
                pass

    def record_review(self, task, stage_id, part_id, receipt, *, presented=None, expected_request=None,
                      check_current=None, sibling_evidence_sha256=None):
        """Accept only a sealed independent review in the selected task and stage boundary."""
        if receipt.get('status') != 'COMPLETE' or receipt.get('evidence_kind') != 'independent_cli':
            return
        from .runner import verify_receipt
        from .evidence.compact import expand_packet
        from .evidence.representation import owners, part_hash, parts
        from .native_paths import logical_path
        from .review.blind import PURPOSE

        task_id = task['task_id']
        event = self._event_key(task_id, receipt)
        if self.store.db.execute('SELECT 1 FROM runtime_events WHERE event_key=?', (event,)).fetchone():
            return
        root = logical_path(receipt['artifact_root']).resolve()
        if not root.is_relative_to(logical_path(self.store.root / 'tasks' / task_id / 'sessions').resolve()):
            raise ValueError('Review journal receipt belongs to another task')
        actual = verify_receipt(receipt, expected_bindings=expected_request['bindings'] if expected_request else None,
                                require_current_policy=expected_request is not None)
        identity = actual['request_identity']
        if (identity['role'] != 'review' or identity['purpose'] not in (None, PURPOSE) or identity['stage_id'] != stage_id
                or identity['project_id'] != self.store.project_id
                or receipt['bindings'].get('workspace_id') != self.store.workspace_id):
            raise ValueError('Review journal receipt belongs to another review scope')
        part = next((part for part in parts(task['contract']) if part['id'] == part_id), None)
        if receipt['bindings'].get('review_part_sha256') != (part_hash(part) if part else None):
            raise ValueError('Review journal receipt belongs to another review part')
        request = _journal_request(receipt)
        if logical_path(request['project']['root']).resolve() != logical_path(self.store.repo).resolve():
            raise ValueError('Review journal request belongs to another project root')
        if expected_request:
            supplied = request['handoff'].get('finding_history', [])
            def identities(rows):
                return [(row['id'], row['status'], row['last_reported_in']) for row in rows]
            if (actual['request_identity']['schema_sha256'] != sha256(canonical(expected_request['schema']))
                    or identities(supplied) != identities((presented or {}).values())):
                raise ValueError('Sealed review was prompted with a different finding history or schema')
        payload = actual['result']['payload']
        if not actual['result'].get('session_id') or not substantive_review(payload):
            raise ValueError('Review journal requires a substantive independent result')
        if identity['purpose'] == PURPOSE:
            payload = {**payload, 'findings': [finding for finding in payload['findings'] if listed(finding)]}
        if not payload['findings'] and not payload.get('finding_followup'):
            return
        files = expand_packet(request['source_packet'])['files']
        key = self._key(task_id, stage_id)
        receipt_hash = hash_value(receipt)
        with transaction(self.store.db) as db:
            if db.execute('SELECT 1 FROM runtime_events WHERE event_key=?', (event,)).fetchone():
                return
            if check_current is not None and not check_current():
                raise ValueError('Review source, approval or executed checks changed while the review was in flight')
            old = read_record(db, JOURNAL, key)
            split = stage_id is None and bool(parts(task['contract']))
            stored = old['payload'] or {}
            snapshot = _comparison_snapshot(receipt['bindings'], split, stored) if stage_id is None else None
            actions = receipt['bindings'].get('verification_context_sha256')
            review_basis, paths, deleted = _review_evidence(files, actions, changes_only=snapshot is not None)
            ordinary = _review_evidence(files, actions)[0] if not split and snapshot is not None else None
            rows = self._evidence_baselines(task_id, stored, include_snapshot=split) if stage_id is None else stored
            shared = set()
            if split:
                covered = {item for history in (rows, presented or {}) for item, row in history.items()
                           if row.get('open_shared') or len(owners(task['contract'], row['finding']['path'])) == 1}
                covered.update(issue.get('same_finding_id') for issue in payload['findings']
                               if issue['severity'] in MATERIAL and len(owners(task['contract'], issue['path'])) == 1)
                shared = {item for item in covered if isinstance(rows.get(item, {}).get('open_evidence_sha256'), str)}
            dispositions = self.current(task_id) if rows.keys() - (presented or {}).keys() else {}
            objections = {}
            projection = {}
            try:
                updated = reconcile_review(rows, payload, receipt_hash, review_basis, presented or {}, paths, part_id,
                                           deleted=deleted, evidence_sha256=_change_evidence_sha256(files), shared=shared,
                                           objections=objections, dispositions=dispositions,
                                           snapshot_sha256=snapshot, recombined=not split, ordinary_source=ordinary)
            except ValueError as error:
                if not objections:
                    raise
                from .core import redact
                updated = {**rows, **objections}
                projection['withheld'] = redact(str(error))[:1000]
            for item in objections.keys() & shared:
                if (part_id is not None and sibling_evidence_sha256 is not None
                        and (presented or {}).get(item, {}).get('status') == 'OPEN'):
                    updated[item]['open_evidence_sha256'] = sibling_evidence_sha256
                if updated[item].get('open_evidence_sha256') is not None:
                    updated[item]['open_shared'] = True
            write_record(db, JOURNAL, key, updated, expected_revision=old['revision'])
            append_event(db, event, 'review_findings', task_id, {'stage_id': stage_id, 'part_id': part_id,
                         'receipt_sha256': receipt_hash, 'artifact_root': str(root), **projection})

    @staticmethod
    def _event_key(task_id, receipt):
        return 'review-findings:' + task_id + ':' + receipt['execution_id']

    def _evidence_baselines(self, task_id, rows, *, include_snapshot=False):
        """Open rows recorded before the trace and ledger were tracked take them from the review that last reported
        the finding; a row whose review is unavailable keeps no baseline."""
        from .evidence.compact import expand_packet
        from .review.justification import reviewed_evidence
        from .runner import _read, verify_receipt
        rows = copy.deepcopy(rows)
        for row in rows.values():
            need_snapshot = (include_snapshot or _split_history(row)) and not row.get('open_snapshot_sha256')
            if row.get('status') != 'OPEN' or (not need_snapshot and 'open_evidence_sha256' in row):
                continue
            if need_snapshot:
                row['open_snapshot_sha256'] = None
            found = self.store.db.execute(
                "SELECT payload FROM runtime_events WHERE task_id=? AND kind='review_findings' "
                "AND json_extract(payload,'$.receipt_sha256')=?", (task_id, row['last_reported_in'])).fetchone()
            event = decode_json(found[0]) if found else {}
            if not event.get('artifact_root'):
                continue
            try:
                receipt = decode_json(_read(Path(event['artifact_root']) / 'receipt.json', 8388608))
                if hash_value(receipt) != event['receipt_sha256']:
                    continue
                verify_receipt(receipt, require_current_policy=False)
                if need_snapshot:
                    files = expand_packet(_journal_request(receipt)['source_packet'])['files']
                    if any(file['path'] == SOURCE_CHANGES for file in files):
                        actions = receipt['bindings'].get('verification_context_sha256')
                        row['open_source_sha256'] = _review_evidence(files, actions, changes_only=True)[0]
                        row['open_snapshot_sha256'] = _review_snapshot(receipt['bindings'])
            except (ValueError, OSError, KeyError, TypeError):
                continue  # Only a verified review whose packet had no records gives a None baseline.
            if 'open_evidence_sha256' not in row:
                row['open_evidence_sha256'] = _evidence_hash(reviewed_evidence(receipt))
        return rows

    def withhold(self, task_id, stage_id, part_id, receipt, reason):
        """Keep a captured result visible without allowing it to seed the journal on the next pass."""
        append_event(self.store.db, self._event_key(task_id, receipt), 'review_findings', task_id,
                     {'stage_id': stage_id, 'part_id': part_id, 'receipt_sha256': hash_value(receipt), 'withheld': reason})

    def projection_error(self, task_id, stage_id, receipt):
        if not receipt or not receipt.get('execution_id'):
            return None
        result = self.store.db.execute("SELECT payload FROM runtime_events WHERE event_key=?",
                                      (self._event_key(task_id, receipt),)).fetchone()
        if result:
            saved = decode_json(result[0])
            if stage_id is not None and saved.get('stage_id') not in (None, stage_id):
                return None
            if saved.get('receipt_sha256') == hash_value(receipt):
                return saved.get('withheld')

    def _disposition_rows(self, task_id, key):
        opened = [row for row in self.journal(task_id) if row['status'] == 'OPEN']
        matches = [row for row in opened if key == row['id'] or key == finding_id(row['finding'])]
        identities = {finding_id(row['finding']) for row in matches if row['part_id'] is None}
        if len(identities) > 1:
            raise ValueError('Finding ID is ambiguous across stages; use the current finding content ID')
        if matches and not identities:
            raise ValueError('Split review findings require an independent correction or disproof')
        return [row for row in opened if row['part_id'] is None and finding_id(row['finding']) in identities]

    def _disposition_target(self, task_id, key):
        eligible = self._disposition_rows(task_id, key)
        if eligible:
            content = finding_id(eligible[0]['finding'])
            from .runner import _read, verify_receipt
            reports = {row['last_reported_in'] for row in eligible}
            objections = {}
            for row in eligible:
                if row.get('last_objection_in'):
                    objections.setdefault(row['last_objection_in'], set()).add(row['id'])
                for digest in row.get('objection_receipts', {}).values():
                    objections.setdefault(digest, set()).add(row['id'])
            required = reports | objections.keys()
            events = self.store.db.execute(
                "SELECT payload FROM runtime_events WHERE task_id=? AND kind='review_findings' "
                "AND json_extract(payload,'$.receipt_sha256') IN (" + ','.join('?' for _ in required) + ")",
                (task_id, *required))
            receipts = {}
            for (raw,) in events:
                event = decode_json(raw)
                receipt = decode_json(_read(Path(event['artifact_root']) / 'receipt.json', 8388608))
                digest = event['receipt_sha256']
                if hash_value(receipt) != digest:
                    raise ValueError('Journal finding no longer matches its sealed review')
                payload = verify_receipt(receipt, require_current_policy=False)['result']['payload']
                if digest in reports and not any(finding_id(finding) == content for finding in payload['findings']):
                    raise ValueError('Journal finding no longer matches its sealed review')
                disputed = {item['id'] for item in payload.get('finding_followup', []) if item['outcome'] == 'STILL_OPEN'}
                if objections.get(digest, set()) - disputed:
                    disputed.update(_duplicate_objections(receipt, payload))
                if not objections.get(digest, set()) <= disputed:
                    raise ValueError('Journal objection no longer matches its sealed review')
                receipts[digest] = receipt
            if receipts.keys() != required:
                raise ValueError('Journal finding has no authenticated last review')
            return eligible[0]['finding'], max(receipts.values(), key=lambda row: row.get('ended_at_utc') or ''), eligible
        receipt = self._receipt(task_id)
        finding = next((row for row in self._review(task_id, receipt) if finding_id(row) == key), None)
        if finding is None:
            raise ValueError('Unknown finding id for the current review receipt')
        return finding, receipt, []

    def dispose(self, task_id, key, disposition, *, reason, user_message_ref, owner_quote=None, evidence=()):
        if disposition not in DISPOSITIONS:
            raise ValueError('Disposition must be waive or disprove')
        text(reason, 'reason', limit=4000)
        text(user_message_ref, 'user_message_ref', limit=2000)
        # Evidence belongs to a disproof; a waiver accepts the finding and records none.
        evidence = list(evidence or ()) if disposition == 'disprove' else []
        if disposition == 'disprove':
            _disproof_evidence(self.store.repo, evidence)
        from .tasks import TaskService
        from .state import now
        tasks = TaskService(self.store)
        contract_hash = tasks.snapshot(task_id)['contract_hash']
        finding, receipt, journal_rows = self._disposition_target(task_id, key)
        if disposition == 'waive' and finding.get('severity') not in WAIVABLE:
            raise ValueError('P0/P1 findings cannot be waived; fix them or disprove them with evidence')
        from .prompts import resolve
        captured = resolve(self.store, user_message_ref)
        if owner_quote is not None:
            text(owner_quote, 'owner_quote', limit=2000)
        if captured is None and not (owner_quote or '').strip():
            raise ValueError('An owner disposition needs the owner prompt:<id> from `ase prompt list` '
                             'or, without prompt capture, --owner-quote with the owner\'s exact words')
        if captured is None and finding.get('severity') in {'P0', 'P1'} and capture_in_use(self.store, task_id):
            raise ValueError('This task uses prompt capture: a P0/P1 disproof needs the owner prompt:<id> from `ase prompt list`, '
                             'not a quote')
        if captured is not None and captured['captured'] < (receipt.get('ended_at_utc') or ''):
            raise ValueError('The cited owner prompt predates this review; cite the owner decision made after it')
        entry = {'disposition': disposition, 'severity': finding.get('severity'), 'message': finding.get('message'),
                 'reason': reason, 'user_message_ref': user_message_ref, 'verified': captured is not None,
                 'owner_asserted': captured is None,
                 # Capture proves when the owner wrote, not what it covers; the excerpt lets readers check.
                 'prompt_excerpt': _excerpt(captured['text']) if captured else None,
                 'owner_quote': _excerpt(owner_quote) if owner_quote and captured is None else None,
                 'evidence': evidence, 'contract_hash': contract_hash, 'recorded': now()}
        with transaction(self.store.db) as db:
            if (tasks.snapshot(task_id)['contract_hash'] != contract_hash
                    or self._disposition_rows(task_id, key) != journal_rows
                    or (not journal_rows and self._receipt(task_id) != receipt)):
                raise ValueError('Finding or contract changed before recording the owner decision')
            old = read_record(db, KIND, task_id)
            payload = dict(old['payload'] or {})
            payload[finding_id(finding)] = entry
            write_record(db, KIND, task_id, payload, expected_revision=old['revision'])
        return {'id': key, **entry}
