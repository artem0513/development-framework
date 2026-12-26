import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

FRAMEWORK = Path(__file__).resolve().parents[2]
CHECK_TIMEOUT_SECONDS = 60
STATUS_LIMIT_CHARACTERS = 3000


def status(repo, event, session):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8',
           'PYTHONPATH': os.pathsep.join(filter(None, [str(FRAMEWORK), *os.environ.get('PYTHONPATH', '').split(os.pathsep)]))}
    try:
        done = subprocess.run([sys.executable, '-P', '-m', 'ase', '--repo', repo, 'task', 'open-items', '--no-gate',
                               *(['--session', session] if session else [])],
                              cwd=repo, capture_output=True, env=env, timeout=CHECK_TIMEOUT_SECONDS)
        result = json.loads(done.stdout.decode('utf-8'))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(result, dict) or result.get('status') not in {'READY', 'NOT_READY'}:
        return None
    at_start = event == 'SessionStart'
    summary = result.get('summary', []) if not session or at_start or result['status'] == 'NOT_READY' else []
    if at_start and 'others' in result:
        summary.append(result['others'])
    if not summary:
        return None
    lines = ['Live status of the managed tasks (`ase task open-items`; a task is done only when it lists nothing, and '
             'leaving Draft or claiming completion is checked against it):', *summary]
    return '\n'.join(lines)[:STATUS_LIMIT_CHARACTERS]


def project(args):
    if not args.codex:
        return args.repo
    sys.path.insert(0, str(FRAMEWORK))
    from ase.hook_status import session_project
    return session_project(args.repo)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', required=True)
    parser.add_argument('--codex', action='store_true', help='Use the project of the folder this session is in')
    args = parser.parse_args(argv)
    try:
        sent = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
        event, session = sent.get('hook_event_name', 'UserPromptSubmit'), sent.get('session_id')
    except (OSError, AttributeError, ValueError):
        event, session = 'UserPromptSubmit', None
    try:
        context = status(project(args), event, session)
    except Exception:
        context = None
    if context:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': context}}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
