"""Install opt-in agent hooks into ONE project: Claude Code `.claude/settings.json` or, with
`--target copilot`, the local Copilot settings `.github/copilot/settings.local.json`.

- PreToolUse (Claude `Bash`, Copilot `bash|powershell`): pretooluse_guard.py denies default-branch/force pushes,
  --no-verify and PR merges; with --ci-base it runs `ase ci-check` before push/PR creation.
- UserPromptSubmit / userPromptSubmitted: prompt_capture.py (`ase prompt capture`) records each owner prompt so
  approvals can cite `prompt:<id>`.

User-level settings are never touched. Existing project hooks are preserved; an entry that
already runs the same command is not added twice. Copilot entries use exec/args, so no shell
parses the paths. Hooks are an accident barrier: server-side branch protection remains the
enforcement boundary.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / 'templates' / 'hooks' / 'pretooluse_guard.py'
CAPTURE = ROOT / 'templates' / 'hooks' / 'prompt_capture.py'
CLAUDE_SETTINGS = Path('.claude') / 'settings.json'
COPILOT_SETTINGS = Path('.github') / 'copilot' / 'settings.local.json'
COPILOT_SHELL_MATCHER = 'bash|powershell'
HOOK_TIMEOUT_SECONDS = 200


def _quote(value):
    value = str(value)
    if any(ch in value for ch in '"$`%'):
        raise SystemExit('Paths with quotes, $, backticks or % are not supported in hook commands: ' + value)
    return '"' + value + '"'


def commands(repo, ci_base=None, python=sys.executable):
    guard = [_quote(python), _quote(GUARD), '--framework', _quote(ROOT)]
    if ci_base:
        guard += ['--ci-base', _quote(ci_base)]
    # Interpreter + script + quoted args only: no cd/&&/env syntax for the hook shell to interpret.
    capture = [_quote(python), _quote(CAPTURE), '--repo', _quote(repo)]
    return ' '.join(guard), ' '.join(capture)


def _add(hooks, event, matcher, command):
    entries = hooks.setdefault(event, [])
    if any(h.get('command') == command for entry in entries for h in entry.get('hooks', [])):
        return False
    entry = {'hooks': [{'type': 'command', 'command': command, 'timeout': HOOK_TIMEOUT_SECONDS}]}
    if matcher:
        entry['matcher'] = matcher
    entries.append(entry)
    return True


def build_copilot_entries(repo, ci_base=None, python=sys.executable):
    guard = {'type': 'command', 'exec': str(python), 'matcher': COPILOT_SHELL_MATCHER, 'timeoutSec': HOOK_TIMEOUT_SECONDS,
             'args': [str(GUARD), '--framework', str(ROOT), *(['--ci-base', ci_base] if ci_base else [])]}
    capture = {'type': 'command', 'exec': str(python), 'timeoutSec': HOOK_TIMEOUT_SECONDS,
               'args': [str(CAPTURE), '--repo', str(repo)]}
    return guard, capture


def _add_copilot(hooks, event, entry):
    entries = hooks.setdefault(event, [])
    if any(e.get('exec') == entry['exec'] and e.get('args') == entry['args'] for e in entries if isinstance(e, dict)):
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
    claude = repo / CLAUDE_SETTINGS
    warnings = []
    if claude.exists() and any(script.name in claude.read_text(encoding='utf-8-sig') for script in (GUARD, CAPTURE)):
        warnings.append('Copilot also runs the hook entries in ' + CLAUDE_SETTINGS.as_posix() + ': each push check '
                        'and prompt capture runs twice, and on Windows the Claude command may not parse in '
                        'PowerShell, where a failing preToolUse hook denies the tool call. Keep one agent\'s hooks '
                        'per clone.')
    ignored = subprocess.run(['git', '-C', str(repo), 'check-ignore', '-q', COPILOT_SETTINGS.as_posix()],
                             capture_output=True).returncode == 0
    if not ignored:
        warnings.append(COPILOT_SETTINGS.as_posix() + ' holds local absolute paths and is not ignored by Git; '
                        'add it to .gitignore or .git/info/exclude.')
    return {'settings': str(path), 'added': added, 'warnings': warnings}


def install(repo, *, ci_base=None, guard=True, prompts=True, python=sys.executable, target='claude'):
    repo = Path(repo).resolve(strict=True)
    subprocess.run(['git', '-C', str(repo), 'rev-parse', '--show-toplevel'], check=True, capture_output=True)
    if target == 'copilot':
        return _install_copilot(repo, ci_base=ci_base, guard=guard, prompts=prompts, python=python)
    path = repo / CLAUDE_SETTINGS
    settings = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
    if not isinstance(settings, dict) or not isinstance(settings.get('hooks', {}), dict):
        raise SystemExit('Unexpected ' + CLAUDE_SETTINGS.as_posix() + ' shape; integrate hooks manually.')
    hooks = settings.setdefault('hooks', {})
    guard_command, capture_command = commands(repo, ci_base, python)
    added = []
    if guard and _add(hooks, 'PreToolUse', 'Bash', guard_command):
        added.append('PreToolUse')
    if prompts and _add(hooks, 'UserPromptSubmit', None, capture_command):
        added.append('UserPromptSubmit')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return {'settings': str(path), 'added': added}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--target', choices=('claude', 'copilot'), default='claude')
    parser.add_argument('--ci-base', help='Run ase ci-check against this base before push/PR, e.g. origin/main')
    parser.add_argument('--no-guard', action='store_true')
    parser.add_argument('--no-prompt-capture', action='store_true')
    args = parser.parse_args(argv)
    print(json.dumps(install(args.repo, ci_base=args.ci_base, guard=not args.no_guard,
                             prompts=not args.no_prompt_capture, target=args.target), indent=2))


if __name__ == '__main__':
    main()
