"""PreToolUse guard for shell commands (Claude Code `Bash`, Copilot `bash`/`powershell`): a local accident barrier, not a security boundary.

Denies force pushes, --no-verify, `gh pr merge` and disabling
branch protection, and takes no PR out of Draft (`gh pr ready`, a non-draft `gh pr create`, `az repos pr`)
while `ase task open-items` lists open items. With --ci-base REF it also runs `ase ci-check` before `git push` and
`gh pr create`: FAIL findings deny, owner-review findings are reported. An agent with shell access
can still bypass any local hook; server-side branch protection is the real enforcement.
"""
import argparse
import fnmatch
import functools
import itertools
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
CLAUDE_SHELL_TOOLS = {'Bash', 'PowerShell'}
SHELLS = {'bash', 'sh', 'zsh', 'cmd', *POWERSHELL_EXECUTABLES}
ELSEWHERE = {'ssh', 'docker', 'podman', 'kubectl'}
SHELL_CARRIERS = {*ELSEWHERE, 'wsl', 'winpty', 'sudo', 'env', 'timeout'}
SHELL_COMMAND_FLAGS = {'-c', '-lc', '-command', '/c', '//c'}
ENTER_AND_KEEP = {'pushd', 'push-location'}
FOLDER_COMMANDS = {'cd', 'chdir', 'sl', 'set-location', *ENTER_AND_KEEP}
FOLDER_BACK = {'popd', 'pop-location'}
OPEN, CLOSE, LOOSE, SETS = '\0(', '\0)', '\0;', '\0='
SEARCH_VERBS = {'grep', 'log', 'diff', 'show'}
HEREDOC = re.compile(r'''(?<!<)<<(-?)[ \t]*(?:(['"])(.+?)\2|(\\?)([\w.-]+))''')
HERE_STRING = re.compile(r'''@(['"])[ \t]*\r?\n(?:(.*?)\r?\n)??\1@''', re.DOTALL)
SUBSTITUTED = '...'
REDIRECT = re.compile(r'[\d*]*(?:>>?|<)&?')
ASSIGNED = re.compile(r'\s*(?:\[[\w.]+\]\s*)*(?:\$([\w:]+)\s*\+?=\s*)?(?:\[[\w.]+\]\s*)*')
VARIABLE = re.compile(r'\$(?:\{(\w+)\}|(\w+))')
DECLARES = {'export', 'local', 'declare', 'typeset', 'readonly'}
NEW_BRANCH = re.compile(r'-[bBcC]|--create|--force-create|--orphan')
PUSH_VALUES = {'-o', '--push-option', '--receive-pack', '--exec', '--repo'}
BEFORE_COMMENT = {'', ' ', '\t', '\n', ';', '|', '&', '('}
DRAFT_FALSE_VALUES = {'false', 'no', 'off', '0'}
READINESS_TIMEOUT_SECONDS = 180
READINESS_SUMMARY_LINES = 40
TOOLS = {'git', 'gh', 'az'}
WRITE_TOOLS = {'Write', 'Edit', 'MultiEdit', 'NotebookEdit'}
CODEX_PATCH_TOOL = 'apply_patch'
PATCHED_FILE = re.compile(r'\*\*\* (Add|Update|Delete) File: (.+)')
PATCH_MOVE, PATCH_FILE_END, PATCH_END = '*** Move to: ', '*** End of File', '*** End Patch'
TYPOGRAPHY = {**dict.fromkeys([*range(0x2010, 0x2016), 0x2212], '-'), **dict.fromkeys(range(0x2018, 0x201C), "'"),
              **dict.fromkeys(range(0x201C, 0x2020), '"'), **dict.fromkeys([0xA0, *range(0x2002, 0x200B), 0x202F, 0x205F, 0x3000], ' ')}
PUSH_NEEDS_OWNER = 'Pushing to the default branch needs explicit owner approval.'
PLAIN_PUSH_ASKS = ' The owner is asked when it is its own plain command: git push origin <branch>.'
WRAPPERS = {'env', 'sudo', 'time', 'command', 'nohup', 'nice', 'exec', 'timeout',
            'if', 'then', 'elif', 'else', 'while', 'until', 'do', '!', '{'}
PLAIN_PATH = r'''(?:"(?!-)[^"$`\n]+"|'(?!-)[^'\n]+'|[^-@\s"'$`|&;<>(){},#][^\s"'$`|&;<>(){},]*)'''
PLAIN_START = r'\s*(?:cd[ \t]+' + PLAIN_PATH + r'[ \t]*(?:&&|;|\r?\n)\s*)?'
PLAIN_GIT = r'git(?:[ \t]+-C[ \t]+' + PLAIN_PATH + ')?[ \\t]+'
PLAIN_PUSH = re.compile(PLAIN_START + PLAIN_GIT + r'push(?:[ \t]+(?:-u|--set-upstream|-q|--quiet|-v|--verbose|-n|--dry-run|--tags'
                        r'|--follow-tags|[\w./~][\w./~:@-]*))+(?:[ \t]+2>&1)?(?:[ \t]*\|[ \t]*(?:tail|head)(?:[ \t]+-[n\d]*(?:[ \t]*\d+)?)?)?\s*')
PLAIN_ADDS = re.compile(PLAIN_START + '(?:' + PLAIN_GIT + r'add(?:[ \t]+(?:-A|--all|-u|--update|-v|--verbose|--|' + PLAIN_PATH
                        + r'))+[ \t]*(?:&&|;|\r?\n)\s*)+(?=' + PLAIN_GIT + r'commit\b)')
RUN_INSIDE = 'run git {} as its own command from inside the repository (on Windows write its folder as C:/...).'
STOP_BY_NAME = ('Stopping programs by name also ends those of the owner and of other sessions. Find the process id of the one you started '
                '(netstat -ano, Get-NetTCPConnection or pgrep -af) and stop that id: taskkill /PID N, Stop-Process -Id N or kill N.')
NOT_BY_NAME = re.compile(r'-(?:[PFg0]|-parent|-pidfile|-pgroup|-help)')
MOVE_SOURCES = 20
MOVE_FOLDERS = 300
MOVE_BYTES = 1024 * 1024
COMMIT_VALUES = {'-m', '--message', '-F', '--file', '-C', '--reuse-message', '-c', '--reedit-message', '--author',
                 '--date', '-t', '--template', '--fixup', '--squash', '--cleanup', '--trailer', '--pathspec-from-file'}


def _emit(decision, asks=True):
    kind, message = decision
    if not asks:
        kind = 'deny' if kind == 'ask' else kind
        message = message.replace(PLAIN_PUSH_ASKS, '').replace(
            PUSH_NEEDS_OWNER, PUSH_NEEDS_OWNER + ' Codex cannot ask here: name the command, and the owner runs it.').replace(
            'write its name the same way.', 'write its name: git push origin <name>.')
    if kind in ('deny', 'ask'):
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                                                 'permissionDecision': kind, 'permissionDecisionReason': message}}))
    else:
        # Owner-review items are reported, not blocked: the owner decides them on the PR.
        print(json.dumps({'systemMessage': message}))
    return 0


def _emit_copilot(decision):
    kind, message = decision
    if kind in ('deny', 'ask'):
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
    return _scan(command, powershell)[0]


def _scan(command, powershell=False, i=0, nested=False):
    escape = POWERSHELL_ESCAPE if powershell else '\\'
    parts, current, quote, pending, inside, groups = [], [], None, [], [], []
    while i < len(command):
        ch = command[i]
        here = HERE_STRING.match(command, i) if powershell and quote is None else None
        heredoc = None if powershell else HEREDOC.match(command, i)
        if quote == "'":
            current.append(ch)
            quote = None if ch == "'" else quote
        elif ch == escape:
            line_end = re.compile(r'\r?\n').match(command, i + 1)
            current += [' '] * powershell if line_end else [command[i:i + 2]]
            i = line_end.end() - 1 if line_end else i + 1
        elif here:
            if here[1] == '"':
                inside += _split('"' + (here[2] or '').replace('"', '') + '"', True)[1:]
            current.append('text')
            i = here.end() - 1
        elif heredoc:
            pending.append(heredoc.groups())
            i = heredoc.end() - 1
        elif ch == '\n' and pending:
            line = command[command.rfind('\n', 0, i) + 1:i]
            if any(_reads_commands(words) for words in _segments(line)):
                pending = []
            for indent, quoted, word, escaped, bare in pending:
                closing = re.compile('^' + ('\t*' if indent else '') + re.escape(word or bare) + '\r?$',
                                     re.M).search(command, i + 1)
                if closing:
                    if not quoted and not escaped:
                        inside += _split('"' + command[i + 1:closing.start()].replace('"', '') + '"')[1:]
                    i = closing.end()
            pending = []
            continue
        elif ch == '#' and quote is None and (current[-1] if current else command[i - 1:i]) in BEFORE_COMMENT:
            i = (command + '\n').index('\n', i) - 1
        elif ch in '"\'' and quote is None:
            quote = ch
            current.append(ch)
        elif ch == '"' and quote == '"':
            quote = None
            current.append(ch)
        elif quote is None and command.startswith(('$"', "$'"), i):
            pass
        elif command.startswith('$(', i):
            found, i = _scan(command, powershell, i + 2, True)
            inside += [OPEN, *(part for part in found if part != LOOSE), CLOSE]
            current.append('$(' + SUBSTITUTED + ')')
        elif ch == '(' and quote is None:
            groups.append(not powershell and not _unwrapped(''.join(current).split()))
            if groups[-1]:
                parts.append(OPEN)
                current = []
            else:
                current.append(ch)
        elif ch == ')' and quote is None and (nested or groups):
            if not groups:
                break
            if groups.pop():
                parts += [''.join(current), *inside, CLOSE]
                current, inside = [], []
            else:
                current.append(ch)
        elif ch == '`' or quote is None and ch in (';|&\n{}' if powershell else ';|&\n'):
            parts += [''.join(current), *inside, *([] if command.startswith('&&', i) else [LOOSE])]
            current, inside = [], []
            i += 1 if command.startswith(('&&', '||'), i) else 0  # a lone & (background) also separates
        else:
            current.append(ch)
        i += 1
    return [*parts, ''.join(current), *inside], i


def _segments(command, powershell=False):
    """Shell-like segments so `cd x && git push` and `$(git push ...)` are still seen."""
    for part in _split(command, powershell):
        if part in (OPEN, CLOSE, LOOSE):
            yield [part]
            continue
        assigned = ASSIGNED.match(part) if powershell else None
        if assigned:
            part = part[assigned.end():]
        lexer = shlex.shlex(part, posix=True)
        lexer.whitespace_split, lexer.commenters = True, ''
        if powershell:
            lexer.escape = POWERSHELL_ESCAPE
        try:
            words = list(lexer)
        except ValueError:
            words = part.split()
        raw = words
        # Words may keep quote or subshell residue from the fallback split; strip it.
        words = [re.sub(r'^\$+(?![\w{])', '', w).strip('()"\'`' + ('\r\n\t ' if powershell else '')) for w in words]
        folder = powershell and words[:1] and words[0].lower() in FOLDER_COMMANDS
        if folder and any(word.startswith('(') for word in raw[1:]):
            words = [words[0], SUBSTITUTED]
        words = [w for w in words if w]
        if assigned and assigned[1]:
            words.insert(0, SETS + assigned[1] + '=' * part.startswith(('"', "'")))
        if words:
            yield words


def _name(word):
    return os.path.basename(word).removesuffix('.exe')


def _reads_commands(words):
    run = _unwrapped(words)
    return bool(run and _name(run[0]) in SHELLS
                or _name(words[0]) in SHELL_CARRIERS and any(_name(word) in SHELLS for word in words))


def _remember(words, known, powershell):
    def note(name, value):
        known.setdefault(name.lower() if powershell else name, set()).update(_values(value or '$', known, powershell))
    if words and words[0].startswith(SETS):
        (name, quoted, _), words = words[0][len(SETS):].partition('='), words[1:]
        note(name, words[0] if quoted and len(words) == 1 else '$')
    start = 0
    while start < len(words) and (words[start] in WRAPPERS or words[start] in DECLARES or start and words[start].startswith('-')):
        start += 1
    if words[start:start + 1] == ['for'] and words[start + 2:start + 3] == ['in']:
        for value in words[start + 3:]:
            note(words[start + 1], value)
    for word in words[start:]:
        if not re.match(r'\w+=', word):
            break
        note(*word.split('=', 1))
    while words and re.match(r'\w+=', words[0]):
        words = words[1:]
    return words


def _values(word, known, powershell):
    found = {word}
    for match in VARIABLE.finditer(word):
        name = match[1] or match[2]
        options = known.get(name.lower() if powershell else name) or {'$'}
        if any('$' in value or SUBSTITUTED in value for value in options):
            return {word}
        found = {text.replace(match[0], value) for text in found for value in options}
    return found


def _resolved(words, known, powershell):
    words = [next(iter(values)) if len(values) == 1 else word
             for word in words for values in [_values(word, known, powershell)]]
    if words:
        names = [_name(value) for value in sorted(_values(words[0], known, powershell))]
        words[0] = next((name for name in names if name in TOOLS), names[0])
        words[0] = words[0].lstrip('$') if words[0].lstrip('$') in TOOLS else words[0]
    return words


def _push_targets(rest):
    words, value = [], False
    for word in rest:
        if value:
            value = False
        elif word in PUSH_VALUES or REDIRECT.fullmatch(word):
            value = True
        elif not word.startswith('-') and not REDIRECT.match(word):
            words.append(word)
    return {re.sub(r'\$\{.*?\}', '$', word).split(':')[-1].removeprefix('refs/heads/') for word in words[1:]}


def _git(folder, *args):
    done = subprocess.run(['git', '-C', str(folder), *args], capture_output=True, encoding='utf-8', errors='replace')
    return done.stdout.strip() if done.returncode == 0 else ''


def _current_branch(folder):
    return _git(folder, 'symbolic-ref', '--quiet', '--short', 'HEAD')


def _switched(where, verb, rest):
    flag = next((index for index, word in enumerate(rest) if NEW_BRANCH.fullmatch(word)), None)
    if flag is not None:
        return next(iter(rest[flag + 1:]), ''), True
    names = [word for word in rest if not re.match('-.', word) and not REDIRECT.match(word)]
    if len(names) != 1 or names == ['-']:
        return next(iter(names), ''), False
    return names[0], verb == 'switch' or bool(_git(where, 'rev-parse', '--verify', '--quiet', 'refs/heads/' + names[0]))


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
    return os.environ.get('CLAUDE_PROJECT_DIR') or _top(cwd) or cwd


def _readiness(cwd, framework):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
    if framework:
        env['PYTHONPATH'] = os.pathsep.join(filter(None, [framework, *os.environ.get('PYTHONPATH', '').split(os.pathsep)]))
    try:
        done = subprocess.run([sys.executable, '-P', '-m', 'ase', '--repo', _project_root(cwd), 'task', 'open-items'],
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


def _stops_by_name(command, powershell):
    listed = False
    for words in _segments(command, powershell):
        words = _unwrapped(_remember(words, {}, powershell))
        if not words or words[0] in (OPEN, CLOSE, LOOSE):
            continue
        tool, rest = _name(words[0].lower()), [word for word in words[1:] if not REDIRECT.match(word)]
        given, by_id = [word for word in rest if not word.startswith(('-', '/'))], '-id' in map(str.lower, rest)
        if tool in ELSEWHERE and any(_name(word) in SHELLS for word in rest):
            return False
        if (tool == 'taskkill' and any(re.match(r'[-/]{1,2}im\b|imagename\b', word, re.I) for word in rest)
                or tool in ('pkill', 'killall') and given and not any(map(NOT_BY_NAME.match, rest))
                or (tool in ('stop-process', 'spps') or powershell and tool == 'kill')
                and not by_id and (listed and not given or any(re.match(r'-(?:n|pr)', word, re.I) for word in rest))):
            return True
        listed = tool in ('get-process', 'gps') and bool(given) and not by_id
    return False


def check(command, cwd, ci_base=None, framework=None, depth=0, powershell=False, comments=False, before=False,
          folder=None, base=None):
    if _stops_by_name(command, powershell):
        return 'deny', STOP_BY_NAME
    added = depth == 0 and bool(PLAIN_ADDS.match(command))
    place, warning, base = folder or cwd, None, ci_base if base is None else base
    previous, kept, outer, branches, known = place, [], [], {}, {}
    protected = PROTECTED_BRANCHES | ({base.split('/', 1)[-1]} if base else set())
    for words in _segments(command, powershell):
        if words == [OPEN]:
            outer.append((place, previous, list(kept)))
        elif words == [CLOSE] and outer:
            place, previous, kept = outer.pop()
        elif words == [LOOSE]:
            branches = {repository: (name, False) for repository, (name, _) in branches.items()}
        if words[0] in (OPEN, CLOSE, LOOSE):
            continue
        words = _resolved(_unwrapped(_remember(words, known, powershell)), known, powershell)
        if words and words[0].lower() in FOLDER_COMMANDS:
            kept += [place] * (words[0].lower() in ENTER_AND_KEEP)
            target = next((word for word in words[1:] if not re.match('-.', word) and not REDIRECT.match(word)), SUBSTITUTED)
            if target != SUBSTITUTED:
                place, previous = previous if target == '-' else _enter(place, target), place
            continue
        if words and words[0].lower() in FOLDER_BACK:
            place, previous = kept.pop() if kept else place, place
            continue
        where = _git_folder(place, words)
        if framework and comments and _commits(words):
            if before and not added:
                return 'deny', ('Run git commit as its own command; only cd and then a plain git add (no -f, no variables) may '
                                'stand before it in the same line: the comment check reads the files before the line runs.')
            decision = _commit(where, _git_words(words)[2:], framework, base, added)
            if decision and decision[0] == 'deny':
                return decision
            added = False
            warning = warning or decision
        earlier, before = before, before or bool(words)
        flag = words and words[0] in SHELLS and next(
            (index for index, word in enumerate(words) if word.lower() in SHELL_COMMAND_FLAGS), None)
        if flag and depth < 3:
            nested_command = ' '.join(words[flag + 1:])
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
        options = rest[:rest.index('--')] if '--' in rest else rest
        if tool == 'git' and verb not in SEARCH_VERBS and ('--no-verify' in options or verb == 'commit' and any(
                re.match(r'-[^-mFCctuS\s]*n', word) for previous, word in zip(words[1:], options) if previous not in COMMIT_VALUES)):
            return 'deny', 'Hooks may not be bypassed with --no-verify.'
        if tool == 'git' and verb in {'checkout', 'switch'} and '--' not in rest:
            name, sure = _switched(where, verb, rest)
            if name:
                branches[_top(where)] = name, sure
        if tool == 'git' and verb == 'push':
            if any(w in {'--mirror', '--delete'} or w.startswith(('+', '--force')) or re.match(r'-[^-o]*[fd]', w) for w in rest):
                return 'deny', 'Force/mirror/delete pushes need the owner; ask first.'
            if '--all' in rest or '--branches' in rest:
                return 'deny', 'Pushing all branches includes the default branch; push the feature branch by name.'
            refs = _push_targets([value for word in rest for value in sorted(_values(word, known, powershell))])
            unnamed = not refs or 'HEAD' in refs or any(ref.startswith(('$', SUBSTITUTED)) for ref in refs)
            repository = _top(where) if unnamed or ci_base else None
            if (unnamed or ci_base) and repository is None:
                return 'deny', ('Cannot tell which repository this push runs in (' + where + '), so its branch cannot be '
                                'checked; ' + RUN_INSIDE.format('push'))
            if unnamed:
                name, sure = branches.get(repository, ('', False))
                refs |= {name} if sure else {name, _current_branch(where)}
            if refs & protected:
                needs = PUSH_NEEDS_OWNER
                if unnamed or depth or not PLAIN_PUSH.fullmatch(command):
                    return 'deny', needs + (PLAIN_PUSH_ASKS + (
                        ' To push a feature branch or a tag instead, write its name the same way.' if unnamed else ''))
                decision = _ci(where, ci_base, framework) if ci_base else None
                return decision if decision and decision[0] == 'deny' else ('ask', '\n'.join([needs, *(decision or ())[1:]]))
            decision = _ci(where, ci_base, framework) if ci_base else None
            if decision and decision[0] == 'deny':
                return decision
            warning = warning or decision
        if _leaves_draft(tool, verb, rest):
            readiness = _readiness(cwd, framework)
            if readiness:
                return readiness
        if tool == 'gh' and verb == 'pr' and rest[:1] == ['merge']:
            return 'deny', 'Merging a PR needs explicit owner approval.'
        if tool == 'gh' and verb == 'pr' and rest[:1] == ['create'] and ci_base:
            decision = _ci(where, ci_base, framework)
            if decision and decision[0] == 'deny':
                return decision
            warning = warning or decision
        if (tool == 'gh' and verb == 'api' and any('protection' in w or 'rulesets' in w for w in rest)
                and any(w in {'-X', '--method'} for w in rest)):
            return 'deny', 'Changing branch protection is an owner action.'
    return warning


def _ci(cwd, base, framework):
    """Deny on FAIL findings and on a check that cannot run or evaluate; report owner-review items."""
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}  # child JSON must be UTF-8
    if framework:
        env['PYTHONPATH'] = os.pathsep.join(filter(None, [framework, *os.environ.get('PYTHONPATH', '').split(os.pathsep)]))
    try:
        done = subprocess.run([sys.executable, '-P', '-m', 'ase', '--repo', cwd, 'ci-check', '--base', base],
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
    if framework and not os.path.realpath(ci_check.__file__).startswith(os.path.join(os.path.realpath(framework), '')):
        raise ImportError('ase is not in ' + framework + ' but was found in ' + os.path.dirname(ci_check.__file__))
    return ci_check, comments


def _top(folder):
    return _git(folder, 'rev-parse', '--show-toplevel') or None


def _since(ci_check, repo, ci_base):
    merging = _git(repo, 'rev-parse', '--verify', '--quiet', 'MERGE_HEAD').split()
    return (ci_base and _git(repo, 'merge-base', ci_base, 'HEAD', *merging)
            or (merging[0] if merging else ci_check._tip(repo)))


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
        while words and (words[0].startswith('-') or re.fullmatch(r'\w+=.*|[\d.]+[smhd]?', words[0])):
            words = words[1:]
    return words


def _commits(words):
    return words[:1] == ['git'] and _git_words(words)[1:2] == ['commit']


def _enter(place, path):
    mounted = os.name == 'nt' and re.fullmatch(r'/([A-Za-z])(/.*)?', path)
    return mounted[1] + ':' + (mounted[2] or '/') if mounted else os.path.join(place, os.path.expanduser(path))


def _git_folder(place, words):
    folder, index = place, 1
    while index < len(words) - 1 and words[index].startswith('-'):
        if words[index] == '-C':
            folder = _enter(folder, words[index + 1])
        index += 2 if words[index] in {'-C', '-c', '--git-dir', '--work-tree', '--namespace'} else 1
    return folder


def _norm(path):
    return os.path.normcase(path).replace('\\', '/')


def _commit(folder, rest, framework, ci_base=None, added=False):
    try:
        ci_check, comments = _rules(framework)
        repo = _top(folder)
        if repo is None:
            return 'deny', ('Cannot tell which repository this commit runs in (' + folder + '), so its comments cannot be '
                            'checked; ' + RUN_INSIDE.format('commit'))
        paths, skip, whole = [], False, False
        for word in rest:
            if skip:
                skip = False
            elif word in COMMIT_VALUES:
                skip = True
            elif word in ('-a', '--all'):
                whole = True
            elif word in ('-p', '--patch', '--interactive') or word.startswith(('--pathspec-from-file', ':')) or SUBSTITUTED in word:
                whole = True
            elif re.fullmatch(r'-[A-Za-z]+', word):
                letters = re.split('[mFCct]', word[1:], maxsplit=1)
                whole = whole or 'a' in letters[0]
                skip = len(letters) > 1 and not letters[1]
            elif not word.startswith('-'):
                paths.append(word)
        stages = ('index', 'worktree', 'untracked') if added else ('index', 'worktree') if whole or paths else ('index',)
        violations, limits = ci_check.comment_violations(repo, _since(ci_check, repo, ci_base), stages,
                                                         ci_check.comment_patterns(repo, 'HEAD'))
        if paths and not whole and not added:
            chosen = [_norm(os.path.relpath(os.path.join(folder, path), repo)) for path in paths]

            def committed(path):
                path = _norm(path)
                return any(spec == '.' or path == spec or path.startswith(spec.rstrip('/') + '/')
                           or fnmatch.fnmatchcase(path, spec) for spec in chosen)
            violations = [row for row in violations if row['stage'] == 'index' or committed(row['path'])]
    except Exception as error:
        return 'deny', 'The no-new-comments check could not run before this commit (' + type(error).__name__ + ': ' \
            + str(error)[:300] + '); fix the hook setup or ask the owner.'
    return _verdict(comments, violations, limits, 'this commit' + (
        ' (after git add in the same line every changed file counts; on its own only what is staged does)' if added else ''))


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
        return path, data.get('before', current), data.get('content') or '', path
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


def _place(lines, wanted, start, ending=False):
    if not wanted:
        return start
    start = max(start, len(lines) - len(wanted)) if ending else start
    for same in (str, str.rstrip, str.strip, lambda line: line.strip().translate(TYPOGRAPHY)):
        rows = [same(line) for line in wanted]
        place = next((index for index in range(start, len(lines) - len(rows) + 1)
                      if [same(line) for line in lines[index:index + len(rows)]] == rows), None)
        if place is not None:
            return place
    return None


def _patched(current, rows):
    lines, at, chunks, changes = current.removesuffix('\n').split('\n') if current else [], 0, [('', [])], []
    for row in rows:
        if row.startswith('@@'):
            chunks.append((row[3:], []))
        else:
            chunks[-1][1].append(row or ' ')
    for heading, chunk in chunks:
        if heading:
            place = _place(lines, [heading], at)
            if place is None:
                return None
            at = place + 1
        ending = PATCH_FILE_END in chunk
        chunk = chunk[:chunk.index(PATCH_FILE_END)] if ending else chunk
        old = [row[1:] for row in chunk if row[0] != '+']
        if not old:
            changes.append((len(lines), 0, [row[1:] for row in chunk]))
            continue
        place = _place(lines, old, at, ending)
        if place is None and not old[-1]:
            old.pop()
            place = _place(lines, old, at, ending)
        if place is None:
            return None
        at, spot, gone, new = place + len(old), place, 0, []
        for row in [*chunk, ' ']:
            if row[0] == '+':
                new.append(row[1:])
            elif row[0] == '-':
                gone += 1
            else:
                changes.append((spot, gone, new))
                spot, gone, new = spot + gone + 1, 0, []
    for place, length, new in reversed(sorted(changes, key=lambda change: change[0])):
        lines[place:place + length] = new
    return '\n'.join(lines) + '\n'


def _patch_writes(event):
    folder, files = event.get('cwd') or '.', []
    patch = str((event.get('tool_input') or {}).get('command')).strip().replace('\r\n', '\n').split('\n')
    for row in patch[:-1] if patch[-1].strip() == PATCH_END else patch:
        header = PATCHED_FILE.fullmatch(row.rstrip() if files and files[-1]['kind'] == 'Update' else row.strip())
        if header:
            files.append({'kind': header[1], 'from': header[2], 'to': header[2], 'rows': []})
        elif files and row.startswith(PATCH_MOVE):
            files[-1]['to'] = row[len(PATCH_MOVE):].strip()
        elif files:
            files[-1]['rows'].append(row)
    for file in files:
        path, before = os.path.join(folder, file['to']), {}
        if file['kind'] == 'Add':
            text = '\n'.join(row[1:] for row in file['rows']) + '\n'
        elif file['kind'] == 'Update':
            try:
                with open(os.path.join(folder, file['from']), 'rb') as stream:
                    current = stream.read().decode('utf-8-sig').replace('\r\n', '\n')
            except (OSError, UnicodeError):
                continue
            text, before = _patched(current, file['rows']), {'before': current} if file['to'] != file['from'] else {}
        else:
            continue
        if text is not None:
            yield {'tool_name': 'Write', 'tool_input': {'file_path': path, 'content': text, **before}}


def _committed(repo, probe):
    listed = subprocess.run(['git', '-C', repo, 'grep', '-l', '-F', '-e', probe, 'HEAD', '--'], capture_output=True)
    for name in listed.stdout.decode('utf-8', 'replace').splitlines()[:MOVE_SOURCES]:
        name = name.split(':', 1)[-1]
        yield name, subprocess.run(['git', '-C', repo, 'show', 'HEAD:' + name], capture_output=True).stdout


def _on_disk(project, comments, probe):
    for folder, folders, files in itertools.islice(os.walk(project), MOVE_FOLDERS):
        folders[:] = [name for name in folders if not name.startswith('.') and name != 'node_modules']
        for path in (os.path.join(folder, name) for name in files if comments.language(name) or '.' not in name):
            try:
                with open(path, 'rb') as stream:
                    content = stream.read(MOVE_BYTES)
            except OSError:
                continue
            if probe.encode('utf-8') in content:
                yield os.path.relpath(path, project).replace(os.sep, '/'), content


def _moving(sources, comments, relative, text, violations):
    if not violations:
        return []
    whole = {(row[0], row[5].splitlines()[0][:200]): row[5] for row in comments.comments(relative, text)}
    moving = []
    for violation in violations:
        body = whole.get((violation['line'], violation['text']), violation['text'])
        probe = max((line.strip() for line in body.splitlines()), key=len)
        for name, content in sources(probe):
            try:
                rows = comments.comments(name, content.decode('utf-8-sig')) if name != relative else []
            except (UnicodeError, comments.Unchecked):
                continue
            if any(row[5].split() == body.split() for row in rows):
                moving.append(violation)
                break
    return moving


def _write(event, framework, ci_base=None, cwd='.'):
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
        try:
            repo = _top(folder)
        except OSError:
            repo = None
        if repo is None:
            project, target = (os.path.realpath(place) for place in (os.environ.get('CLAUDE_PROJECT_DIR') or cwd, named))
            if not os.path.normcase(target).startswith(os.path.normcase(os.path.join(project, ''))):
                return None
            from ase.review.hunks import load_patterns
            relative = os.path.relpath(target, project).replace(os.sep, '/')
            if '.git' in relative.split('/'):
                return None
            found, limits = comments.added([(relative, current, text)], load_patterns(project))
            moving = _moving(functools.partial(_on_disk, project, comments), comments, relative, text, found)
            return _verdict(comments, [row for row in found if row not in moving], limits, 'this ' + tool, moving)
        relative = os.path.relpath(os.path.abspath(named), repo).replace(os.sep, '/')

        def base():
            try:
                return [], {relative: data['before'] if 'before' in data else ci_check._blob(repo, _since(ci_check, repo, ci_base), relative)}
            except ValueError:
                return [], {}
        files, patterns = [(relative, current, text)], ci_check.comment_patterns(repo, 'HEAD')
        step, limits = comments.added(files, patterns)
        moving = _moving(functools.partial(_committed, repo), comments, relative, text, step)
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
    parser.add_argument('--codex', action='store_true',
                        help='Codex runs this: its hooks cannot ask, so they deny, and on Windows its shell is PowerShell')
    args = parser.parse_args(argv)
    try:
        # Claude Code and Copilot send UTF-8; the Windows console code page must not decode it.
        event = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
    except (ValueError, AttributeError):
        return 0
    if not isinstance(event, dict):
        return 0
    if event.get('tool_name') in {*WRITE_TOOLS, CODEX_PATCH_TOOL} and args.framework and args.comments:
        writes = _patch_writes(event) if event['tool_name'] == CODEX_PATCH_TOOL else [event]
        decisions = [found for write in writes if (found := _write(write, args.framework, args.ci_base, event.get('cwd') or '.'))]
        decisions = [found for found in decisions if found[0] == 'deny'] or decisions
        return _emit((decisions[0][0], '\n'.join(message for _, message in decisions))) if decisions else 0
    if 'toolName' in event:
        if event.get('toolName') not in COPILOT_SHELL_TOOLS:
            return 0
        arguments, emit = event.get('toolArgs'), _emit_copilot
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {}
    elif event.get('tool_name') in CLAUDE_SHELL_TOOLS:
        arguments, emit = event.get('tool_input'), functools.partial(_emit, asks=not args.codex)
    else:
        return 0
    command = (arguments if isinstance(arguments, dict) else {}).get('command') or ''
    try:
        decision = check(command, event.get('cwd') or '.', args.ci_base, args.framework,
                         powershell=args.codex and os.name == 'nt'
                         or COPILOT_POWERSHELL_TOOL in (event.get('toolName'), str(event.get('tool_name')).lower()),
                         comments=args.comments)
    except Exception as error:
        decision = ('deny', 'The guard could not read this command (' + type(error).__name__ + ': ' + str(error)[:300]
                    + '); ' + RUN_INSIDE.format('push')) if re.search(r'\b(?:push|merge|commit)\b', command) else None
    return emit(decision) if decision else 0


if __name__ == '__main__':
    sys.exit(main())
