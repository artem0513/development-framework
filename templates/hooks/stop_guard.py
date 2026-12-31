import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

FRAMEWORK = Path(__file__).resolve().parents[2]
COMPLETION = (r"(?:done|complete|completed|finished|ready|all set|готов[оаы]?|сделал[аи]?|сделан[оаы]?|закончил[аи]?"
              r"|закончен[оаы]?|завершил[аи]?|заверш[её]н[оаы]?|выполнил[аи]?|выполнен[оаы]?)\b")
COMPLETION_CLAIM = re.compile(r"\b" + COMPLETION, re.IGNORECASE)
REACHED = r"(?:готов[оаы]?|сделан[оаы]?|закончен[оаы]?|заверш[её]н[оаы]?|выполнен[оаы]?)\b"
NOT_YET = re.compile(r"\bпока(?:[ \t]+\w+){0,3}[ \t]+не(?:[ \t]+\w+){0,2}[ \t]+" + REACHED
                     + r"|\b(?:ещ[её](?:[ \t]+\w+){0,3}[ \t]+не|not[ \t]+yet|still[ \t]+not)(?:[ \t]+\w+){0,2}[ \t]+" + COMPLETION
                     + r"|(?:\bnot|n['’]t)(?:[ \t]+\w+){0,2}[ \t]+" + COMPLETION + r"(?:[ \t]+\w+){0,3}[ \t]+yet\b", re.IGNORECASE)
WORK = re.compile(r"\b(?:задач|работ|(?:task|work|PR|MR)\b)", re.IGNORECASE)
SENTENCE = re.compile(r"[.!?;\n]+|\b(?:но|а|хотя|but|though|while)\b", re.IGNORECASE)
NEGATION = re.compile(r"(?:\bnot(?:\s+yet)?|n't|\bне)\s+$", re.IGNORECASE)
NEGATION_WINDOW = 16
TRANSCRIPT_TAIL_BYTES = 4 * 1024 * 1024
CHECK_TIMEOUT_SECONDS = 180
SUMMARY_LINES = 40
OWN_BLOCK = 'Your last message claims the work is done'


def _claims(part):
    return any(not NEGATION.search(part[max(0, match.start() - NEGATION_WINDOW):match.start()]) for match in COMPLETION_CLAIM.finditer(part))


def claims_completion(message):
    claims, unfinished = [], []
    for sentence in SENTENCE.split(message):
        parts = re.split(r"[:,—–]+", sentence)
        unfinished += filter(NOT_YET.search, parts)
        rest = [part for part in parts if not NOT_YET.search(part)]
        claims += [" ".join(rest)] if any(map(_claims, rest)) else []
    return bool(claims) and (not any(map(WORK.search, unfinished)) or any(map(WORK.search, claims)))


def _texts(content):
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [block.get('text', '') for block in content if isinstance(block, dict) and block.get('type') == 'text']


def _newest_entries(event):
    path = event.get('transcript_path')
    if not isinstance(path, str) or not path:
        return
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - TRANSCRIPT_TAIL_BYTES))
            lines = handle.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and not entry.get('isSidechain'):
            yield entry


def last_assistant_message(event):
    message = event.get('last_assistant_message')
    if isinstance(message, str):
        return message
    texts = []
    for entry in _newest_entries(event):
        if entry.get('type') == 'user':
            break
        if entry.get('type') == 'assistant':
            texts[:0] = _texts((entry.get('message') or {}).get('content'))
    return '\n'.join(texts)


def sent_back_by_another(event):
    blocks = []
    for entry in _newest_entries(event):
        text = '\n'.join(_texts((entry.get('message') or {}).get('content'))) if entry.get('type') == 'user' else ''
        if text.startswith('Stop hook feedback'):
            blocks.append(text)
        elif text and not entry.get('isMeta'):
            break
    return bool(blocks) and not any(OWN_BLOCK in text for text in blocks)


def open_items(repo, session):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8',
           'PYTHONPATH': os.pathsep.join(filter(None, [str(FRAMEWORK), *os.environ.get('PYTHONPATH', '').split(os.pathsep)]))}
    try:
        done = subprocess.run([sys.executable, '-P', '-m', 'ase', '--repo', repo, 'task', 'open-items',
                               *(['--session', session] if session else [])],
                              cwd=repo, capture_output=True, env=env, timeout=CHECK_TIMEOUT_SECONDS)
        result = json.loads(done.stdout.decode('utf-8'))
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        result = {'error': type(error).__name__}
    status = result.get('status') if isinstance(result, dict) else None
    if status == 'READY' or (session and status != 'NOT_READY'):
        return None
    if status != 'NOT_READY':
        detail = result.get('error') if isinstance(result, dict) else result
        return (OWN_BLOCK + ', but `ase task open-items` could not check the managed tasks ('
                + str(detail)[:500] + '). Check them before calling the work done.')
    return (OWN_BLOCK + ', but a managed task still has open items:\n'
            + '\n'.join(result.get('summary', [])[:SUMMARY_LINES])
            + '\nFinish them, or say plainly which are still open (a BLOCKED result as BLOCKED) instead of calling the '
              'work done.')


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
        event = json.loads(sys.stdin.buffer.read().decode('utf-8-sig'))
    except (ValueError, AttributeError):
        return 0
    if not isinstance(event, dict) or (event.get('stop_hook_active') and not sent_back_by_another(event)):
        return 0
    if not claims_completion(last_assistant_message(event)):
        return 0
    reason = open_items(project(args), event.get('session_id'))
    if reason:
        print(json.dumps({'decision': 'block', 'reason': reason}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
