"""PreToolUse guard for shell commands (Claude Code `Bash`, Copilot `bash`/`powershell`): a local accident barrier, not a security boundary.

Denies pushes to the default branch, force pushes, --no-verify, `gh pr merge` and disabling
branch protection, and takes no PR out of Draft (`gh pr ready`, a non-draft `gh pr create`, `az repos pr`)
while `ase task open-items` lists open items. With --ci-base REF it also runs `ase ci-check` before `git push` and
`gh pr create`: FAIL findings deny, owner-review findings are reported. An agent with shell access
can still bypass any local hook; server-side branch protection is the real enforcement.
"""
import argparse
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys

PROTECTED_BRANCHES = {'main', 'master'}
POWERSHELL_EXECUTABLES = {'pwsh', 'powershell'}
POWERSHELL_ESCAPE = '`'
COPILOT_POWERSHELL_TOOL = 'powershell'
COPILOT_SHELL_TOOLS = {'bash', COPILOT_POWERSHELL_TOOL}
DRAFT_FALSE_VALUES = {'false', 'no', 'off', '0'}
READINESS_TIMEOUT_SECONDS = 180
READINESS_SUMMARY_LINES = 40
WRITE_TOOLS = {'Write', 'Edit', 'MultiEdit', 'NotebookEdit'}
WRAPPERS = {'env', 'time', 'command', 'nohup', 'nice', 'exec'}
MOVE_SOURCES = 20
COMMIT_VALUES = {'-m', '--message', '-F', '--file', '-C', '--reuse-message', '-c', '--reedit-message', '--author',
                 '--date', '-t', '--template', '--fixup', '--squash', '--cleanup', '--trailer', '--pathspec-from-file'}


def _emit(decision):
    kind, message = decision
    if kind == 'deny':
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                                                 'permissionDecision': 'deny', 'permissionDecisionReason': message}}))
    else:
        # Owner-review items are reported, not blocked: the owner decides them on the PR.
        print(json.dumps({'systemMessage': message}))
    return 0


def _emit_copilot(decision):
    kind, message = decision
    if kind == 'deny':
        print(json.dumps({'permissionDecision': 'deny', 'permissionDecisionReason': message}))
    else:
        print(json.dumps({'type': 'progress', 'message': message}))
    return 0


def _split(command, powershell=False):
    """Split on && || ; | newline and at $( or ` outside single quotes and escapes, as the shell would.

    Quoted text such as a PR body mentioning `git push --force` stays inside its word; a real
    command substitution inside double quotes still starts a command. PowerShell escapes with a
    backtick, so there a backtick never substitutes and a backslash is plain text.
    """
    escape = POWERSHELL_ESCAPE if powershell else '\\'
    parts, current, quote, i = [], [], None, 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            current.append(ch)
            quote = None if ch == "'" else quote
        elif ch == escape:
            width = 3 if powershell and command.startswith('\r\n', i + 1) else 2
            current.append(command[i:i + width])
            i += width - 1
        elif ch in '"\'' and quote is None:
            quote = ch
            current.append(ch)
        elif ch == '"' and quote == '"':
            quote = None
            current.append(ch)
        elif ch == '`' or command.startswith('$(', i):
            parts.append(''.join(current))
            current = []
            i += 1 if ch == '$' else 0
        elif quote is None and ch in ';|&\n':
            parts.append(''.join(current))
            current = []
            i += 1 if command.startswith(('&&', '||'), i) else 0  # a lone & (background) also separates
        else:
            current.append(ch)
        i += 1
    parts.append(''.join(current))
    return parts


def _segments(command, powershell=False):
    """Shell-like segments so `cd x && git push` and `$(git push ...)` are still seen."""
    for part in _split(command, powershell):
        lexer = shlex.shlex(part, posix=True)
        lexer.whitespace_split, lexer.commenters = True, ''
        if powershell:
            lexer.escape = POWERSHELL_ESCAPE
        try:
            words = list(lexer)
        except ValueError:
            words = part.split()
        # Words may keep quote or subshell residue from the fallback split; strip it.
        words = [w.lstrip('$').strip('()"\'`' + ('\r\n\t ' if powershell else '')) for w in words]
        words = [w for w in words if w]
        if words:
            yield words


def _current_branch(cwd):
    done = subprocess.run(['git', 'symbolic-ref', '--quiet', '--short', 'HEAD'], cwd=cwd, capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ''


def _git_words(words):
    """Drop git's global options (`-C dir`, `-c k=v`, `--git-dir=x`, `--no-pager`) before the verb."""
    i = 1
    while i < len(words) and words[i].startswith('-'):
        i += 2 if words[i] in {'-C', '-c', '--git-dir', '--work-tree', '--namespace'} else 1
    return ['git', *words[i:]]


def _gh_draft(rest):
    for word in rest:
        name, separator, value = word.partition('=')
        if name in {'-d', '--draft'}:
            return value.lower() not in DRAFT_FALSE_VALUES if separator else True
    return False


def _az_draft(rest):
    for index, word in enumerate(rest):
        name, separator, value = word.partition('=')
        if name == '--draft':
            if not separator:
                following = rest[index + 1] if index + 1 < len(rest) else ''
                value = following if following and not following.startswith('-') else 'true'
            return value.lower() not in DRAFT_FALSE_VALUES
    return None


def _leaves_draft(tool, verb, rest):
    if tool == 'gh' and verb == 'pr' and rest[:1] == ['ready']:
        return '--undo' not in rest
    if tool == 'gh' and verb == 'pr' and rest[:1] == ['create']:
        return not _gh_draft(rest)
    if tool == 'gh' and verb == 'api':
        return any('markPullRequestReadyForReview' in word for word in rest)
    if tool == 'az' and verb == 'repos' and rest[:1] == ['pr'] and rest[1:2] in (['create'], ['update']):
        draft = _az_draft(rest[2:])
        return draft is not True if rest[1] == 'create' else draft is False
    return False


def _project_root(cwd):
    root = os.environ.get('CLAUDE_PROJECT_DIR')
    if root:
        return root
    done = subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=cwd, capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else cwd


def _readiness(cwd, framework):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
    if framework:
        env['PYTHONPATH'] = framework + os.pathsep + env.get('PYTHONPATH', '')
    try:
        done = subprocess.run([sys.executable, '-m', 'ase', '--repo', _project_root(cwd), 'task', 'open-items'],
                              cwd=cwd, capture_output=True, env=env, timeout=READINESS_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as error:
        return 'deny', ('ase task open-items did not finish (' + type(error).__name__ + '); a PR leaves Draft only '
                        'when the managed task is done.')
    try:
        result = json.loads(done.stdout.decode('utf-8'))
    except ValueError:
        result = {}
    status = result.get('status') if isinstance(result, dict) else None
    if status == 'READY':
        return None
    if status != 'NOT_READY':
        return 'deny', ('ase task open-items could not check the managed task, so the PR stays in Draft: '
                        + (done.stdout + done.stderr).decode('utf-8', 'replace')[-1500:])
    return 'deny', ('The PR stays in Draft until the managed task is done (`ase task open-items`):\n'
                    + '\n'.join(result.get('summary', [])[:READINESS_SUMMARY_LINES]))


def check(command, cwd, ci_base=None, framework=None, depth=0, powershell=False, comments=False, before=False,
          folder=None, base=None):
    """Return ('deny'|'warn', message) or None."""
    place, warning, base = folder or cwd, None, ci_base if base is None else base
    for words in _segments(command, powershell):
        while words and re.fullmatch(r'\w+=.*', words[0]):
            words = words[1:]
        if words[:1] in (['cd'], ['pushd']) and len(words) == 2:
            place = os.path.join(place, words[1])
            continue
        inner = _unwrapped(words)
        if inner and framework and comments and _commits(inner):
            if before:
                return 'deny', ('Run git commit as its own command (after cd if needed), not after other commands in '
                                'the same line: the comment check reads what is staged before the line runs.')
            decision = _commit(_git_folder(place, inner), _git_words(inner)[2:], framework, base)
            if decision and decision[0] == 'deny':
                return decision
            warning = warning or decision
        earlier, before = before, before or bool(words)
        if len(words) >= 3 and words[0] in {'bash', 'sh', 'zsh', *POWERSHELL_EXECUTABLES} and words[1] in {'-c', '-lc', '-Command'} and depth < 3:
            nested_command = ' '.join(words[2:])
            nested = check(nested_command, cwd, ci_base, framework, depth + 1, powershell and words[0] in POWERSHELL_EXECUTABLES,
                           comments, earlier, place, base)
            if not nested and not powershell and words[0] in POWERSHELL_EXECUTABLES:
                nested = check(nested_command, cwd, None, framework, depth + 1, True, comments, earlier, place, base)
            if nested and nested[0] == 'deny':
                return nested
            warning = warning or nested
            continue
        if words[:1] == ['git']:
            words = _git_words(words)
        if len(words) < 2:
            continue
        tool, verb, rest = words[0], words[1], words[2:]
        if tool == 'git' and '--no-verify' in words:
            return 'deny', 'Hooks may not be bypassed with --no-verify.'
        if tool == 'git' and verb == 'push':
            if any(w in {'-f', '--force', '--force-with-lease', '--mirror', '--delete', '-d'} or w.startswith('+')
                   or w.startswith('--force') for w in rest):
                return 'deny', 'Force/mirror/delete pushes need the owner; ask first.'
            if '--all' in rest or '--branches' in rest:
                return 'deny', 'Pushing all branches includes the default branch; push the feature branch by name.'
            positional = [w for w in rest if not w.startswith('-')]
            refs = {w.split(':')[-1].removeprefix('refs/heads/') for w in positional[1:]}
            if not refs or 'HEAD' in refs:
                refs.add(_current_branch(cwd))
            if refs & PROTECTED_BRANCHES:
                return 'deny', 'Pushing to the default branch needs explicit owner approval.'
            if ci_base:
                return _ci(cwd, ci_base, framework)
        if _leaves_draft(tool, verb, rest):
            readiness = _readiness(cwd, framework)
            if readiness:
                return readiness
        if tool == 'gh' and verb == 'pr' and rest[:1] == ['merge']:
            return 'deny', 'Merging a PR needs explicit owner approval.'
        if tool == 'gh' and verb == 'pr' and rest[:1] == ['create'] and ci_base:
            return _ci(cwd, ci_base, framework)
        if (tool == 'gh' and verb == 'api' and any('protection' in w or 'rulesets' in w for w in rest)
                and any(w in {'-X', '--method'} for w in rest)):
            return 'deny', 'Changing branch protection is an owner action.'
    return warning


def _ci(cwd, base, framework):
    """Deny on FAIL findings and on a check that cannot run or evaluate; report owner-review items."""
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}  # child JSON must be UTF-8
    if framework:
        env['PYTHONPATH'] = framework + os.pathsep + env.get('PYTHONPATH', '')
    try:
        done = subprocess.run([sys.executable, '-m', 'ase', '--repo', cwd, 'ci-check', '--base', base],
                              cwd=cwd, capture_output=True, env=env, timeout=180)
    except (OSError, subprocess.SubprocessError) as error:
        return 'deny', 'ase ci-check did not finish (' + type(error).__name__ + '); fix the check setup or ask the owner.'
    try:
        result = json.loads(done.stdout.decode('utf-8'))
    except ValueError:
        result = {}
    findings = result.get('findings') if isinstance(result, dict) else None
    if not isinstance(findings, list):
        # An unreadable or BLOCKED result is not a pass: the configured check must run.
        return 'deny', ('ase ci-check could not evaluate this change: '
                        + (done.stdout + done.stderr).decode('utf-8', 'replace')[-1500:])
    summary = '\n'.join(f"- {f['level']} {f['check']}: {f['message']} "
                        + ('; '.join(row['where'] for row in f['violations'][:20]) if f.get('violations')
                           else ', '.join(f['paths'][:10])) for f in findings)
    if any(f['level'] == 'FAIL' for f in findings):
        return 'deny', 'ase ci-check failed; fix these first:\n' + summary
    if any(f['level'] == 'REVIEW' for f in findings):
        return 'warn', 'ase ci-check: owner review needed on the PR:\n' + summary
    return None


def _rules(framework):
    if framework and framework not in sys.path:
        sys.path.insert(0, framework)
    from ase import ci_check
    from ase.review import comments
    return ci_check, comments


def _top(folder):
    done = subprocess.run(['git', '-C', str(folder), 'rev-parse', '--show-toplevel'], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else None


def _since(repo, ci_base):
    if ci_base:
        done = subprocess.run(['git', '-C', repo, 'merge-base', 'HEAD', ci_base], capture_output=True, text=True)
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout.strip()
    return 'HEAD'


def _verdict(comments, violations, limits, action, moving=()):
    if violations:
        return 'deny', ('The owner allows no new comment in code; ' + action + ' would add these. Write it without them '
                        '(project rules exempt tool directives, test layout markers and generated files):\n'
                        + '\n'.join('- ' + comments.describe(row) for row in violations[:30]))
    notes = (['No-new-comments was not checked for: ' + '; '.join(limits[:10])] if limits else []) + (
        ['Another file already has these comments; they may move only with their code, and the gate and finish decide: '
         + '; '.join(comments.describe(row) for row in moving[:10])] if moving else [])
    return ('warn', '\n'.join(notes)) if notes else None


def _unwrapped(words):
    while words and words[0] in WRAPPERS:
        words = words[1:]
        while words and (words[0].startswith('-') or re.fullmatch(r'\w+=.*', words[0])):
            words = words[1:]
    return words


def _commits(words):
    return words[:1] == ['git'] and _git_words(words)[1:2] == ['commit']


def _git_folder(place, words):
    folder, index = place, 1
    while index < len(words) - 1 and words[index].startswith('-'):
        if words[index] == '-C':
            folder = os.path.join(folder, words[index + 1])
        index += 2 if words[index] in {'-C', '-c', '--git-dir', '--work-tree', '--namespace'} else 1
    return folder


def _norm(path):
    return os.path.normcase(path).replace('\\', '/')


def _commit(folder, rest, framework, ci_base=None):
    try:
        ci_check, comments = _rules(framework)
        repo = _top(folder)
        if repo is None:
            return 'deny', ('Cannot tell which repository this commit runs in, so its comments cannot be checked; run '
                            'git commit from inside the repository.')
        paths, skip, whole = [], False, False
        for word in rest:
            if skip:
                skip = False
            elif word in COMMIT_VALUES:
                skip = True
            elif word in ('-a', '--all'):
                whole = True
            elif word in ('-p', '--patch', '--interactive') or word.startswith(('--pathspec-from-file', ':')):
                whole = True
            elif re.fullmatch(r'-[A-Za-z]+', word):
                letters = re.split('[mFCct]', word[1:], maxsplit=1)
                whole = whole or 'a' in letters[0]
                skip = len(letters) > 1 and not letters[1]
            elif not word.startswith('-'):
                paths.append(word)
        stages = ('index', 'worktree') if whole or paths else ('index',)
        violations, limits = ci_check.comment_violations(repo, _since(repo, ci_base), stages,
                                                         ci_check.comment_patterns(repo, 'HEAD'))
        if paths and not whole:
            chosen = [_norm(os.path.relpath(os.path.join(folder, path), repo)) for path in paths]

            def committed(path):
                path = _norm(path)
                return any(spec == '.' or path == spec or path.startswith(spec.rstrip('/') + '/')
                           or fnmatch.fnmatchcase(path, spec) for spec in chosen)
            violations = [row for row in violations if row['stage'] == 'index' or committed(row['path'])]
    except Exception as error:
        return 'deny', 'The no-new-comments check could not run before this commit (' + type(error).__name__ + ': ' \
            + str(error)[:300] + '); fix the hook setup or ask the owner.'
    return _verdict(comments, violations, limits, 'this commit')


def _proposed(tool, data):
    path = data.get('notebook_path') if tool == 'NotebookEdit' else data.get('file_path')
    if not isinstance(path, str) or not path:
        return None
    try:
        with open(path, 'rb') as stream:
            current = stream.read().decode('utf-8-sig')
    except FileNotFoundError:
        current = None
    if tool == 'Write':
        return path, current, data.get('content') or '', path
    if tool == 'NotebookEdit':
        if data.get('cell_type') == 'markdown' or data.get('edit_mode') == 'delete':
            return None
        notebook = json.loads(current or '{}')
        metadata = notebook.get('metadata') or {}
        kind = ((metadata.get('kernelspec') or {}).get('language') or (metadata.get('language_info') or {}).get('name')
                or 'python').lower()
        cell = next((row for row in notebook.get('cells') or [] if row.get('id') == data.get('cell_id')), None)
        old = None if cell is None or data.get('edit_mode') == 'insert' else ''.join(cell.get('source') or [])
        return path, old, data.get('new_source') or '', path + '.py' if kind == 'python' else None
    text = (current or '').replace('\r\n', '\n')
    for edit in (data.get('edits') or []) if tool == 'MultiEdit' else [data]:
        old, new = edit.get('old_string', ''), edit.get('new_string', '')
        if not old and current is None:
            text = new
        elif not old or old not in text:
            return None
        else:
            text = text.replace(old, new) if edit.get('replace_all') else text.replace(old, new, 1)
    return path, current, text, path


def _moving(repo, comments, relative, text, violations):
    whole = {(row[0], row[5].splitlines()[0][:200]): row[5] for row in comments.comments(relative, text)}
    moving = []
    for violation in violations:
        body = whole.get((violation['line'], violation['text']), violation['text'])
        probe = max((line.strip() for line in body.splitlines()), key=len)
        listed = subprocess.run(['git', '-C', repo, 'grep', '-l', '-F', '-e', probe, 'HEAD', '--'], capture_output=True)
        for name in listed.stdout.decode('utf-8', 'replace').splitlines()[:MOVE_SOURCES]:
            name = name.split(':', 1)[-1]
            shown = subprocess.run(['git', '-C', repo, 'show', 'HEAD:' + name], capture_output=True)
            try:
                rows = comments.comments(name, shown.stdout.decode('utf-8-sig')) if name != relative else []
            except (UnicodeError, comments.Unchecked):
                continue
            if any(row[5].split() == body.split() for row in rows):
                moving.append(violation)
                break
    return moving


def _write(event, framework, ci_base=None):
    tool, data = event.get('tool_name'), event.get('tool_input') or {}
    try:
        ci_check, comments = _rules(framework)
        path = data.get('notebook_path') if tool == 'NotebookEdit' else data.get('file_path')
        name = os.path.basename(path) if isinstance(path, str) else ''
        if tool != 'NotebookEdit' and '.' in name.lstrip('.') and comments.language(path) is None and not comments.unparsed(path):
            return None
        try:
            found = _proposed(tool, data)
        except UnicodeDecodeError:
            return 'warn', 'No-new-comments was not checked for ' + path + ' (not UTF-8 text)'
        if found is None:
            return None
        path, current, text, named = found
        if named is None:
            return 'warn', 'No-new-comments was not checked for ' + path + ' (a notebook cell not in Python)'
        folder = os.path.dirname(os.path.abspath(path))
        while not os.path.isdir(folder) and os.path.dirname(folder) != folder:
            folder = os.path.dirname(folder)
        repo = _top(folder)
        if repo is None:
            return None
        relative = os.path.relpath(os.path.abspath(named), repo).replace(os.sep, '/')

        def base():
            try:
                return [], {relative: ci_check._blob(repo, _since(repo, ci_base), relative)}
            except ValueError:
                return [], {}
        files, patterns = [(relative, current, text)], ci_check.comment_patterns(repo, 'HEAD')
        step, limits = comments.added(files, patterns)
        moving = _moving(repo, comments, relative, text, step)
        violations = [row for row in comments.added(files, patterns, base)[0] if row not in moving] if step else []
    except Exception as error:
        return 'deny', ('The no-new-comments check could not run before this write (' + type(error).__name__ + ': '
                        + str(error)[:300] + '); fix the hook setup or ask the owner.')
    return _verdict(comments, violations, limits, 'this ' + tool, moving)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--ci-base', help='Base ref for ase ci-check before push/PR, e.g. origin/main')
    parser.add_argument('--framework', help='Path to the DevelopmentFramework checkout providing `ase`')
    parser.add_argument('--comments', action='store_true', help='Check commits and file writes for new code comments')
    args = parser.parse_args(argv)
    try:
        # Claude Code and Copilot send UTF-8; the Windows console code page must not decode it.
        event = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
    except (ValueError, AttributeError):
        return 0
    if not isinstance(event, dict):
        return 0
    if event.get('tool_name') in WRITE_TOOLS and args.framework and args.comments:
        decision = _write(event, args.framework, args.ci_base)
        return _emit(decision) if decision else 0
    if 'toolName' in event:
        if event.get('toolName') not in COPILOT_SHELL_TOOLS:
            return 0
        arguments, emit = event.get('toolArgs'), _emit_copilot
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
    elif event.get('tool_name') == 'Bash':
        arguments, emit = event.get('tool_input'), _emit
    else:
        return 0
    command = (arguments if isinstance(arguments, dict) else {}).get('command') or ''
    decision = check(command, event.get('cwd') or '.', args.ci_base, args.framework,
                     powershell=event.get('toolName') == COPILOT_POWERSHELL_TOOL, comments=args.comments)
    return emit(decision) if decision else 0


if __name__ == '__main__':
    sys.exit(main())
