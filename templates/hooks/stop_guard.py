import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

FRAMEWORK = Path(__file__).resolve().parents[2]
COMPLETION_CLAIM = re.compile(r"\b(?:done|complete|completed|finished|ready|all set|готов[оаы]?|сделал[аи]?|сделан[оаы]?"
                              r"|закончил[аи]?|закончен[оаы]?|завершил[аи]?|заверш[её]н[оаы]?|выполнил[аи]?"
                              r"|выполнен[оаы]?)\b", re.IGNORECASE)
NEGATION = re.compile(r"(?:\bnot(?:\s+yet)?|n't|\bне)\s+$", re.IGNORECASE)
NEGATION_WINDOW = 16
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
CHECK_TIMEOUT_SECONDS = 180
SUMMARY_LINES = 40


def claims_completion(message):
    return any(not NEGATION.search(message[max(0, match.start() - NEGATION_WINDOW):match.start()])
               for match in COMPLETION_CLAIM.finditer(message))


def _texts(content):
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [block.get('text', '') for block in content if isinstance(block, dict) and block.get('type') == 'text']


def last_assistant_message(event):
    message = event.get('last_assistant_message')
    if isinstance(message, str):
        return message
    path = event.get('transcript_path')
    if not isinstance(path, str) or not path:
        return ''
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - TRANSCRIPT_TAIL_BYTES))
            lines = handle.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return ''
    texts = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get('isSidechain'):
            continue
        if entry.get('type') == 'user':
            break
        if entry.get('type') == 'assistant':
            texts[:0] = _texts((entry.get('message') or {}).get('content'))
    return '\n'.join(texts)


def open_items(repo):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8',
           'PYTHONPATH': os.pathsep.join(filter(None, [str(FRAMEWORK), *os.environ.get('PYTHONPATH', '').split(os.pathsep)]))}
    try:
        done = subprocess.run([sys.executable, '-P', '-m', 'ase', '--repo', repo, 'task', 'open-items'], cwd=repo,
                              capture_output=True, env=env, timeout=CHECK_TIMEOUT_SECONDS)
        result = json.loads(done.stdout.decode('utf-8'))
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        result = {'error': type(error).__name__}
    status = result.get('status') if isinstance(result, dict) else None
    if status == 'READY':
        return None
    if status != 'NOT_READY':
        detail = result.get('error') if isinstance(result, dict) else result
        return ('Your last message claims the work is done, but `ase task open-items` could not check the managed tasks ('
                + str(detail)[:500] + '). Check them before calling the work done.')
    return ('Your last message claims the work is done, but a managed task still has open items:\n'
            + '\n'.join(result.get('summary', [])[:SUMMARY_LINES])
            + '\nFinish them, or say plainly which are still open (a BLOCKED result as BLOCKED) instead of calling the '
              'work done.')


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', required=True)
    args = parser.parse_args(argv)
    try:
        event = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
    except (ValueError, AttributeError):
        return 0
    if not isinstance(event, dict) or event.get('stop_hook_active'):
        return 0
    if not claims_completion(last_assistant_message(event)):
        return 0
    reason = open_items(args.repo)
    if reason:
        print(json.dumps({'decision': 'block', 'reason': reason}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
