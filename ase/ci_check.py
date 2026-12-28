"""Deterministic merge checks for a trusted CI runner; no local task state or model judgment.

Rules come from the base revision, so a branch cannot loosen them by editing them in the same
change. Exit status is the only enforcement; it binds only when server-side branch protection
requires this job. Findings are FAIL (blocks), REVIEW (blocks unless an owner override flag is
passed by the protected workflow) or INFO (reported only).
"""
import fnmatch
import os
import re
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from .core import KEY_FILE, PROTECTED, PROJECT_PROTECTED_FILE, SECRET, parse_protected_paths, redact

DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_FILES = 60
TEST_PATH = re.compile(r'(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+\.py$|_test\.(py|go)$|\.(test|spec)\.[jt]sx?$|Tests?\.cs$|Test\.java$')
SKIP_MARKER = re.compile(
    r'@unittest\.skip|unittest\.skip(If|Unless)?\(|pytest\.mark\.(skip|xfail)|pytest\.skip\(|@Ignore\b|\[Ignore\b|'
    r'@Disabled\b|\.skipTest\(|\b(it|test|describe)\.(skip|todo)\(|\bx(it|describe|test)\(|\bt\.Skip(Now|f)?\(|Skip\s*=\s*"')
ASSERTION = re.compile(r'\bassert|\bexpect\(|\bAssert\.|\bshould\b|\bt\.(Error|Fatal|Fail)')
MANIFESTS = re.compile(r'(^|/)(requirements[^/]*\.txt|pyproject\.toml|setup\.cfg|Pipfile|package\.json|go\.mod|Cargo\.toml|'
                       r'pom\.xml|build\.gradle(\.kts)?|[^/]+\.csproj|Directory\.Packages\.props|Gemfile|composer\.json)$')
KEY_START = re.compile(r'(?i)sk-|gh[pousr]_')
PRIVATE_KEY = re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----(\s*$|(\\r)?\\n([A-Za-z0-9+/]{16}|["\'`]\s*\+?\s*$))')
KEY_TEXT = re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----.*|(?=[a-z0-9+/]{0,39}[A-Z])(?=[A-Za-z+/]{0,39}\d)[A-Za-z0-9+/]{40,}=*')


def _hidden(text):
    return redact(KEY_TEXT.sub('[REDACTED]', text))


def _git(repo, *args, output=subprocess.PIPE, **environment):
    done = subprocess.run(['git', '-C', str(repo), *args], stdout=output, stderr=subprocess.PIPE, timeout=120,
                          env={**os.environ, **environment})
    if done.returncode != 0:
        raise ValueError('git ' + ' '.join(args[:2]) + ' failed: ' + done.stderr.decode('utf-8', 'replace').strip()[:400])
    return (done.stdout or b'').decode('utf-8', 'replace')


@lru_cache
def _empty_tree(repo):
    return _git(repo, 'hash-object', '-t', 'tree', '/dev/null').strip()


def _log(repo, base, head, *options, output=subprocess.PIPE):
    return _git(repo, '-c', 'core.quotePath=false', 'log', '--cc', '--find-renames', *options, base + '..' + head,
                output=output, GIT_ATTR_SOURCE=_empty_tree(repo))


def _diff(repo, base, head, *options, paths=()):
    return _git(repo, 'diff', *options, '--no-color', '--no-ext-diff', '--no-textconv', base + '...' + head, '--', *paths,
                GIT_ATTR_SOURCE=base)


def _base_file(repo, base, path):
    done = subprocess.run(['git', '-C', str(repo), 'show', base + ':' + path], capture_output=True, timeout=60)
    return done.stdout.decode('utf-8-sig', 'replace') if done.returncode == 0 else None


def _diff_files(repo, base, head):
    rows = []
    for line in _diff(repo, base, head, '--numstat', '--no-renames', '-z').split('\0'):
        parts = line.split('\t', 2)
        if len(parts) == 3:
            added, removed, path = parts
            rows.append({'path': path, 'added': int(added) if added.isdigit() else 0,
                         'removed': int(removed) if removed.isdigit() else 0, 'binary': added == '-'})
    status = _diff(repo, base, head, '--name-status', '--no-renames', '-z').split('\0')
    states = {status[i + 1]: status[i] for i in range(0, len(status) - 1, 2) if status[i]}
    for row in rows:
        row['status'] = states.get(row['path'], 'M')[:1]
    return rows


def _renamed_from(repo, base, head):
    """{old path: new path} for renames, so a moved test is not reported as deleted."""
    parts = _diff(repo, base, head, '--name-status', '--find-renames', '-z').split('\0')
    renames, i = {}, 0
    while i < len(parts) - 1:
        status = parts[i]
        if status.startswith(('R', 'C')) and i + 2 < len(parts):
            renames[parts[i + 1]] = parts[i + 2]
            i += 3
        else:
            i += 2
    return renames


def _added_removed(repo, base, head, path, source=None):
    """Changed lines of one file; for a move, relative to its source so carried lines are not 'added'."""
    added, removed = [], []
    paths = [source, path] if source else [path]
    for line in _diff(repo, base, head, '--unified=0', '--find-renames', paths=paths).splitlines():
        if line.startswith('+') and not line.startswith('+++'):
            added.append(line[1:])
        elif line.startswith('-') and not line.startswith('---'):
            removed.append(line[1:])
    return added, removed


def _holds_key(line):
    values = [SECRET.match(line, start.start()) for start in KEY_START.finditer(line)]
    runs = [run for value in values if value for run in re.findall(r'[A-Za-z0-9]{16,}', value[0])]
    return any(len(set(run)) > 9 for run in runs)


def weaker(added, removed):
    lost = sum(bool(ASSERTION.search(line)) for line in removed) - sum(bool(ASSERTION.search(line)) for line in added)
    return any(SKIP_MARKER.search(line) for line in added), lost > 0


def _keys(repo, base, head):
    keys, blocks, commit, path, added = set(), set(), '', '', ''
    with tempfile.TemporaryFile() as log:
        _log(repo, base, head, '--patch', '--text', '--unified=0', '--no-color', '--no-ext-diff', '--no-textconv',
             '--dst-prefix=b/', '--format=commit %h', output=log)
        log.seek(0)
        for line in log:
            line = line.decode('utf-8', 'replace').rstrip('\n')
            if line.startswith('commit '):
                commit = line[7:]
            elif line.startswith('diff '):
                added = ''
            elif line.startswith('@@'):
                added = '+' * (len(line) - len(line.lstrip('@')) - 1)
            elif not added:
                path = line[6:].rstrip() if line.startswith('+++ ') else path
            elif line.startswith(added):
                place, line = path + ' (commit ' + commit + ')', line[len(added):]
                if _holds_key(line):
                    keys.add(place)
                if PRIVATE_KEY.search(line):
                    blocks.add(place)
    return keys, blocks


def comment_patterns(repo, base):
    from .review.hunks import PROJECT_CONFIG_FILE, load_patterns, patterns_from
    tracked = _base_file(repo, base, PROJECT_CONFIG_FILE)
    if tracked is not None:
        return patterns_from(tracked)
    listed = subprocess.run(['git', '-C', str(repo), 'ls-files', '--error-unmatch', PROJECT_CONFIG_FILE],
                            capture_output=True, timeout=60).returncode == 0
    if listed:
        return patterns_from('')
    from .hook_status import workspace_above
    from .repositories import declared_repositories
    workspace = None if (Path(repo) / PROJECT_CONFIG_FILE).is_file() else workspace_above(repo)
    cloned = workspace and Path(repo).resolve() in {workspace / name for name in declared_repositories(workspace)}
    return load_patterns(workspace if cloned else repo)


def _blob(repo, revision, path):
    done = subprocess.run(['git', '-C', str(repo), 'show', revision + ':' + path], capture_output=True, timeout=60)
    if done.returncode != 0:
        return None
    return _text(done.stdout)


def _text(data):
    if b'\0' in data:
        raise ValueError('binary content')
    return data.decode('utf-8-sig')


def _tip(repo):
    born = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--verify', '--quiet', 'HEAD'], capture_output=True, timeout=60)
    return 'HEAD' if born.returncode == 0 else _empty_tree(repo)


def _names(repo, *args):
    return [path for path in _git(repo, *args).split('\0') if path]


def comment_violations(repo, merge_base, stages, patterns, head='HEAD'):
    from .review import comments
    tip = _tip(repo)
    stage_paths = {'commit': lambda: _names(repo, 'diff', '--name-only', '--no-renames', '-z', merge_base, head),
                   'index': lambda: _names(repo, 'diff', '--cached', '--name-only', '--no-renames', '-z', tip),
                   'worktree': lambda: _names(repo, 'diff', '--name-only', '--no-renames', '-z'),
                   'untracked': lambda: _names(repo, 'ls-files', '--others', '--exclude-standard', '-z')}
    branch_paths = {'index': lambda: _names(repo, 'diff', '--name-only', '--no-renames', '-z', merge_base, tip),
                    'worktree': lambda: _names(repo, 'diff', '--cached', '--name-only', '--no-renames', '-z', merge_base),
                    'untracked': lambda: _names(repo, 'diff', '--name-only', '--no-renames', '-z', merge_base)}
    sides = {'commit': (merge_base, head), 'index': (tip, ''), 'worktree': ('', None), 'untracked': (None, None)}

    def read(revision, path):
        if revision is not None:
            return _blob(repo, revision, path)
        target = Path(repo) / path
        return _text(target.read_bytes()) if target.is_file() else None

    def code(path):
        return '.' not in path.rsplit('/', 1)[-1] or comments.language(path) is not None or comments.unparsed(path)

    def branch(stage, files):
        def load():
            listed, context, unread = {path for path, _, _ in files}, [], set()
            for path in branch_paths[stage]():
                if code(path) and path not in listed:
                    try:
                        text = read(sides[stage][1], path)
                    except (ValueError, OSError):
                        unread.add(path)
                        text = None
                    context.append((path, text, text))
            origins = {}
            for path, _, _ in [*files, *context]:
                try:
                    origins[path] = _blob(repo, merge_base, path)
                except (ValueError, OSError):
                    pass
            return context, {path: text for path, text in origins.items() if path not in unread}
        return load

    violations, limits = [], []
    for stage in stages:
        files = []
        old, new = sides[stage]
        changed = [path for path in stage_paths[stage]() if code(path)]
        for path in changed:
            try:
                before = None if old is None else read(old, path)
                after = read(new, path)
            except (ValueError, OSError):
                if comments.language(path) is not None or comments.unparsed(path):
                    limits.append(path + ' (' + stage + '): comments not checked (not readable as text)')
                continue
            files.append((path, before, after))
        found, missing = comments.added(files, patterns, None if stage == 'commit' else branch(stage, files))
        violations += [{**row, 'text': _hidden(row['text']), 'stage': stage} for row in found]
        limits += [row + ' (' + stage + ')' for row in missing]
    return violations, limits


def comment_finding(violations, limits):
    from .review.comments import RULE, describe
    findings = []
    if violations:
        findings.append({'level': 'FAIL', 'check': RULE, 'paths': sorted({row['path'] for row in violations}),
                         'message': 'New code comments; remove each one (no override: the owner allows no new comment '
                                    'in code, and only the project rules exempt one):',
                         'violations': [{**row, 'where': describe(row)} for row in violations]})
    if limits:
        findings.append({'level': 'INFO', 'check': RULE + '_not_checked', 'paths': sorted(limits),
                         'message': 'No-new-comments was NOT checked in these files; read them yourself.'})
    return findings


def repeated_code(repo, merge_base, head, patterns):
    from .inspection import safe_blobs
    from .review.complexity import count, cut
    from .review.existing_code import existing_code, searched
    from .review.hunks import file_hunks
    from .review.tracing import MAX_FILE_BYTES

    def texts(revision, paths):
        found = {}
        for path, data in safe_blobs(repo, revision, filter(searched, paths), MAX_FILE_BYTES)[0].items():
            try:
                found[path] = _text(data)
            except ValueError:
                continue
        return found

    changed = _names(repo, 'diff', '--name-only', '--no-renames', '-z', merge_base, head)
    before, after = texts(merge_base, changed), texts(head, changed)
    hunks = [hunk for path in changed for hunk in file_hunks(path, before.get(path), after.get(path))]
    things, totals = count(hunks, patterns)
    if not hunks:
        return []
    after = texts(head, _names(repo, 'ls-tree', '-r', '-z', '--name-only', '--full-tree', head))
    paths = {hunk['id']: hunk['path'] for hunk in hunks}
    findings = []
    repeated = [paths[thing['hunk']] + ': ' + _hidden(thing['line']) + ' repeats ' + hit['at'] + ' '
                + _hidden(hit['excerpt'][0].partition(': ')[2])
                for thing in existing_code(things, hunks, after, patterns) for hit in thing.get('hits', [])]
    if repeated:
        findings.append({'level': 'INFO', 'check': 'repeated_code', 'paths': repeated,
                         'message': 'New code repeats existing code; reuse it or say why it does not fit.'})
    if cut(things, totals):
        findings.append({'level': 'INFO', 'check': 'repeated_code_not_checked', 'paths': [], 'message': cut(things, totals)})
    return findings


def run(repo, base, head='HEAD', *, max_lines=DEFAULT_MAX_LINES, max_files=DEFAULT_MAX_FILES,
        allow_protected=False, allow_large=False, allow_test_removal=False, allow_test_skip=False):
    from .review.comments import rules_version
    repo = Path(repo) / _git(repo, 'rev-parse', '--show-cdup').strip()
    _git(repo, 'rev-parse', '--verify', base + '^{commit}')
    merge_base = _git(repo, 'merge-base', base, head).strip()
    findings, rules, patterns = [], None, None
    try:
        patterns = comment_patterns(repo, base)
        rules = rules_version(patterns)
        findings += comment_finding(*comment_violations(repo, merge_base, ('commit',), patterns, head))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        findings.append({'level': 'FAIL', 'check': 'no_new_comments', 'paths': [],
                         'message': 'The no-new-comments check could not run: ' + str(error)[:400]})
    files, lines, dependencies = 0, 0, []
    try:
        files, lines, dependencies = _checks(
            repo, base, head, findings, max_lines=max_lines, max_files=max_files, allow_protected=allow_protected,
            allow_large=allow_large, allow_test_removal=allow_test_removal, allow_test_skip=allow_test_skip)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        findings.append({'level': 'FAIL', 'check': 'ci_check', 'paths': [],
                         'message': 'The other merge checks could not run: ' + str(error)[:400]})
    try:
        commit = _git(repo, 'rev-parse', head + '^{commit}').strip()
        findings += repeated_code(repo, merge_base, commit, patterns) if patterns else []
    except Exception as error:
        findings.append({'level': 'INFO', 'check': 'repeated_code_not_checked', 'paths': [],
                         'message': 'The search for existing code this change repeats could not run: ' + str(error)[:400]})
    status = ('FAIL' if any(f['level'] in {'FAIL', 'REVIEW'} for f in findings) else 'PASS')
    return {'status': status, 'base': base, 'head': head, 'files': files, 'lines': lines,
            'findings': findings, 'dependency_lines': dependencies[:200],
            'checked': {'base': _git(repo, 'rev-parse', base + '^{commit}').strip(), 'merge_base': merge_base,
                        'head': _git(repo, 'rev-parse', head + '^{commit}').strip(), 'rules': rules},
            'enforcement': 'Binding only when server-side branch protection requires this CI job.'}


def _checks(repo, base, head, findings, *, max_lines, max_files, allow_protected, allow_large, allow_test_removal,
            allow_test_skip):
    files = _diff_files(repo, base, head)

    def add(level, check, message, paths=()):
        findings.append({'level': level, 'check': check, 'message': message, 'paths': sorted(paths)})

    lines = sum(row['added'] + row['removed'] for row in files)
    if lines > max_lines or len(files) > max_files:
        add('INFO' if allow_large else 'REVIEW', 'diff_budget',
            f'Change touches {len(files)} files / {lines} lines; budget {max_files} files / {max_lines} lines. '
            'Split it or have the owner approve the size.')

    base_rules = _base_file(repo, base, PROJECT_PROTECTED_FILE)
    patterns = [*PROTECTED, *(parse_protected_paths(base_rules) if base_rules is not None else [])]
    protected = [row['path'] for row in files if any(fnmatch.fnmatchcase(row['path'], p) for p in patterns)]
    if protected:
        add('INFO' if allow_protected else 'REVIEW', 'protected_paths',
            'Protected paths (rules read from the base revision) changed; owner review required.', protected)

    keys, blocks = _keys(repo, base, head)
    if keys:
        add('FAIL', 'keys', 'Added lines hold a key. Take it out of these commits (a later commit still publishes it) and have it '
            'replaced where it was issued; let a test build its invented key from two parts.', keys)
    key_files = {path for path in _log(repo, base, head, '--diff-filter=A', '--name-only', '--format=', '-z').split('\0')
                 if KEY_FILE.search(path)} | blocks
    if key_files:
        add('INFO' if allow_protected else 'REVIEW', 'key_files',
            'Private-key blocks, or new files of a kind that holds keys or passwords; take them out of the commits, or ask the '
            'owner to allow them (--allow-protected).', key_files)

    tests = [row for row in files if TEST_PATH.search(row['path'])]
    renamed = _renamed_from(repo, base, head) if any(row['status'] == 'D' for row in tests) else {}
    renamed = {old: new for old, new in renamed.items() if TEST_PATH.search(old) and TEST_PATH.search(new)}
    sources = {new: old for old, new in renamed.items()}
    deleted = [row['path'] for row in tests if row['status'] == 'D' and row['path'] not in renamed]
    if deleted:
        add('INFO' if allow_test_removal else 'REVIEW', 'test_deleted',
            'Test files were deleted (moves are not counted); owner review required.', deleted)
    skipped, weakened = [], []
    for row in tests:
        if row['status'] == 'D' or row['binary']:
            continue
        added, removed = _added_removed(repo, base, head, row['path'], sources.get(row['path']))
        for paths, found in zip((skipped, weakened), weaker(added, removed)):
            if found:
                paths.append(row['path'])
    if skipped:
        add('INFO' if allow_test_skip else 'REVIEW', 'test_skip_added',
            'Skip/xfail/ignore markers were added to tests; owner review required (a conditional skip may be legitimate).', skipped)
    if weakened:
        add('INFO' if allow_test_removal else 'REVIEW', 'assertions_removed',
            'More assertions were removed than added in these test files; owner review required.', weakened)
    source_changed = [row['path'] for row in files if not TEST_PATH.search(row['path']) and not row['path'].endswith('.md')]
    if source_changed and not tests:
        add('INFO', 'no_test_changes', 'Source changed without any test change; confirm existing tests cover it.')

    dependencies = []
    for row in files:
        if MANIFESTS.search(row['path']) and row['status'] != 'D':
            added, _ = _added_removed(repo, base, head, row['path'])
            dependencies.extend({'manifest': row['path'], 'line': _hidden(line.strip())} for line in added if line.strip())
    if dependencies:
        add('INFO', 'dependency_manifest_changes', 'Dependency manifests changed; verify each new package exists and is maintained.',
            {row['manifest'] for row in dependencies})

    return len(files), lines, dependencies


def summary_text(result):
    out = [f"ase ci-check: {result['status']} ({result['files']} files, {result['lines']} lines vs {result['base']})"]
    for finding in result['findings']:
        out.append(f"- {finding['level']} {finding['check']}: {finding['message']}")
        if finding.get('violations'):
            out.extend('    ' + row['where'] + ' [' + row['stage'] + ']' for row in finding['violations'][:50])
        else:
            out.extend('    ' + path for path in finding['paths'][:20])
    return '\n'.join(out)

