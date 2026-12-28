"""Independent AC and review orchestration; no implementation or self-approval."""
import copy
import functools
import time
from ..adapters import get_adapter
from ..evidence.representation import (REQUESTED_ANSWER, REQUESTED_PREFIX, owners, part_key, parts as review_parts,
                                       requested_answer)
from ..findings import FREE_ROUNDS, LATE_ROUND, Findings, late_round_schema, listed, review_followup_schema
from ..gates import GateService, open_stages, source_snapshot, verification_context_hash
from ..state import hash_value, read_record, transaction

from ..execution.ports import VerificationContext
from .justification_sessions import _payload


def _scoped_ac_schema(base, acceptance_ids, *, enabled):
    """Constrain opt-in bugfix replies without changing legacy wire contracts."""
    if not enabled:
        return base
    schema = copy.deepcopy(base)
    criteria = schema['properties']['criteria']
    criteria.update(minItems=len(acceptance_ids), maxItems=len(acceptance_ids))
    if acceptance_ids:
        criteria['items']['properties']['id'] = {
            **criteria['items']['properties']['id'], 'enum': acceptance_ids}
    return schema


DOUBTS = ('or in limits when the schema has it; list in unverified_material each material change{part} whose correctness '
          'the packet does not let you establish, with the exact repository path of the file that would settle it. That is only '
          'a note for the owner and does not block: report as a finding wrong behaviour you can show and a material change '
          'without a requirement or owner decision in the packet.')
REQUESTED = ('Another session of this review could not establish the points in handoff.requested.unsettled. Files it named are '
             'now under ' + REQUESTED_PREFIX + '; cite them by their repository path. Report as a P0, P1 or P2 finding each '
             'point that turns out wrong and any other defect these files show. Leave a point out only when the files confirm '
             'it; otherwise repeat it in unverified_material. Do not repeat the findings in handoff.requested.reported.')


def _late_round(rounds, schema, handoff):
    if rounds < FREE_ROUNDS:
        return schema
    handoff['instruction'] += LATE_ROUND
    return late_round_schema(schema)


def _requested_files(context, task, source, request, doubts):
    import re
    from ..core import KEY_FILE
    from ..evidence.compact import expand_packet
    from ..model_limits import packet_budget
    from ..protocol import canonical
    from ..source_coverage import readable_source
    packet = expand_packet(request['source_packet'])
    absent = source['files'].keys() - {row['path'] for row in packet['files']} - set(packet['coverage'].get('omitted', ()))
    named = set()
    for name in re.findall(r'[\w.-]+(?:/[\w.-]+)*', ' '.join(doubts).replace('\\', '/')):
        name = name.rstrip('.')
        found = [path for path in source['files'] if path == name or path.endswith('/' + name)]
        if ('.' in name or '/' in name) and len(found) == 1:
            named.update(found)
    rows = []
    for path in named & absent:
        try:
            row = None if KEY_FILE.search(path) else readable_source(context.store.repo, path)
        except (OSError, ValueError):
            continue
        if row and row['sha256'] == source['files'][path].removesuffix(':x'):
            rows.append({**row, 'path': REQUESTED_PREFIX + path})
    room, kept = packet_budget(task['contract'], context.store.db, 'review') - len(canonical(request)), []
    for row in sorted(rows, key=lambda row: len(row['content'])):
        room -= len(canonical(row)) + len(row['path'])
        if room > 0:
            kept.append(row)
    return kept


def _ask_with_requested_files(context, task, source, rounds, schema, reviews):
    task_id, planned, firsts = task['task_id'], [], {}
    try:
        for label, chain, request, receipt in reviews:
            payload = _payload(receipt)
            doubts = payload.get('unverified_material')
            files = (_requested_files(context, task, source, request, doubts)
                     if doubts and not requested_answer(context.store, receipt) else [])
            if files:
                handoff = {name: request['handoff'][name] for name in ('stage_id', 'purpose', 'review_part')
                           if name in request['handoff']}
                handoff.update(instruction=REQUESTED, requested={'unsettled': doubts, 'reported': payload['findings']})
                planned.append((label, chain, context._request(
                    task_id, 'review', _late_round(rounds, schema, handoff), handoff, requested=files)))
                firsts[label] = receipt
        answers = context._call(task_id, lambda timeout: _run_sessions(context, task_id, planned, timeout))[0] if planned else {}
    except (ValueError, OSError):
        return []
    return [(label, request, firsts[label], answers[label]['receipt']) for label, _, request in planned
            if label in answers and answers[label]['receipt'].get('status') == 'COMPLETE']


def _with_finding_history(journal, task, stage_id, part_id, schema, handoff):
    journal.seed_current_review(task, stage_id, part_id)
    history = journal.for_review(task, stage_id, part_id)
    if stage_id is None and part_id is None:
        active = {stage['id'] for stage in task['contract']['stages']}
        resolved = [row for row in journal.journal(task['task_id']) if row['stage_id'] in active
                    and row['status'] == 'RESOLVED']
        if resolved:
            handoff['resolved_stage_findings'] = resolved[-40:]
            handoff['instruction'] += (' Earlier stage closures in resolved_stage_findings are historical. '
                'Use them when judging the whole task and report a current regression only with current evidence.')
    if history:
        from .justification import enabled
        handoff['finding_history'] = list(history.values())
        handoff['instruction'] += (
            ' Reconcile earlier findings using handoff.finding_history. Focus the follow-up on the changed '
            'source and actual checks of each OPEN finding. List its ID in finding_followup with '
            'FIXED or DISPROVED only with concrete current evidence and its exact packet path in source. '
            'For a repair that removed the offending file, cite its removal in _ase_context/source_changes.json. '
            + (('For a finding about the intent trace or the change ledger, cite _ase_context/change_evidence.json. '
                + ('A finding owned by a review part closes here only by citing a path this packet holds. '
                   if review_parts(task['contract']) else ''))
               if stage_id is None and part_id is None and enabled(task['contract']) else '') +
            'Return STILL_OPEN or UNVERIFIED when the defect remains or proof is missing. For a still-current '
            'defect, report the current actionable finding and set same_finding_id to its prior ID even '
            'if the line or wording changed. RESOLVED and OWNER_DISPOSED findings are historical. Report one again only with '
            'current evidence of a regression. Use an empty same_finding_id for a genuinely new finding.')
    return review_followup_schema(schema, history), history


def _review_inputs_current(context, task_id, stage_id, approved_stage, authority, bindings):
    if context._stop_requested(task_id) or context._authority_binding(task_id, stage_id) != authority:
        return False
    task = context.tasks.snapshot(task_id)
    try:
        context.tasks.require_approval(task_id, approved_stage, allow_terminal=task['state'] == 'COMPLETED')
    except ValueError:
        return False
    checks = read_record(context.store.db, 'checks', task_id)['payload'] or {}
    if (task['contract_hash'] != bindings['contract_sha256'] or task['proposal_hash'] != bindings['proposal_sha256']
            or context.store.workspace_id != bindings['workspace_id'] or authority['plan_hash'] != bindings['plan_sha256']
            or hash_value(checks) != bindings['check_sha256'] or checks.get('source_changed_during_checks')
            or checks.get('task_id') != task_id or checks.get('workspace_id') != bindings['workspace_id']
            or checks.get('contract_hash') != bindings['contract_sha256'] or checks.get('plan_hash') != bindings['plan_sha256']
            or checks.get('fingerprint') != bindings['fingerprint']
            or source_snapshot(context.store, task['contract'], task_id=task_id)['fingerprint'] != bindings['fingerprint']
            or verification_context_hash(context.store, task['contract'], task_id, stage_id)
                != bindings['verification_context_sha256']):
        return False
    if stage_id is None:
        from ..lead_review import LeadReview
        return LeadReview(context.store).binding(task_id) == bindings.get('lead_review_sha256')
    return True


class VerificationService:
    def __init__(self, context: VerificationContext, ac_schema, review_schema):
        self.context = context
        self.ac_schema = ac_schema
        self.review_schema = review_schema

    def verify(self, task_id, stage_id=None):
        context = self.context
        task = context.tasks.snapshot(task_id)
        from ..testing.adequacy import TestAdequacy, required, ADEQUACY_SCHEMA
        adequacy = required(task['contract'], stage_id)
        test_plan = TestAdequacy(context.store).snapshot(task_id)['payload'] if adequacy else None
        if adequacy and not test_plan:
            raise ValueError('Save the original scenario/test adequacy plan before independent verification: `ase adequacy plan '
                             + task_id + ' --file <plan.json> --expected-revision 0`')
        if adequacy and (test_plan['contract_hash'] != task['contract_hash']
                or test_plan['proposal_hash'] != task['proposal_hash']
                or test_plan['execution_plan_hash'] != context.tasks.execution_plan(task_id)['plan_hash']):
            raise ValueError('Refresh the stale test adequacy plan before independent verification: `ase adequacy plan ' + task_id + '`')
        approved = task["approved_stage_ids"] or ([task["contract"]["stages"][0]["id"]] if task["contract"].get("parent_task_id") else [])
        if not approved:
            raise ValueError("Independent verification requires current proposal approval")
        approved_stage = stage_id or approved[0]
        context.tasks.require_approval(task_id, approved_stage, allow_terminal=task["state"] == "COMPLETED")
        source = source_snapshot(context.store, task['contract'], task_id=task_id)
        protected = GateService(context.store).unauthorized_protected(task, source)
        if protected:
            raise ValueError('Unauthorized protected file changes: ' + ', '.join(sorted(protected)) + '. No session was started. Undo them, '
                             'or record the owner\'s permission for them: `ase task authorize-protected ' + task_id
                             + ' --path PATH --reason TEXT --user-message-ref REF`')
        from ..finish import unfinishable
        refused = unfinishable(context.store, task, source)
        if refused:
            raise ValueError('; '.join(refused) + '. `ase task finish` would refuse this. No acceptance or review session was started: correct it first. '
                             'Where only the size, a missing test, a key or a mention is judged wrongly, commit the change and repeat: '
                             'finish then decides on the committed branch')
        if stage_id is None:
            _refuse_early(context.store, task)
        authority = context._authority_binding(task_id, stage_id)
        chains = _build_backend_chains(context, task_id, task['contract'])
        # Read before any session (the blind pass included) starts: a corrupted receipt row must
        # fail before a paid session runs, not discard completed ones.
        from ..candidate_capture import implementation_receipts
        implementations = implementation_receipts(context.store.db, task_id)
        from ..testing.bugfix import assessment_schema, required as bugfix_required
        from ..testing.adequacy import _compatible_stages
        from ..profiles import stage_evidence_specs
        checks=context.tasks.execution_plan(task_id)['checks']
        selected=[stage for stage in task['contract']['stages'] if stage_id is None or stage['id']==stage_id]
        active_ac={name for stage in selected for name in stage['acceptance_ids']}
        verification_scope={'stage_id':stage_id,
            'acceptance_ids':[row['id'] for row in task['contract']['acceptance'] if stage_id is None or row['id'] in active_ac],
            'check_ids':[row['id'] for row in stage_evidence_specs(task['contract'],checks,stage_id)],
            'scenario_ids':[row['id'] for row in (test_plan or {}).get('scenarios',[])
                if stage_id is None or stage_id in _compatible_stages(task['contract'],checks,row)],
            'bugfix_stage_ids':[stage['id'] for stage in selected if bugfix_required(task['contract'],stage['id'])]}
        active_scenarios={row['id']:row for row in (test_plan or {}).get('scenarios',[])}
        verification_scope['scenario_check_ids']={name:active_scenarios[name]['evidence_ids'] for name in verification_scope['scenario_ids']}
        verification_scope['bugfix_check_ids']={row['stage_id']:sorted({check for name in row['regression_scenario_ids'] for check in active_scenarios[name]['evidence_ids']})
            for row in (test_plan or {}).get('bugfixes',[]) if row['stage_id'] in verification_scope['bugfix_stage_ids']}
        ac_schema=_scoped_ac_schema(self.ac_schema,verification_scope['acceptance_ids'],
            enabled=bugfix_required(task['contract']))
        sessions = [('adequacy', 'review', assessment_schema(ADEQUACY_SCHEMA,task['contract'],stage_id,plan=test_plan))] if adequacy else []
        from .schema import review_schema_for
        sessions.extend((("ac", "ac", ac_schema), ("review", "review", review_schema_for(task['contract'], self.review_schema))))
        peer_instruction = (
            ' Do not wait for another verification receipt. Test adequacy runs independently in this same batch. '
            'A pending or missing adequacy receipt is expected in this packet and is checked separately by the gate. '
            'Judge the assigned criteria or code against actual test source and executed results. '
            'Report a concrete coverage gap when relevant to your judgment.'
        ) if adequacy else ''
        from . import blind
        change = _change(context, task, task_id, stage_id)
        repeated = _repeated_code(change)
        journal = Findings(context.store)

        def record(request, receipt, part_id, history, others):
            if receipt.get('status') == 'COMPLETE' and receipt.get('evidence_kind') == 'independent_cli':
                session = receipt.get('session_id')
                try:
                    if (not session or any(session == other.get('session_id') or
                            receipt['execution_id'] == other.get('execution_id') for other in others)):
                        raise ValueError('The review reused another role or lacked an independent provider session')
                    journal.record_review(task, stage_id, part_id, receipt, presented=history, expected_request=request,
                        sibling_evidence_sha256=sibling_evidence if part_id is not None else None,
                        check_current=lambda: _review_inputs_current(context, task_id, stage_id, approved_stage,
                                                                      authority, request['bindings']))
                except (ValueError, OSError, KeyError, TypeError) as journal_error:
                    from ..core import redact
                    journal.withhold(task_id, stage_id, part_id, receipt, redact(str(journal_error))[:1000])

        blind_findings, blind_sha256, judged = [], None, []
        rounds = journal.earlier_rounds(task, stage_id, source['fingerprint'])
        base_schema = review_schema_for(task['contract'], self.review_schema)
        if blind.enabled(task['contract']):
            # The blind pass sees the change and its base, not the request, proposal or earlier verdicts. It runs
            # first, so the scope review can show which of its blocking findings the requirement explicitly asks for.
            handoff = {'instruction': blind.INSTRUCTION + (REPEATED_INSTRUCTION if repeated else ''), 'stage_id': stage_id,
                       'purpose': blind.PURPOSE, **repeated}
            schema = _late_round(rounds, base_schema, handoff)
            blind_planned = [(blind.LABEL, chains['review'], context._request(task_id, 'review', schema, handoff))]
            blind_results, blind_error = _run_unfinished(context, task_id, blind_planned, 'verification_blind',
                                                         {blind.LABEL: blind.key(task_id, stage_id)})
            blind_receipt = (blind_results.get(blind.LABEL) or {}).get('receipt')
            if blind_error is not None:
                raise blind_error
            with transaction(context.store.db):
                record(blind_planned[0][2], blind_receipt, None, {}, implementations)
            for _, request, first, receipt in _ask_with_requested_files(context, task, source, rounds, base_schema, [
                    (*blind_planned[0], blind_receipt)]):
                with transaction(context.store.db):
                    record(request, receipt, None, {}, implementations)
                    context._save(REQUESTED_ANSWER, hash_value(first), receipt)
            judged = [row for row in (blind_receipt, requested_answer(context.store, blind_receipt)) if row]
            blind_findings = [row for receipt in judged for row in blind.blocking_findings(_payload(receipt)) if not listed(row)]
            blind_sha256 = hash_value(blind_receipt)
        unsettled = _justification_passes(context, task, task_id, change, chains['review'], base_schema)
        if unsettled:
            return unsettled
        planned = []
        journal_scopes = {}
        sibling_evidence = None
        for label, role, schema in sessions:
            instruction = ("Independently assess the configured criteria against the original request, actual packet source, source_changes baseline manifest, captured before-files and command logs. Return exactly the configured criterion IDs and preserve expected wording. Evaluate original-request constraints under the relevant criteria; a missing material constraint is UNVERIFIED/BLOCKED, never an extra ignored criterion. PASS needs meaningful evidence. Broader limitations do not invalidate concrete evidenced behavior."
                           if role == "ac" else "Independently review actual source for actionable defects P0-P3. P0/P1/P2 block. Do not downgrade to obtain approval. State coverage limits in summary, " + DOUBTS.format(part=''))
            handoff = {'instruction': instruction, 'stage_id': stage_id,'verification_scope':verification_scope}
            if label != 'adequacy':
                handoff['instruction'] += peer_instruction
            if label == 'ac' and stage_id is None:
                from ..lead_review import LeadReview, acceptance_schema
                if LeadReview(context.store).configured(task_id):
                    schema = acceptance_schema(schema)
                    handoff['instruction'] += (' Explicitly challenge the original lead classification, its complete requirement-anchored critiques and evidence/resolutions. '
                        'Return the extra lead_review disposition. A structurally eligible but semantically complex exemption is DISAGREE; '
                        'three generic PASS summaries are INSUFFICIENT. A justified current trivial exemption may have sufficient exemption evidence without three passes. '
                        'Absent material proof is UNVERIFIED. Do not add uncontracted criterion IDs.')
            if label == 'adequacy':
                handoff.update(purpose='test_adequacy', test_plan_sha256=test_plan['test_plan_sha256'],
                    instruction='Independently assess test adequacy against original requirements, scenario plan, actual test sources/assertions and executed logs. Challenge omitted material risks and consumer boundaries. Positive counts alone do not prove adequacy. Return only the configured adequacy schema; missing required proof is UNVERIFIED/BLOCKED. '
                        'Use handoff.test_source_candidates to locate exact packet file paths for evidence.test_source. A declared private script is admissible only under its listed check ID. '
                        'Repository candidates are a shortlist; another supplied repository file is eligible if it contains the assertion actually exercised by the cited check. '
                        'Use logs and check summaries to substantiate execution. The test_source must be the current source body: exclude logs, summaries, diffs and before versions. '
                        'A build alone cannot show a behavioral test ran. When case-level execution is required, cite an observed successful case; otherwise report required proof you cannot establish as UNVERIFIED. '
                        'missing_coverage and additional_scenarios block completion: list there only material gaps of '
                        'handoff.verification_scope (a material ambiguity counts), and put optional suggestions and low-risk '
                        'notes in summary.' + (' Judge only this stage\'s scenarios; other stages are verified separately.'
                        if stage_id is not None else ''))
            if bugfix_required(task['contract'],stage_id):
                handoff['instruction'] += (' Independently challenge the bugfix investigation: trace the real caller, boundary, callee and authoritative contract to the first divergence; distinguish a confirmed cause from a symptom or workaround. '
                    'Establish why this correction is necessary, including alternatives to any new merger/wrapper/cache/retry and preservation of other legitimate response fields. '
                    'Inspect a discriminating original-failure regression through the actual consumer, grounded fixtures and before/after or supported fault-injection evidence. Helper-only green tests are insufficient. '
                    'In _ase_context/actual_checks.json, baseline_failures names executed checks from the original source; log_packet_path points to the verified before-fix log. Compare it with the current matching check and confirm that both exercise the named consumer case. '
                    'For adequacy return separate cause, necessity and regression judgments for each active software stage. Missing proof is UNVERIFIED/BLOCKED; confirmed inadequacy is FAIL. Do not invent missing facts or require destructive live reproduction.')
            handoff['instruction'] += (' The host-computed verification_scope names the obligations CURRENT at this gate. '
                'AC criteria IDs come ONLY from acceptance_ids; never put scenario IDs or stage IDs in criteria. Adequacy scenario IDs come ONLY from scenario_ids, and its bugfix stage IDs ONLY from bugfix_stage_ids. '
                'Use scenario_check_ids and bugfix_check_ids for the corresponding evidence.check_id values; an unrelated current check is not mapped proof. '
                'For a stage these sets may be empty; do not require a downstream check or a causal judgment outside this stage schema as current missing_coverage. '
                'Keep later/unselected obligations explicitly pending in limitations or summary, never claim they passed. At a whole-task gate all configured mandatory obligations remain current. '
                'Missing CURRENT evidence still blocks; substantive defects observable in current source remain actionable findings regardless of the later execution schedule.')
            if review_parts(task['contract']) and label == 'review':
                # Only code review is split: the whole-task review judges the cross-part level. Acceptance and test
                # adequacy are not told to ignore bodies they lack; their missing proof stays blocking.
                handoff['instruction'] += (' Changed-file bodies marked REVIEWED_IN_PART in _ase_context/changed_files.json '
                    'are code-reviewed by separate independent part sessions that the gate requires; judge the contract, '
                    'evidence and cross-part level and do not report those bodies as your gap. '
                    'Inspect context_only files for interactions that matter to this judgment.')
            # Requests (packets, DB reads) are built here on the owning thread; sessions run below.
            if label == 'review':
                schema = _late_round(rounds, schema, handoff)
                schema, history = _with_finding_history(journal, task, stage_id, None, schema, handoff)
                journal_scopes[label] = (None, history)
                if repeated:
                    handoff.update(repeated)
                    handoff['instruction'] += REPEATED_INSTRUCTION
                if blind_findings:
                    handoff.update(blind_findings=blind_findings, blind_receipt_sha256=blind_sha256)
                    handoff['instruction'] += blind.CONFLICT_INSTRUCTION
                    schema = blind.conflict_schema(schema, [row['finding_id'] for row in blind_findings])
                from . import justification
                if stage_id is None and justification.enabled(task['contract']):
                    # The whole-task review checks the implementer's evidence with searches the gate then runs.
                    lists = sorted(justification.evidence_lists(context.store, task['contract'], task_id))
                    if lists:
                        handoff['evidence_lists'] = lists
                        handoff['instruction'] += justification.EVIDENCE_INSTRUCTION
                        schema = justification.evidence_check_schema(schema, lists)
            request = context._request(task_id, role, schema, handoff)
            planned.append((label, chains[role], request))
            if label == 'review' and stage_id is None and review_parts(task['contract']):
                from ..evidence.compact import expand_packet
                from ..findings import _change_evidence_sha256
                sibling_evidence = _change_evidence_sha256(expand_packet(request['source_packet'])['files'])
        for part in review_parts(task['contract']):
            # Owner-approved split: each part's changed files get their own independent review session.
            handoff = {'instruction': ('Independently review actual source for actionable defects P0-P3. P0/P1/P2 block. '
                'Do not downgrade to obtain approval. This packet is review part ' + part['id'] + ' of an owner-approved split: '
                'review the changed files of this part (see _ase_context/changed_files.json); files of other parts (counted in in_other_parts) are '
                'reviewed by other independent sessions and are not your coverage gap. Inspect context_only files for interactions '
                'with this part. Their changes belong to the named part. State coverage limits in summary, '
                + DOUBTS.format(part=' of this part') + peer_instruction),
                'stage_id': stage_id, 'verification_scope': verification_scope, 'review_part': part}
            if repeated:
                paths = {hunk['id']: hunk['path'] for hunk in change[0]}
                handoff.update(repeated, new_things=[thing for thing in repeated['new_things']
                                                     if part['id'] in owners(task['contract'], paths[thing['hunk']])])
                handoff['instruction'] += REPEATED_INSTRUCTION
            label = 'review_part:' + part['id']
            schema, history = _with_finding_history(journal, task, stage_id, part['id'],
                                                   _late_round(rounds, base_schema, handoff), handoff)
            journal_scopes[label] = (part['id'], history)
            planned.append((label, chains['review'], context._request(task_id, 'review', schema, handoff)))
        results, error = context._call(task_id, lambda timeout: _run_sessions(context, task_id, planned, timeout))

        def others(label):
            return [*implementations, *(result['receipt'] for other, result in results.items() if other != label)]
        # Completed sessions keep their receipts even when a sibling failed, so a retry is visible
        # and the gate judges each receipt on its own bindings.
        for label, _, request in planned:
            if label in results and (error is None or results[label]['receipt'].get('status') == 'COMPLETE'):
                receipt = results[label]['receipt']
                if label.startswith('review_part:'):
                    kind, key = 'verification_part', part_key(task_id, stage_id, label.split(':', 1)[1])
                else:
                    kind, key = 'verification', task_id + ':' + label + (':' + stage_id if label == 'adequacy' and stage_id else '')
                if label not in journal_scopes:
                    context._save(kind, key, receipt)
                    continue
                with transaction(context.store.db):
                    record(request, receipt, *journal_scopes[label], others(label))
                    context._save(kind, key, receipt)
        if error is not None:
            raise error
        judged += [results[label]['receipt'] for label in journal_scopes if label in results]
        for label, request, first, receipt in _ask_with_requested_files(context, task, source, rounds, base_schema, [
                (*row, results[row[0]]['receipt']) for row in planned if row[0] in journal_scopes and row[0] in results]):
            judged.append(receipt)
            with transaction(context.store.db):
                record(request, receipt, journal_scopes[label][0], {}, others(label))
                context._save(REQUESTED_ANSWER, hash_value(first), receipt)
        if (all(receipt.get('status') == 'COMPLETE' for receipt in judged)
                and any(blind.blocking_findings(_payload(receipt)) for receipt in judged)):
            journal.count_round(task, stage_id, source['fingerprint'])
        return GateService(context.store).gate(task_id, stage_id=stage_id)


def _refuse_early(store, task):
    from ..lead_review import LeadReview
    from ..tasks import run_command
    unfinished = open_stages(store, task)
    changed = None if unfinished or task['state'] == 'COMPLETED' else LeadReview(store).changed_stage(task['task_id'])
    if unfinished or changed:
        raise ValueError(('Not complete for the current contract: stage ' + ', '.join(unfinished) if unfinished else
                          'The source, the checks or the framework changed after stage ' + changed
                          + ' was verified and before the first lead critique')
                         + '. No session was started: run ' + run_command(store, task) + ' first')
    lead = LeadReview(store).gate(task['task_id'])
    if lead['status'] == 'BLOCKED':
        raise ValueError('Lead review: ' + '; '.join(lead['blocked_reasons']) + '. No session was started'
                         + ('' if lead['next_action'] in lead['blocked_reasons'] else '. ' + lead['next_action']))


def _change(context, task, task_id, stage_id):
    from . import justification
    from .existing_code import things_with_hits
    from .hunks import load_patterns
    if stage_id is not None or not justification.enabled(task['contract']):
        return None
    baseline = read_record(context.store.db, 'baseline', task_id)['payload']
    source = source_snapshot(context.store, task['contract'], task_id=task_id)
    hunks, _, _ = justification.current_hunks(context.store, task['contract'], task_id, baseline, source)
    try:
        patterns = load_patterns(context.store.repo)
    except ValueError:
        return None  # The invalid project patterns are a gate blocker; no validator session can be judged against them.
    return hunks, *things_with_hits(context.store.repo, hunks, source['files'], patterns)


REPEATED_INSTRUCTION = (' handoff.new_things lists the added code that a script found repeated elsewhere in the repository; '
                        'judge each place in hits as a possible existing equivalent. An empty list means that the search '
                        'found none in the code files it reads: it does not read styles, tests, documentation, configuration, '
                        'generated or migration files, or files over 1 MiB.')


def _repeated_code(change):
    if change is None:
        return {}
    _, new_things, cut = change
    return {'new_things': [thing for thing in new_things if thing.get('hits')], **({'new_things_cut': cut} if cut else {})}


def _justification_passes(context, task, task_id, change, chain, base_schema):
    """Blind justification and the skeptical-lead pass: ticket, intent and diff only (whole-task verification)."""
    from . import justification_sessions as passes
    if change is None:
        return
    hunks, new_things, cut = change
    ids = [hunk['id'] for hunk in hunks]
    requirements = [row['id'] for row in (task['contract'].get('intent') or {}).get('requirements', [])]
    planned = [(passes.LABELS[purpose], chain, context._request(
        task_id, 'review', passes.schema(base_schema, purpose, ids, requirements, new_things),
        {'instruction': passes.INSTRUCTIONS[purpose], 'stage_id': None, 'purpose': purpose,
         'hunks': passes.hunk_view(hunks), **({'new_things': new_things} if purpose == passes.COMPLEXITY else {}),
         **({'new_things_cut': cut + ' Judge the others from handoff.hunks; name what you could not judge in '
                                     'unverified_material.'} if cut and purpose == passes.COMPLEXITY else {})}))
        for purpose in passes.PURPOSES]
    _, error = _run_unfinished(context, task_id, planned, 'verification_justification',
                               {passes.LABELS[purpose]: passes.key(task_id, None, purpose) for purpose in passes.PURPOSES})
    if error is not None:
        raise error
    verdict = GateService(context.store).gate(task_id)
    if (verdict.get('change_justification') or {}).get('open_findings'):
        return {**verdict, 'next_action': (
            'Settle each finding in change_justification.open_findings (fix it, or record the owner\'s decision), then run '
            '`ase task verify ' + task_id + '`. Run `ase task check ' + task_id + '` before it only when a source file '
            'changed, or when the finding is a mistake of the pass itself (a hunk not judged, a reused session, a P0-P2 '
            'that cited code disproves): a new check makes every pass be asked again (with a lead review, '
            'after one more lead critique). '
            'The acceptance, test adequacy and code review sessions were not started.')}


def _build_backend_chains(context, task_id, contract):
    from ..tasks import list_role_backends
    built, missing, chains = {}, {}, {}
    for role in ('ac', 'review'):
        names = list_role_backends(contract, role)
        for backend in names:
            if backend in built or backend in missing:
                continue
            try:
                built[backend] = (context._runner(task_id, role, backend), get_adapter(backend))
            except ValueError as error:
                if not str(error).startswith('CLI_NOT_INSTALLED'):
                    raise
                missing[backend] = error
        if all(backend in missing for backend in names):
            raise missing[names[0]]
        chains[role] = [(backend, *built.get(backend, (None, None))) for backend in names]
    return chains


def _run_first_available(chain, request, timeout, cancel_requested):
    deadline = time.monotonic() + timeout
    last = max(index for index, (_, runner, _) in enumerate(chain) if runner is not None)
    skipped, remaining = [], timeout
    for index, (backend, runner, adapter) in enumerate(chain):
        if runner is None:
            skipped.append({'backend': backend, 'blocker': 'CLI_NOT_INSTALLED'})
            continue
        outcome = runner.run(adapter, request, timeout=remaining, cancel_requested=cancel_requested, fallback_from=skipped)
        receipt = outcome['receipt']
        remaining = deadline - time.monotonic()
        if index == last or receipt['capabilities'].get('available') or cancel_requested() or remaining <= 0:
            return outcome
        skipped.append({'backend': backend, 'blocker': receipt['error'], 'execution_id': receipt['execution_id']})


def _finished(context, task_id, kind, key, request, reasons):
    from ..protocol import canonical, sha256
    from ..runner import verify_receipt
    from ..testing.adequacy import TestAdequacy, required
    saved, *final = (read_record(context.store.db, *place)['payload'] or {}
                     for place in ((kind, key), ('verification', task_id + ':ac'), ('verification', task_id + ':review')))
    bindings, stage_id = request['bindings'], request['handoff']['stage_id']
    ended = [receipt.get('status') == 'COMPLETE' and receipt.get('bindings') == bindings for receipt in final]
    if required(context.tasks.snapshot(task_id)['contract'], stage_id):
        adequacy = TestAdequacy(context.store).current_receipt(task_id, stage_id) or {}
        ended.append(adequacy.get('status') == 'COMPLETE'
                     and adequacy.get('bindings') == {k: v for k, v in bindings.items() if k != 'lead_review_sha256'})
    journal = Findings(context.store)
    if any(journal.projection_error(task_id, stage_id, row) for row in (saved, requested_answer(context.store, saved))):
        return None
    if (saved.get('request_sha256') != sha256(canonical(request))
            or all(ended) and _still_blocks(request['handoff']['purpose'], reasons())):
        return None
    try:
        verify_receipt(saved)
    except (ValueError, OSError, KeyError, TypeError):
        return None
    return {'receipt': saved}


def _still_blocks(purpose, reasons):
    from . import blind, justification_sessions as passes
    title = {blind.PURPOSE: blind.TITLE, **passes.TITLES}[purpose]
    return any(reason.startswith(title + ':') and not reason.startswith((passes.QUESTION, passes.UNPROVEN_ANSWER))
               for reason in reasons)


def _run_unfinished(context, task_id, planned, kind, keys):
    stage_id = planned[0][2]['handoff']['stage_id']
    reasons = functools.cache(lambda: GateService(context.store).gate(task_id, stage_id=stage_id)['reasons'])
    results = {label: _finished(context, task_id, kind, keys[label], request, reasons) for label, _, request in planned}
    waiting = [row for row in planned if results[row[0]] is None]
    if not waiting:
        return results, None

    def keep(label, receipt):
        if receipt.get('status') == 'COMPLETE':
            context._save(kind, keys[label], receipt)

    fresh, error = context._call(task_id, lambda timeout: _run_sessions(context, task_id, waiting, timeout, keep=keep))
    for label, result in fresh.items() if error is None else ():
        context._save(kind, keys[label], result['receipt'])
    return {**results, **fresh}, error


def _run_sessions(context, task_id, planned, timeout, *, keep=None):
    """Run independent sessions concurrently in one accounted call; each stays its own process.

    SQLite is only touched on the owning thread: the stop request is polled here and handed to
    the workers through an event.
    """
    if len(planned) == 1:
        label, chain, request = planned[0]
        return {label: _run_first_available(chain, request, timeout, lambda: context._stop_requested(task_id))}, None
    import concurrent.futures
    import threading
    stop = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(planned)) as pool:
        futures = {label: pool.submit(_run_first_available, chain, request, timeout, stop.is_set)
                   for label, chain, request in planned}
        pending = set(futures.values())
        while pending:
            done, pending = concurrent.futures.wait(pending, timeout=0.5)
            for label, future in futures.items() if keep else ():
                if future in done and future.exception() is None:
                    keep(label, future.result()['receipt'])
            # A failed sibling or a stop request cancels the remaining sessions.
            if pending and not stop.is_set() and (any(f.exception() for f in done) or context._stop_requested(task_id)):
                stop.set()
        results, error = {}, None
        for label, future in futures.items():
            if future.exception() is None:
                results[label] = future.result()
            elif error is None:
                error = future.exception()
        return results, error
