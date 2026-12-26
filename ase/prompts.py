"""Captured owner prompts so approvals can cite a verifiable `prompt:<id>` reference.

A Claude Code UserPromptSubmit or Copilot userPromptSubmitted hook pipes each submitted prompt here. Records live in the local state
database, outside the repository. This is local reliability: a same-user process could also
write records, so it proves "this text was captured", not a separate human identity.
"""
import hashlib
from itertools import islice
import json
import os
import re

from .state import read_record, write_record, transaction, now

KIND = 'user_prompt'
PREFIX = 'prompt:'
MAX_TEXT = 20000
PROGRAM_BLOCKS = re.compile(r'(?:\s*<(system-reminder|task-notification)\b.*?</\1>)*\s*', re.DOTALL)
NOT_THE_OWNER = re.compile(r'<task-notification>|<cross-session-message|<side-sessions-event>|Another Claude session sent a message'
                           r'|\w+ \(from the session that started this one\)'
                           r'|Review the (?:current code changes \(staged, unstaged, and untracked files\) and provide prioritized findings\.\s*\Z'
                           r'|code changes (?:against the base branch|introduced by commit) .*Provide prioritized, actionable findings\.\s*\Z)')


def current_session():
    return next(filter(None, map(os.environ.get, ('CLAUDE_CODE_SESSION_ID', 'CODEX_SESSION_ID', 'CODEX_THREAD_ID'))), '')


def owner_words(text):
    return text[PROGRAM_BLOCKS.match(text).end():]


def owner_wrote(text):
    rest = owner_words(text)
    return bool(rest) and not NOT_THE_OWNER.match(rest)


def capture(store, event):
    prompt = event.get('prompt') if isinstance(event, dict) else None
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('Hook event has no prompt text')
    if event.get('agent_id') or not owner_wrote(prompt):
        return None
    digest = hashlib.sha256(prompt.encode('utf-8')).hexdigest()
    session, captured = str(event.get('session_id') or event.get('sessionId') or ''), now()
    # Each submission is its own record: a repeated "yes" later in another session is a new decision.
    key = hashlib.sha256('|'.join((session, captured, digest)).encode('utf-8')).hexdigest()[:16]
    payload = {'id': PREFIX + key, 'sha256': digest, 'session_id': session,
               'captured': captured, 'text': prompt[:MAX_TEXT], 'truncated': len(prompt) > MAX_TEXT}
    with transaction(store.db) as db:
        old = read_record(db, KIND, key)
        if old['payload']:
            return old['payload']
        write_record(db, KIND, key, payload, expected_revision=0)
    return payload


def resolve(store, ref):
    """None for a free-text reference; the captured record for `prompt:<id>`; error if unknown."""
    if not isinstance(ref, str) or not ref.startswith(PREFIX):
        return None
    record = read_record(store.db, KIND, ref[len(PREFIX):])['payload']
    if not record:
        raise ValueError('Unknown captured prompt reference ' + ref + '; run `ase prompt list`')
    if not owner_wrote(record['text']):
        raise ValueError(ref + ' was written by a program or another bot, not by the owner; cite the message the owner wrote, '
                         'from `ase prompt list`')
    return record


def recent(store, limit=20):
    rows = store.db.execute("SELECT payload FROM runtime_records WHERE kind=? ORDER BY updated DESC", (KIND,))
    records = (record for (payload,) in rows if owner_wrote((record := json.loads(payload))['text']))
    return [{key: record[key] for key in ('id', 'captured', 'session_id')} | {'excerpt': record['text'][:200]}
            for record in islice(records, limit)]
