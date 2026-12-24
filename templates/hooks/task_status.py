import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

FRAMEWORK = Path(__file__).resolve().parents[2]
CHECK_TIMEOUT_SECONDS = 60
STATUS_LIMIT_CHARACTERS = 3000


def status(repo):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8',
           'PYTHONPATH': os.pathsep.join(filter(None, [str(FRAMEWORK), *os.environ.get('PYTHONPATH', '').split(os.pathsep)]))}
    try:
        done = subprocess.run([sys.executable, '-P', '-m', 'ase', '--repo', repo, 'task', 'open-items', '--no-gate'],
                              cwd=repo, capture_output=True, env=env, timeout=CHECK_TIMEOUT_SECONDS)
        result = json.loads(done.stdout.decode('utf-8'))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not isinstance(result, dict) or result.get('status') not in {'READY', 'NOT_READY'} or not result.get('summary'):
        return None
    lines = ['Live status of the managed tasks (`ase task open-items`; a task is done only when it lists nothing, and '
             'leaving Draft or claiming completion is checked against it):', *result.get('summary', [])]
    return '\n'.join(lines)[:STATUS_LIMIT_CHARACTERS]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', required=True)
    args = parser.parse_args(argv)
    try:
        event = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))['hook_event_name']
    except (OSError, AttributeError, ValueError, KeyError, TypeError):
        event = 'UserPromptSubmit'
    try:
        context = status(args.repo)
    except Exception:
        context = None
    if context:
        print(json.dumps({'hookSpecificOutput': {'hookEventName': event, 'additionalContext': context}}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
