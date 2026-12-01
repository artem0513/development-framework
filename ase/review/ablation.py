"""Hunk ablation: revert one ledger chain (and each chain member alone) and rerun the acceptance checks.

A chain or member whose removal leaves every check green is not needed by the checks: the gate
blocks it until it is removed, or until its ledger entry records `coverage_gap` naming the
requirement no automated check covers (reported, never silent). Ablation is relative to the
task's own tests, which the implementer may have written: it catches untested additions, it does
not prove necessity. Source files are never touched: each run uses a disposable copy of the task
repository's tracked and untracked, non-ignored files. Ignored dependency folders (`ablation_links`)
are linked in rather than copied, so checks can still write into those real folders (caches).
"""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from ..state import hash_value, now, read_record, transaction, write_record

KIND = 'justification_ablation'
# Check kinds that express acceptance; builds, linters and artifacts are not ablated.
ACCEPTANCE_KINDS = ('test',)
DEFAULT_CHECK_TIMEOUT_SECONDS = 300


def _link(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        import _winapi
        _winapi.CreateJunction(str(source), str(destination))
    else:
        os.symlink(source, destination, target_is_directory=True)


def _workspace_copy(workspace, repository, target, links):
    """Copy the task repository's listed files to the same relative place under target; link dependency folders."""
    from ..inspection import safe_git_bytes
    prefix = Path(repository).relative_to(workspace)
    listed = safe_git_bytes(repository, 'ls-files', '--cached', '--others', '--exclude-standard', '-z')
    for name in sorted({item for item in listed.decode('utf-8').split('\0') if item}):
        source = Path(repository) / name
        if source.is_file() and not source.is_symlink():
            destination = Path(target) / prefix / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
    for relative in links:
        source = Path(repository) / relative
        destination = Path(target) / prefix / relative
        if source.is_dir() and not destination.exists():
            _link(source, destination)


def _run_checks(folder, specs, logs):
    from ..core import execute
    results = []
    for spec in specs:
        result = execute(spec['argv'], folder, logs / (spec['id'] + '.log'),
                         spec.get('timeout', DEFAULT_CHECK_TIMEOUT_SECONDS))
        results.append({'id': spec['id'], 'exit_code': result['exit_code'], 'error': result['error']})
    return results


def groups(hunks, entries):
    """(groups by ledger chain root, skipped hunks). Tests, formatting and unrecorded hunks are not ablated."""
    from ..ci_check import TEST_PATH
    from .justification import chain_root
    grouped, skipped = {}, []
    for hunk in hunks:
        if hunk['id'] not in entries:
            skipped.append({'hunk': hunk['id'], 'reason': 'no ledger entry (blocked by the ledger gate)'})
        elif TEST_PATH.search(hunk['path']):
            skipped.append({'hunk': hunk['id'], 'reason': 'test code: the acceptance checks themselves stay in place'})
        elif hunk.get('formatting_only'):
            skipped.append({'hunk': hunk['id'], 'reason': 'formatting only; follows the hunks it formats'})
        elif hunk.get('opaque'):
            skipped.append({'hunk': hunk['id'], 'reason': 'binary or unreadable file; judged by the ledger and blind pass'})
        else:
            grouped.setdefault(chain_root(entries, hunk['id']), []).append(hunk)
    return grouped, skipped


def identity(fingerprint, specs, hunks, entries):
    """What a recorded ablation is bound to: source, check commands, hunks and ledger."""
    return {'fingerprint': fingerprint, 'checks_sha256': hash_value([spec for spec in specs if spec.get('kind') in ACCEPTANCE_KINDS]),
            'hunks_sha256': hash_value([hunk['id'] for hunk in hunks]), 'ledger_sha256': hash_value(entries)}


def ablate(store, task_id, contract, specs, hunks, files, fingerprint):
    """Run and record the ablation for the current diff. files: {path: (before, after)}."""
    from .justification import current_entries, task_repository
    from .hunks import load_patterns
    entries = current_entries(store, task_id, hunks)
    try:
        repository = task_repository(store, contract)
        links = load_patterns(store.repo)['ablation_links']
        record = run(store.repo, repository, specs, hunks, files, entries, links)
    except (ValueError, OSError, UnicodeError, subprocess.SubprocessError) as error:
        record = {'version': 1, 'status': 'COPY_FAILED', 'error': str(error)[:500], 'groups': [], 'skipped': []}
    record.update(identity(fingerprint, specs, hunks, entries), created=now())
    with transaction(store.db) as db:
        old = read_record(db, KIND, task_id)
        write_record(db, KIND, task_id, record, expected_revision=old['revision'])
    return record


def _apply(folder, workspace, files, path, ids, all_ids):
    from .hunks import revert
    before, after = files[path]
    target = folder / path
    if before is None and ids >= all_ids[path]:
        target.unlink(missing_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(revert(path, before, after, ids), encoding='utf-8', newline='')


def _restore(folder, workspace, path):
    source, target = Path(workspace) / path, folder / path
    if source.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    else:
        target.unlink(missing_ok=True)


def run(workspace, repository, specs, hunks, files, entries, links=()):
    """The ablation record: each ledger chain, and each non-root member alone, reverted in a disposable copy."""
    acceptance = [spec for spec in specs if spec.get('kind') in ACCEPTANCE_KINDS and spec.get('argv')]
    grouped, skipped = groups(hunks, entries)
    all_ids = {}
    for hunk in hunks:
        all_ids.setdefault(hunk['path'], set()).add(hunk['id'])
    record = {'version': 1, 'checks': [spec['id'] for spec in acceptance], 'groups': [], 'skipped': skipped}
    if not acceptance:
        record['status'] = 'NO_ACCEPTANCE_CHECKS'
        record['groups'] = [{'root': root, 'hunks': sorted(h['id'] for h in members), 'status': 'NOT_ABLATED'}
                            for root, members in sorted(grouped.items())]
        return record
    with tempfile.TemporaryDirectory(prefix='ase-ablation-') as temporary:
        folder, logs = Path(temporary) / 'workspace', Path(temporary) / 'logs'
        folder.mkdir()
        _workspace_copy(workspace, repository, folder, links)
        record['unablated'] = _run_checks(folder, acceptance, logs)
        if any(row['exit_code'] != 0 for row in record['unablated']):
            # The copy cannot run the checks (missing inputs, git, services): nothing is ablated, and each
            # chain needs a recorded coverage_gap, as when no automated check exists.
            record['status'] = 'CHECKS_FAIL_WITHOUT_ABLATION'
            record['groups'] = [{'root': root, 'hunks': sorted(h['id'] for h in members), 'status': 'NOT_ABLATED'}
                                for root, members in sorted(grouped.items())]
            return record
        record['status'] = 'COMPLETE'
        trials = []
        for root, members in sorted(grouped.items()):
            trials.append((root, root, members))
            if len(members) > 1:
                # Each member alone, the root included: a needed hunk cannot carry an unneeded one through its chain.
                trials.extend((root, hunk['id'], [hunk]) for hunk in members)
        for root, label, members in trials:
            by_path = {}
            for hunk in members:
                by_path.setdefault(hunk['path'], set()).add(hunk['id'])
            for path, ids in by_path.items():
                _apply(folder, workspace, files, path, ids, all_ids)
            results = _run_checks(folder, acceptance, logs)
            for path in by_path:
                _restore(folder, workspace, path)
            needed = any(row['exit_code'] != 0 for row in results)
            record['groups'].append({'root': root, 'reverted': label, 'hunks': sorted(h['id'] for h in members),
                                     'status': 'NECESSARY' if needed else 'UNNECESSARY', 'checks': results})
    return record


def ablation_gate(store, task_id, fingerprint, specs, hunks, entries):
    """(blocked reasons, coverage gaps) for the current source, checks, diff and ledger."""
    record = read_record(store.db, KIND, task_id)['payload']
    if not record or any(record.get(name) != value for name, value in identity(fingerprint, specs, hunks, entries).items()):
        return ['Hunk ablation: missing or stale for the current source, checks and ledger; run `ase task ablate '
                + task_id + '`'], []
    if record['status'] == 'COPY_FAILED':
        return ['Hunk ablation: the workspace copy failed: ' + record.get('error', '')], []
    blocked, gaps = [], []
    if record['status'] == 'CHECKS_FAIL_WITHOUT_ABLATION' and any(
            not (entries.get(group['root']) or {}).get('coverage_gap') for group in record['groups']):
        blocked.append('Hunk ablation: acceptance checks fail on the unablated copy (missing ignored dependencies? '
                       'set change_justification.ablation_links); fix that, or record coverage_gap on each chain')
    for group in record['groups']:
        key = group.get('reverted', group['root'])
        if group['status'] == 'NECESSARY':
            continue
        # A member reverted alone answers for itself; it never borrows its root's gap.
        gap = (entries.get(key) or {}).get('coverage_gap')
        if gap:
            gaps.append({'reverted': key, 'hunks': group['hunks'], 'coverage_gap': gap})
        elif group['status'] == 'NOT_ABLATED':
            if record['status'] == 'NO_ACCEPTANCE_CHECKS':
                blocked.append('Hunk ablation: no automated acceptance check (kind test) exists; record coverage_gap on '
                               + key + ' naming the requirement that stays unchecked')
        else:
            blocked.append('Hunk ablation: ' + ', '.join(group['hunks']) + ' is not needed by any acceptance check: '
                           'remove it, or record coverage_gap naming the uncovered requirement')
    return blocked, gaps
