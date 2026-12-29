"""Install opt-in agent hooks into ONE project.

Hooks are an accident barrier: server-side branch protection remains the enforcement boundary.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

try:
    from .install import git_top, private_exclude, check_ignored, is_framework_source
except ImportError:
    from install import git_top, private_exclude, check_ignored, is_framework_source
from ase.hook_status import (CODEX_TRUST, LOCAL, codex_main_checkout, command_script, framework_script, parts, personal,
                             workspace_above)
from ase.project_local import _plain_git, find_local_config

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / 'templates' / 'hooks' / 'pretooluse_guard.py'
CAPTURE = ROOT / 'templates' / 'hooks' / 'prompt_capture.py'
STOP_GUARD = ROOT / 'templates' / 'hooks' / 'stop_guard.py'
TASK_STATUS = ROOT / 'templates' / 'hooks' / 'task_status.py'
SECOND_LOOK = ROOT / 'templates' / 'hooks' / 'second_look.py'
CLAUDE_SETTINGS = Path('.claude') / 'settings.local.json'
CLAUDE_SHARED_SETTINGS = Path('.claude') / 'settings.json'
COPILOT_SETTINGS = Path('.github') / 'copilot' / 'settings.local.json'
COPILOT_SHELL_MATCHER = 'bash|powershell'
HOOK_TIMEOUT_SECONDS = 400
TARGETS_HELP = ('The hooks of each bot go into a personal file: .claude/settings.local.json, .codex/hooks.json or '
                '.github/copilot/settings.local.json. Its other keys and hooks stay, an entry that is already there is not added twice, '
                'and outside the repository of the framework itself Git does not see the file. The shared .claude/settings.json and the '
                'settings of the user are never touched. Before a shell command the guard denies --no-verify, force pushes, PR merges and stopping programs by name '
                'and stops a push to the default branch; each message of the owner is recorded, so that an approval can cite prompt:<id>. '
                'Claude and Codex also get a Stop hook that sends back a reply claiming completion while a managed task has open items, '
                'and the live status of these tasks. ')
COMMENTS_HELP = ('The guard for Claude and Codex also runs with --comments: it denies a git commit that adds a code comment, and '
                 'such a write (Write, Edit, MultiEdit, NotebookEdit; apply_patch in Codex) before it happens. '
                 'With --target codex the hooks go into .codex/hooks.json, and Codex runs them after the user has reviewed them. '
                 'Running the installer again updates an earlier guard entry in place.')
SHELL_MATCHER = 'Bash|PowerShell'
EARLIER_SHELL_MATCHER = 'Bash'
WRITE_MATCHER = 'Write|Edit|MultiEdit|NotebookEdit'
QUESTION_MATCHER = 'AskUserQuestion'
GAP_MATCHER = 'compact|resume'
START_MATCHER = 'startup|clear|compact|resume'
CODEX_START_MATCHER = START_MATCHER + '|fork'
CODEX_MATCHER = 'Bash|apply_patch'
NOT_BLOCKING = ' || exit 1'
NOT_BLOCKING_POWERSHELL = '; if (-not $?) { exit 1 }'
ON_WINDOWS = os.name == 'nt'
COPILOT_DENIED = ('Copilot also runs Claude\'s hooks, and on Windows their command does not parse in PowerShell, so they deny '
                  'Copilot\'s shell commands and file edits. If Copilot is used in this project, have only its own hooks here '
                  '(--target copilot), not Claude\'s.')


def _quote(value):
    value = str(value)
    if any(ch in value for ch in '"$`%'):
        raise SystemExit('Paths with quotes, $, backticks or % are not supported in hook commands: ' + value)
    return '"' + value + '"'


def commands(repo, ci_base=None, python=sys.executable):
    guard = [_quote(python), _quote(GUARD), '--framework', _quote(ROOT), '--comments']
    if ci_base:
        guard += ['--ci-base', _quote(ci_base)]
    capture = [_quote(python), _quote(CAPTURE), '--repo', _quote(repo)]
    return ' '.join(guard) + NOT_BLOCKING, ' '.join(capture) + NOT_BLOCKING


def readiness_commands(repo, python=sys.executable):
    return tuple(' '.join([_quote(python), _quote(script), '--repo', _quote(repo)]) + NOT_BLOCKING
                 for script in (STOP_GUARD, TASK_STATUS))


def second_look_command(repo, python=sys.executable):
    return ' '.join([_quote(python), _quote(SECOND_LOOK), '--repo', _quote(repo)]) + NOT_BLOCKING


def _for_codex(command):
    command = command.replace(NOT_BLOCKING, ' --codex' + NOT_BLOCKING)
    if not ON_WINDOWS:
        return command
    if any(quote in command for quote in '\u201c\u201d\u201e'):
        raise SystemExit('Paths with typographic quotes are not supported in hook commands: ' + command)
    return '& ' + command.removesuffix(NOT_BLOCKING) + NOT_BLOCKING_POWERSHELL


def codex_refusal(repo):
    if 'codex' not in personal(repo):
        return 'The team keeps ' + LOCAL['codex'] + ' in Git, so the personal hooks for Codex cannot go there.'
    checkout = codex_main_checkout(repo)
    if checkout is None:
        return None
    present = next(folder for folder in (checkout, *checkout.parents) if folder.is_dir())
    if (_plain_git(present, 'rev-parse', '--is-inside-work-tree') or '').strip() != 'true':
        return 'Codex looks for the hooks of a linked worktree in the main checkout, and this repository has none: no hooks for Codex here.'
    return ('Hooks for Codex are optional, and a linked worktree gets them from the main checkout: to have them, install them there: '
            + str(checkout))


def _superseded(command, new):
    if command_script(command) != command_script(new):
        return False
    old, wanted = parts(command), parts(new)
    if command_script(new) == GUARD.name or old[2:4] == wanted[2:4]:
        return True
    return (old[2:3] == ['--repo'] and not Path(old[3]).is_relative_to(wanted[3])
            or any(Path(path).is_absolute() and not Path(path).is_file() for path in old[:2]))


def _add(hooks, event, matcher, command, earlier=None, renew=False):
    entries = hooks.setdefault(event, [])
    ours = [(entry, hook) for entry in entries if (entry.get('matcher') or None) in (matcher, earlier or matcher)
            for hook in entry.get('hooks', []) if _superseded(hook.get('command', ''), command)]
    if ours:
        kept = next((hook for _, hook in ours if hook['command'] == command), ours[0][1])
        changed = kept['command'] != command
        kept.update(command=command, timeout=max(kept.get('timeout', 0), HOOK_TIMEOUT_SECONDS))
        for entry, hook in ours:
            if hook is not kept:
                entry['hooks'] = [other for other in entry['hooks'] if other is not hook]
        owner = next(entry for entry, hook in ours if hook is kept)
        if earlier and owner['matcher'] == earlier:
            changed = True
            if len(owner['hooks']) == 1:
                owner['matcher'] = matcher
            else:
                owner['hooks'] = [other for other in owner['hooks'] if other is not kept]
                entries.append({'matcher': matcher, 'hooks': [kept]})
        hooks[event] = [entry for entry in entries if entry.get('hooks') or not any(entry is mine for mine, _ in ours)]
        return changed
    if renew:
        if not entries:
            del hooks[event]
        return None
    entry = {'hooks': [{'type': 'command', 'command': command, 'timeout': HOOK_TIMEOUT_SECONDS}]}
    if matcher:
        entry['matcher'] = matcher
    entries.append(entry)
    return True


def _hook_commands(path):
    try:
        settings = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return []
    hooks = settings.get('hooks') if isinstance(settings, dict) else None
    entries = [entry for group in hooks.values() if isinstance(group, list)
               for entry in group if isinstance(entry, dict)] if isinstance(hooks, dict) else []
    return [str(hook.get('command', '')) for entry in entries if isinstance(entry.get('hooks'), list)
            for hook in entry['hooks'] if isinstance(hook, dict)]


def build_copilot_entries(repo, ci_base=None, python=sys.executable):
    guard = {'type': 'command', 'exec': str(python), 'matcher': COPILOT_SHELL_MATCHER, 'timeoutSec': HOOK_TIMEOUT_SECONDS,
             'args': [str(GUARD), '--framework', str(ROOT), *(['--ci-base', ci_base] if ci_base else [])]}
    capture = {'type': 'command', 'exec': str(python), 'timeoutSec': HOOK_TIMEOUT_SECONDS,
               'args': [str(CAPTURE), '--repo', str(repo)]}
    return guard, capture


def _add_copilot(hooks, event, entry, renew=False):
    entries = hooks.setdefault(event, [])
    ours = [e for e in entries if _copilot_script(e) == framework_script(entry['args'][0])]
    if renew and not ours:
        if not entries:
            del hooks[event]
        return None
    kept = next((e for e in ours if e.get('exec') == entry['exec'] and e['args'] == entry['args']), None)
    hooks[event] = [e for e in entries if e is kept or not any(e is other for other in ours)]
    if kept is not None:
        kept['timeoutSec'] = max(kept.get('timeoutSec', 0), HOOK_TIMEOUT_SECONDS)
        return False
    hooks[event].append(entry)
    return True


def _copilot_script(entry):
    arguments = entry.get('args') if isinstance(entry, dict) else None
    return framework_script(arguments[0]) if isinstance(arguments, list) and arguments else None


def claude_hooks_deny_copilot(repo):
    try:
        config = find_local_config(repo)
    except (OSError, ValueError):
        return False
    return bool(ON_WINDOWS and git_top(repo) and config and 'copilot' in config['targets'])


def hide_from_git(repo, path):
    top = git_top(repo)
    if top is None or is_framework_source(top):
        return None
    exclude = private_exclude(repo, [path])
    if not exclude['path'].exists() or exclude['path'].read_bytes() != exclude['data']:
        exclude['path'].parent.mkdir(parents=True, exist_ok=True)
        exclude['path'].write_bytes(exclude['data'])
    check_ignored(exclude['top'], exclude['paths'])
    return str(exclude['path'])


def _settings(repo, name):
    path = repo / name
    settings = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    if not isinstance(settings, dict) or not isinstance(settings.get('hooks', {}), dict):
        raise SystemExit('Unexpected ' + Path(name).as_posix() + ' shape; integrate hooks manually.')
    return path, settings, settings.setdefault('hooks', {})


def _earlier_base(hooks, others=()):
    guards = [hook.get('command', '') for entry in hooks.get('PreToolUse', [])
              for hook in entry.get('hooks', []) if command_script(hook.get('command', '')) == GUARD.name]
    guards += [command for command in others if GUARD.name in command]
    bases = [re.search(r'--ci-base "([^"]+)"', command) for command in guards]
    return next((match.group(1) for match in bases if match), None)


def _above(repo):
    workspace = None if (repo / '.devframework').is_dir() else workspace_above(repo)
    return ['These hooks run only in a session opened in ' + str(repo) + '. The framework is installed in '
            + str(workspace) + ', and a session opened there does not run them: install them with --repo '
            + _quote(workspace) + ' as well, or instead.'] if workspace else []


def _drop_imported(hooks, places):
    dropped = set()
    for event, entries in hooks.items():
        for entry in list(entries):
            ours = {script for hook in entry.get('hooks', []) if (script := command_script(hook.get('command', '')))
                    and (script, event, entry.get('matcher') or None) not in places}
            if ours:
                dropped |= ours
                entry['hooks'] = [hook for hook in entry['hooks'] if command_script(hook.get('command', '')) not in ours]
                if not entry['hooks']:
                    entries.remove(entry)
    return dropped


def _install_codex(repo, *, ci_base, guard, prompts, python, readiness, renew):
    refusal = codex_refusal(repo)
    if refusal:
        raise SystemExit(refusal)
    path, settings, hooks = _settings(repo, LOCAL['codex'])
    before = json.dumps(hooks)
    guard_command, capture_command = map(_for_codex, commands(
        repo, _earlier_base(hooks) if ci_base is None else ci_base, python))
    stop_command, status_command = map(_for_codex, readiness_commands(repo, python))
    rows = ((guard, 'PreToolUse', 'PreToolUse', CODEX_MATCHER, guard_command),
            (prompts, 'UserPromptSubmit', 'UserPromptSubmit', None, capture_command),
            (readiness, 'Stop', 'Stop', None, stop_command),
            (readiness, 'UserPromptSubmit (task status)', 'UserPromptSubmit', None, status_command),
            (readiness, 'SessionStart (task status)', 'SessionStart', CODEX_START_MATCHER, status_command))
    imported = _drop_imported(hooks, {(command_script(command), event, matcher) for _, _, event, matcher, command in rows})
    done = {name: _add(hooks, event, matcher, command, None, renew and command_script(command) not in imported)
            for wanted, name, event, matcher, command in rows if wanted}
    return _save(repo, path, settings, done, [*([CODEX_TRUST + '.'] if json.dumps(hooks) != before else []), *_above(repo)])


def _install_copilot(repo, *, ci_base, guard, prompts, python, renew):
    path, settings, hooks = _settings(repo, COPILOT_SETTINGS)
    if ci_base is None:
        earlier = [entry['args'] for entry in hooks.get('preToolUse', []) if _copilot_script(entry) == GUARD.name]
        ci_base = next((args[args.index('--ci-base') + 1] for args in earlier if '--ci-base' in args[:-1]), None)
    guard_entry, capture_entry = build_copilot_entries(repo, ci_base, python)
    done = {event: _add_copilot(hooks, event, entry, renew) for wanted, event, entry in (
        (guard, 'preToolUse', guard_entry), (prompts, 'userPromptSubmitted', capture_entry)) if wanted}
    claude = [name.as_posix() for name in (CLAUDE_SETTINGS, CLAUDE_SHARED_SETTINGS) if (repo / name).exists()
              and any(script.name in (repo / name).read_text(encoding='utf-8-sig') for script in (GUARD, CAPTURE))]
    warnings = []
    if claude:
        warnings.append('Copilot also runs the hook entries in ' + ' and '.join(claude) + ': each push check '
                        'and prompt capture runs twice, and on Windows the Claude command may not parse in '
                        'PowerShell, where a failing preToolUse hook denies the tool call. Keep one agent\'s hooks '
                        'per clone.')
    return _save(repo, path, settings, done, warnings)


def _save(repo, path, settings, done, warnings):
    exclude = hide_from_git(repo, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'settings': str(path), 'added': [name for name, changed in done.items() if changed],
            'absent': [name for name, changed in done.items() if changed is None], 'git_exclude': exclude, 'warnings': warnings}


def install(repo, *, ci_base=None, guard=True, prompts=True, python=sys.executable, target='claude', readiness=True,
            second_look=True, renew=False):
    repo = Path(repo).resolve(strict=True)
    if not repo.is_dir():
        raise SystemExit('Not a folder: ' + str(repo))
    if target == 'copilot':
        if git_top(repo) is None:
            raise SystemExit('Copilot hooks need a Git repository: ' + str(repo) + ' is outside one.')
        return _install_copilot(repo, ci_base=ci_base, guard=guard, prompts=prompts, python=python, renew=renew)
    if target == 'codex':
        return _install_codex(repo, ci_base=ci_base, guard=guard, prompts=prompts, python=python, readiness=readiness, renew=renew)
    path, settings, hooks = _settings(repo, CLAUDE_SETTINGS)
    shared_commands = _hook_commands(repo / CLAUDE_SHARED_SETTINGS)
    guard_command, capture_command = commands(
        repo, _earlier_base(hooks, shared_commands) if ci_base is None else ci_base, python)
    stop_command, status_command = readiness_commands(repo, python)
    look_command = second_look_command(repo, python)
    done = {name: _add(hooks, event, matcher, command, earlier, renew) for wanted, name, event, matcher, command, earlier in (
        (guard, 'PreToolUse', 'PreToolUse', SHELL_MATCHER, guard_command, EARLIER_SHELL_MATCHER),
        (guard, 'PreToolUse(' + WRITE_MATCHER + ')', 'PreToolUse', WRITE_MATCHER, guard_command, None),
        (prompts, 'UserPromptSubmit', 'UserPromptSubmit', None, capture_command, None),
        (readiness, 'Stop', 'Stop', None, stop_command, None),
        (readiness, 'UserPromptSubmit (task status)', 'UserPromptSubmit', None, status_command, None),
        (readiness, 'SessionStart (task status)', 'SessionStart', START_MATCHER, status_command, GAP_MATCHER),
        (second_look, 'SessionStart (second look)', 'SessionStart', GAP_MATCHER, look_command, None),
        (second_look, 'UserPromptSubmit (second look)', 'UserPromptSubmit', None, look_command, None),
        (second_look, 'Stop (second look)', 'Stop', None, look_command, None),
        (second_look, 'PreToolUse(' + QUESTION_MATCHER + ')', 'PreToolUse', QUESTION_MATCHER, look_command, None)) if wanted}
    earlier = [script.name for script in (GUARD, CAPTURE, STOP_GUARD, TASK_STATUS, SECOND_LOOK)
               if any(script.name in command for command in shared_commands)]
    warnings = [COPILOT_DENIED] if claude_hooks_deny_copilot(repo) else []
    if earlier:
        warnings.append(CLAUDE_SHARED_SETTINGS.as_posix() + ' still runs framework hooks from an earlier install ('
                        + ', '.join(earlier) + '). They duplicate the hooks this installer keeps in '
                        + CLAUDE_SETTINGS.as_posix() + ', and an older entry may keep a shorter timeout. The installer '
                        'never changes the shared file: ask the owner to remove those entries from it.')
    return _save(repo, path, settings, done, warnings + _above(repo))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=TARGETS_HELP + COMMENTS_HELP)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--target', choices=('claude', 'codex', 'copilot'), default='claude')
    parser.add_argument('--ci-base', help='Run ase ci-check against this base before push/PR, e.g. origin/main')
    parser.add_argument('--no-guard', action='store_true')
    parser.add_argument('--no-prompt-capture', action='store_true')
    parser.add_argument('--renew', action='store_true',
                        help='Only bring the framework entries that are already there up to date; add none')
    parser.add_argument('--no-readiness-hooks', action='store_true',
                        help='Skip the Stop guard and the live task status on each prompt (Claude and Codex)')
    parser.add_argument('--no-second-look', action='store_true',
                        help='Skip the Claude hooks that send the bot back to look before it asks or recommends, and over its own new code')
    args = parser.parse_args(argv)
    print(json.dumps(install(args.repo, ci_base=args.ci_base, guard=not args.no_guard,
                             prompts=not args.no_prompt_capture, target=args.target,
                             readiness=not args.no_readiness_hooks, second_look=not args.no_second_look,
                             renew=args.renew), indent=2))


if __name__ == '__main__':
    main()
