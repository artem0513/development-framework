"""Install opt-in agent hooks into ONE project: Claude Code's personal `.claude/settings.local.json` or,
with `--target copilot`, the local Copilot settings `.github/copilot/settings.local.json`.

- PreToolUse (Claude `Bash`, Copilot `bash|powershell`): pretooluse_guard.py denies default-branch/force pushes,
  --no-verify and PR merges; with --ci-base it runs `ase ci-check` before push/PR creation.
- UserPromptSubmit / userPromptSubmitted: prompt_capture.py (`ase prompt capture`) records each owner prompt so
  approvals can cite `prompt:<id>`.
- Claude only: Stop runs stop_guard.py, which blocks a reply that claims completion while `ase task open-items`
  lists open items; a second UserPromptSubmit entry, task_status.py, adds that live status to each prompt.

The team's shared `.claude/settings.json` and user-level settings are never touched; the installer warns
when the shared file still runs framework hooks from an earlier install. Existing keys
and hooks are preserved; an entry that already runs the same command is not added twice. Outside
the framework's own repository the Claude file is listed in .git/info/exclude, like every other
private framework file. Copilot entries use exec/args, so no shell parses the paths. Hooks are an
accident barrier: server-side branch protection remains the enforcement boundary.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

try:
    from .install import git_top, private_exclude, check_ignored, is_framework_source
except ImportError:
    from install import git_top, private_exclude, check_ignored, is_framework_source

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / 'templates' / 'hooks' / 'pretooluse_guard.py'
CAPTURE = ROOT / 'templates' / 'hooks' / 'prompt_capture.py'
STOP_GUARD = ROOT / 'templates' / 'hooks' / 'stop_guard.py'
TASK_STATUS = ROOT / 'templates' / 'hooks' / 'task_status.py'
CLAUDE_SETTINGS = Path('.claude') / 'settings.local.json'
CLAUDE_SHARED_SETTINGS = Path('.claude') / 'settings.json'
COPILOT_SETTINGS = Path('.github') / 'copilot' / 'settings.local.json'
COPILOT_SHELL_MATCHER = 'bash|powershell'
HOOK_TIMEOUT_SECONDS = 400
COMMENTS_HELP = ('The Claude guard also runs with --comments: on Bash it denies a git commit that adds a code comment, '
                 'and a PreToolUse(Write|Edit|MultiEdit|NotebookEdit) entry denies such a write before it happens. '
                 'Running the installer again updates an earlier guard entry in place.')
WRITE_MATCHER = 'Write|Edit|MultiEdit|NotebookEdit'


def _quote(value):
    value = str(value)
    if any(ch in value for ch in '"$`%'):
        raise SystemExit('Paths with quotes, $, backticks or % are not supported in hook commands: ' + value)
    return '"' + value + '"'


def commands(repo, ci_base=None, python=sys.executable):
    guard = [_quote(python), _quote(GUARD), '--framework', _quote(ROOT), '--comments']
    if ci_base:
        guard += ['--ci-base', _quote(ci_base)]
    # Interpreter + script + quoted args only: no cd/&&/env syntax for the hook shell to interpret.
    capture = [_quote(python), _quote(CAPTURE), '--repo', _quote(repo)]
    return ' '.join(guard), ' '.join(capture)


def readiness_commands(repo, python=sys.executable):
    return tuple(' '.join([_quote(python), _quote(script), '--repo', _quote(repo)]) for script in (STOP_GUARD, TASK_STATUS))


def _add(hooks, event, matcher, command, script=None):
    entries = hooks.setdefault(event, [])
    present = [h for entry in entries if (entry.get('matcher') or None) == (matcher or None) for h in entry.get('hooks', [])
               if h.get('command') == command]
    for hook in present:
        hook['timeout'] = max(hook.get('timeout', 0), HOOK_TIMEOUT_SECONDS)
    if present:
        return False
    for entry in entries:
        for hook in entry.get('hooks', []):
            if (entry.get('matcher') or None) == (matcher or None) and script and script in hook.get('command', ''):
                hook['command'] = command
                hook['timeout'] = max(hook.get('timeout', 0), HOOK_TIMEOUT_SECONDS)
                return True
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


def _add_copilot(hooks, event, entry):
    entries = hooks.setdefault(event, [])
    present = [e for e in entries if isinstance(e, dict) and e.get('exec') == entry['exec'] and e.get('args') == entry['args']]
    for hook in present:
        hook['timeoutSec'] = max(hook.get('timeoutSec', 0), HOOK_TIMEOUT_SECONDS)
    if present:
        return False
    entries.append(entry)
    return True


def _install_copilot(repo, *, ci_base, guard, prompts, python):
    path = repo / COPILOT_SETTINGS
    settings = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    if not isinstance(settings, dict) or not isinstance(settings.get('hooks', {}), dict):
        raise SystemExit('Unexpected ' + COPILOT_SETTINGS.as_posix() + ' shape; integrate hooks manually.')
    hooks = settings.setdefault('hooks', {})
    guard_entry, capture_entry = build_copilot_entries(repo, ci_base, python)
    added = []
    if guard and _add_copilot(hooks, 'preToolUse', guard_entry):
        added.append('preToolUse')
    if prompts and _add_copilot(hooks, 'userPromptSubmitted', capture_entry):
        added.append('userPromptSubmitted')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    claude = [name.as_posix() for name in (CLAUDE_SETTINGS, CLAUDE_SHARED_SETTINGS) if (repo / name).exists()
              and any(script.name in (repo / name).read_text(encoding='utf-8-sig') for script in (GUARD, CAPTURE))]
    warnings = []
    if claude:
        warnings.append('Copilot also runs the hook entries in ' + ' and '.join(claude) + ': each push check '
                        'and prompt capture runs twice, and on Windows the Claude command may not parse in '
                        'PowerShell, where a failing preToolUse hook denies the tool call. Keep one agent\'s hooks '
                        'per clone.')
    ignored = subprocess.run(['git', '-C', str(repo), 'check-ignore', '-q', COPILOT_SETTINGS.as_posix()],
                             capture_output=True).returncode == 0
    if not ignored:
        warnings.append(COPILOT_SETTINGS.as_posix() + ' holds local absolute paths and is not ignored by Git; '
                        'add it to .gitignore or .git/info/exclude.')
    return {'settings': str(path), 'added': added, 'warnings': warnings}


def install(repo, *, ci_base=None, guard=True, prompts=True, python=sys.executable, target='claude', readiness=True):
    repo = Path(repo).resolve(strict=True)
    subprocess.run(['git', '-C', str(repo), 'rev-parse', '--show-toplevel'], check=True, capture_output=True)
    if target == 'copilot':
        return _install_copilot(repo, ci_base=ci_base, guard=guard, prompts=prompts, python=python)
    path = repo / CLAUDE_SETTINGS
    settings = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    if not isinstance(settings, dict) or not isinstance(settings.get('hooks', {}), dict):
        raise SystemExit('Unexpected ' + CLAUDE_SETTINGS.as_posix() + ' shape; integrate hooks manually.')
    hooks = settings.setdefault('hooks', {})
    shared_commands = _hook_commands(repo / CLAUDE_SHARED_SETTINGS)
    if ci_base is None:
        guards = [hook.get('command', '') for entry in hooks.get('PreToolUse', [])
                  for hook in entry.get('hooks', []) if _quote(GUARD) in hook.get('command', '')]
        guards += [command for command in shared_commands if GUARD.name in command]
        bases = [re.search(r'--ci-base "([^"]+)"', command) for command in guards]
        ci_base = next((match.group(1) for match in bases if match), None)
    guard_command, capture_command = commands(repo, ci_base, python)
    added = []
    if guard and _add(hooks, 'PreToolUse', 'Bash', guard_command, _quote(GUARD)):
        added.append('PreToolUse')
    if guard and _add(hooks, 'PreToolUse', WRITE_MATCHER, guard_command, _quote(GUARD)):
        added.append('PreToolUse(' + WRITE_MATCHER + ')')
    if prompts and _add(hooks, 'UserPromptSubmit', None, capture_command):
        added.append('UserPromptSubmit')
    stop_command, status_command = readiness_commands(repo, python)
    if readiness and _add(hooks, 'Stop', None, stop_command):
        added.append('Stop')
    if readiness and _add(hooks, 'UserPromptSubmit', None, status_command):
        added.append('UserPromptSubmit (task status)')
    earlier = [script.name for script in (GUARD, CAPTURE, STOP_GUARD, TASK_STATUS)
               if any(script.name in command for command in shared_commands)]
    warnings = []
    if earlier:
        warnings.append(CLAUDE_SHARED_SETTINGS.as_posix() + ' still runs framework hooks from an earlier install ('
                        + ', '.join(earlier) + '). They duplicate the hooks this installer keeps in '
                        + CLAUDE_SETTINGS.as_posix() + ', and an older entry may keep a shorter timeout. The installer '
                        'never changes the shared file: ask the owner to remove those entries from it.')
    top = git_top(repo)
    exclude = None
    if top is not None and not is_framework_source(top):
        exclude = private_exclude(repo, [path])
        if not exclude['path'].exists() or exclude['path'].read_bytes() != exclude['data']:
            exclude['path'].parent.mkdir(parents=True, exist_ok=True)
            exclude['path'].write_bytes(exclude['data'])
        check_ignored(exclude['top'], exclude['paths'])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'settings': str(path), 'added': added, 'git_exclude': str(exclude['path']) if exclude else None,
            'warnings': warnings}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=COMMENTS_HELP)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--target', choices=('claude', 'copilot'), default='claude')
    parser.add_argument('--ci-base', help='Run ase ci-check against this base before push/PR, e.g. origin/main')
    parser.add_argument('--no-guard', action='store_true')
    parser.add_argument('--no-prompt-capture', action='store_true')
    parser.add_argument('--no-readiness-hooks', action='store_true',
                        help='Skip the Claude Stop guard and the live task status on each prompt')
    args = parser.parse_args(argv)
    print(json.dumps(install(args.repo, ci_base=args.ci_base, guard=not args.no_guard,
                             prompts=not args.no_prompt_capture, target=args.target,
                             readiness=not args.no_readiness_hooks), indent=2))


if __name__ == '__main__':
    main()
