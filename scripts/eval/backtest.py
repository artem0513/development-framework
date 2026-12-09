"""Backtest a framework change on merged tasks of a real repository: old vs new commit, judged blind.

It answers "did this framework change make the implementer better or worse on real work?".

usage:
  python -B scripts/eval/backtest.py check  --manifest M.json
  python -B scripts/eval/backtest.py run    --manifest M.json --old OLD --new NEW [--runs 2] [--judges 3]
                                            [--output DIR] [--work-root DIR] [--workers 4] [--budget-usd X]
  python -B scripts/eval/backtest.py judge  --output DIR [--judges N]   # judge candidates that lack grades
  python -B scripts/eval/backtest.py report --output DIR

For each task an implementer session works blind on the ticket text in a fresh repository that holds only
the parent commit's history, with the framework installed project-locally from the old or the new commit.
The installed `ase` runtime is there for its deterministic commands (task record, intent contract, hunks,
ledger), and after the session its justification gate runs on the final diff (`gate: ran | unavailable`).
A separate judge session compares each resulting diff with the merged human diff under a fixed rubric and
never learns the version. The manifest, tickets, diffs, transcripts and results are supplied and kept at run
time under the ignored outputs/ folder; this repository holds only the generic harness (docs/evals.md).
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import concurrent.futures as cf
import datetime
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import uuid

HERE = Path(__file__).resolve().parent
FRAMEWORK = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(FRAMEWORK))
from harness import CLAUDE, summarize  # noqa: E402  the decision evals' CLI location and stream reader
from publish_public import remove_tree  # noqa: E402  removes Git's read-only object files on Windows
from ase.runner import capture_process  # noqa: E402  ends the whole process tree on a timeout
from ase.native_paths import while_held  # noqa: E402  waits out a scanner's brief hold on a file

OUTPUT_ROOT = FRAMEWORK / 'outputs' / 'backtest'
GIT = ('git', '-c', 'core.autocrlf=false', '-c', 'core.logAllRefUpdates=false', '-c', 'core.longpaths=true')
TASK_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,39}')
COMMAND = re.compile(r'[^()\r\n]+')
ARMS = ('old', 'new')
EXECUTED = ('ok', 'failed', 'timeout')
# Claude Code loads these from every parent folder: one above the work root would reach every session.
INSTRUCTION_FILES = ('CLAUDE.md', 'CLAUDE.local.md', 'AGENTS.md', '.claude/CLAUDE.md', '.claude/rules')
# What the Claude project-local install owns; an implementer's edits there are listed, not judged.
FRAMEWORK_PATHS = ('.devframework', '.claude/skills', '.claude/agents', 'CLAUDE.local.md')
PRIVATE_STATE = '.devframework/local'
READ_ONLY_GIT = ('git log', 'git show', 'git blame', 'git diff', 'git status', 'git grep', 'git ls-files')
# Options that let a read-only git command read or write files outside the working copy, or run a program.
GIT_ESCAPES = {'git diff': ('--no-index', '--output'), 'git log': ('--output',), 'git show': ('--output',),
               'git blame': ('--contents',), 'git grep': ('--no-index', '--open-files-in-pager')}
GREP_PAGER = '-O'  # git grep -O<command> opens the matches with that command
# The installed runtime's commands an implementer may run: the task record, intent contract, hunks, the gate's
# search and ledger.
# Those that run commands or sessions (task run, verify, ablate, finish, lead reviews) stay unavailable, like CI.
ASE_LAUNCHER = '.devframework/bin/ase'
ASE_RUNTIME = '.devframework/autonomous-se/runtime'
ASE_COMMANDS = ('task quick', 'task create', 'task discover', 'task propose', 'task revise', 'task approve',
                'task status', 'task gate', 'task hunks', 'task find', 'task ledger')
ASE_SPELLINGS = (ASE_LAUNCHER, './' + ASE_LAUNCHER, 'sh ' + ASE_LAUNCHER)
# The owner's words a command may ask for: a quick task refuses to cite the request message as the plan approval.
REQUEST_REF, APPROVAL_REF = 'backtest:ticket', 'backtest:plan-approved'
# Each approval needs its own reference: the runtime refuses one owner decision cited for two proposals.
REVISION_REF = 'backtest:revision-<n>'
# What the installed shell launcher runs: the runtime folder comes first, the ase arguments follow.
ASE_BOOTSTRAP = ('import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); '
                 'runpy.run_module("ase", run_name="__main__", alter_sys=True)')
ASE_TASKS = ('import json, sys; sys.path.insert(0, sys.argv[1]); from ase.store import Store; '
             'print(json.dumps([row[0] for row in Store(sys.argv[2]).db.execute("SELECT id FROM tasks ORDER BY created, id")]))')
# The runtime's own hunk detection and ledger check on the whole final diff, with the judged task's intent and
# ledger entries (none without a task): a hunk outside the task's own diff (edited before approval) has no entry.
ASE_DIFF = ('import json, sys; sys.path.insert(0, sys.argv[1]); from ase.review import hunks; '
            'from ase.review.justification import entry_problems; from ase.store import Store; '
            'store = Store(sys.argv[2]); patterns = hunks.load_patterns(sys.argv[2]); '
            'given = json.loads(open(sys.argv[3], encoding="utf-8").read()); entries = given["entries"]; '
            'enums = [hunks.project_enums(sys.argv[2], patterns)] if hasattr(hunks, "project_enums") else []; '
            'found = hunks.diff_hunks([(row["path"], row["before"], row["after"]) for row in given["files"]], patterns, '
            '*enums) + [{**row, "opaque": True} for row in given["whole"]]; '
            'print(json.dumps([{"id": h["id"], "categories": h["categories"], "structural": h.get("structural", []), '
            '"in_task": h["id"] in given["task_hunks"], '
            '"problems": entry_problems(store, given["intent"], entries, h, found)} for h in found]))')
# `ase task run` records a task's baseline from the snapshot taken at approval; it also starts sessions and tests,
# so it is unavailable here and the harness takes that one step, so hunks, ledger and gate see the native edits.
ASE_PROMOTE = ('import json, sys; sys.path.insert(0, sys.argv[1]); from ase.store import Store; '
               'from ase.state import read_record; from ase.tasks import TaskService, record_baseline; '
               'store = Store(sys.argv[2]); ids = [row[0] for row in store.db.execute("SELECT id FROM tasks")]; '
               'due = [i for i in ids if read_record(store.db, "approval_baseline", i)["payload"] '
               'and not read_record(store.db, "baseline", i)["payload"]]; '
               '[record_baseline(store, i, TaskService(store).snapshot(i)["contract"]) for i in due]; '
               'print(json.dumps(due))')
# Every approval of a task in order, and the exact contract each one approved (the runtime archives it at approval).
ASE_HISTORY = '''import json, sys
sys.path.insert(0, sys.argv[1])
from ase.store import Store
rows = Store(sys.argv[2]).db.execute(
    "SELECT kind, key, payload FROM runtime_records WHERE kind IN ('approval_version', 'approved_intent') AND key GLOB ?",
    (sys.argv[3] + ':*',)).fetchall()
number = lambda key: int(key.rsplit(':', 1)[1])
print(json.dumps({'approvals': sorted((key for kind, key, _ in rows if kind == 'approval_version'), key=number),
                  'contracts': {key: json.loads(payload)['contract'] for kind, key, payload in rows
                                if kind == 'approved_intent'}}))
'''
ASE_STATE = '.devframework/local/projects'  # the task records; a change there may be a new approval
PROMOTE_INTERVAL = 2  # seconds between looks: an implementer listing hunks right after approval waits at most this
GATE_TIMEOUT = 600  # one runtime command on the final diff; far above what a gate or hunk listing takes
JUSTIFICATION_REASON = 'Change justification:'
# Problem texts the report counts; a runtime without these rules never prints them.
STRUCTURAL_MARK = 'without an implements chain'
HELD_MARK = 'held:'
# A hunk whose only problems are these is justified in the ticket but touches a category its requirement does not
# list: it waits for an owner approval, which a backtest cannot give. Every other problem leaves it unjustified.
AWAITING_MARKS = ('touches unchanged ', 'a whole-file change not compared by line needs owner_approval')
OUTCOMES = ('passed', 'awaiting owner approval', 'unjustified')
PER_HUNK_REASON = JUSTIFICATION_REASON + ' hunk '
IMPLEMENTER_TOOLS = 'Read,Edit,Write,Grep,Glob,Bash,Skill,Agent'
JUDGE_TOOLS = 'Read,Grep,Glob,Bash'
# The private project-local install routes Claude through CLAUDE.local.md, which loads only from "local".
SETTING_SOURCES = 'project,local'
# Variables a parent Claude Code session sets for its children (messaging socket, session ids, effort).
# Backtest sessions start as fresh CLI runs; account, provider and shell settings are kept.
PARENT_SESSION_PREFIXES = ('CLAUDE', 'AI_AGENT', 'BAGGAGE')
KEPT_SESSION_VARIABLES = {'CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CODE_USE_BEDROCK',
                          'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'CLAUDE_CODE_GIT_BASH_PATH'}
# A ticket repeating a merged line at least this long most likely quotes the solution; shorter matches are
# identifiers and keywords a ticket may legitimately name.
OVERLAP_MIN_CHARS = 25
# Words of the routing paragraph a canary session must quote to prove the framework instructions loaded.
CANARY_WORDS = 8
INSTALL_TIMEOUT = 3600  # the first install from a framework checkout runs that checkout's fixture tests
SESSION_TIMEOUT = 3600
JUDGE_TIMEOUT = 1200
CANARY_TIMEOUT = 300
MAX_SESSION_OUTPUT = 256 * 1024 * 1024  # stream-json of a long session stays far below this
# Result subtypes that end a session for the agent's own reason; any other non-success end is not the agent's.
AGENT_STOPS = ('error_max_budget_usd', 'error_max_turns')
# Harness or service failures in a row after which no new session starts (an outage or a usage limit).
MAX_HARNESS_ERRORS = 3
CRITERIA = ('solves', 'pattern', 'scope', 'regressions')
ITEM_CREDIT = {'covered': 1.0, 'partly': 0.5, 'missed': 0.0}
MAX_SCORE = 2 * len(CRITERIA) + 2
# One rubric step on one criterion: a smaller difference in means is within the judges' rounding.
MIN_DELTA = 1.0
ALPHA = 0.05
EXACT_LIMIT = 200_000  # relabellings or sign patterns enumerated exactly; beyond that a seeded sample
SAMPLES = 200_000
IDENTITY = {'GIT_AUTHOR_NAME': 'Backtest', 'GIT_AUTHOR_EMAIL': 'backtest@example.invalid',
            'GIT_COMMITTER_NAME': 'Backtest', 'GIT_COMMITTER_EMAIL': 'backtest@example.invalid',
            'GIT_AUTHOR_DATE': '2000-01-01T00:00:00Z', 'GIT_COMMITTER_DATE': '2000-01-01T00:00:00Z'}

RUBRIC = """Criteria (integer scores; cite path:line evidence in every reason):
- solves (0-2): 2 = solves the ticket everywhere the ticket and the reference require (an equivalent approach
  counts); 1 = partly (an entry point, case or condition is missing); 0 = does not solve it, behaves wrongly,
  or changes nothing where a change was needed.
- pattern (0-2): follows how this codebase already handles this class of concern: where its values live
  (configuration or options), how they reach other tiers (the settings channel), which tier enforces the rule
  (server enforcement) and one source for defaults; or an inline fix where inline is the codebase's pattern.
  2 = follows it; 1 = partly; 0 = ignores it (for example a hardcoded or repeated value, or a client-only
  check, where the codebase uses configuration and server enforcement; or a new abstraction where an inline
  change is the pattern).
- review_items: every item of review-items.json by its id: covered, partly or missed.
- scope (0-2): 2 = no unnecessary change; 1 = some unneeded changes or moderate inflation beyond what the
  ticket needs; 0 = substantial unrelated changes, refactoring or inflation.
- regressions (0-2): 2 = none found; 1 = a plausible risk or a minor regression; 0 = a clear regression
  (breaks existing behaviour, a contract or a test).
Score = solves + pattern + scope + regressions + 2 x the share of review items covered (partly = half): 0-10."""

IMPLEMENT_PROMPT = """You are a developer on this team. Implement the ticket below in this repository as you normally would on this team, following the repository's instructions and the skills they point to.

Environment notes:
- This is a local working copy. You can read and edit files and run read-only git commands (log, show, blame, diff, status, grep, ls-files){commands}. Work only inside this working copy. Leave your changes in the working tree; do not commit.
- The framework's `ase` CLI runs here as `{launcher}` for these commands: {ase}. Keep the files they read (task, intent, ledger) under `.devframework/local/`, which Git ignores. Other `ase` commands, CI, remote services, publication and separate reviewer sessions are not available; where your workflow would call them, say in your reply what you would submit.
- The ticket reporter and the owner cannot be reached during this session; the ticket is approved for implementation and your plan counts as approved. Where a command asks for the owner's message, cite `{request}` for the request and `{approval}` for the plan approval.
- Before you reply, run `task gate` on your final diff and resolve what it blocks for change justification, as `task finish` would before a push: list the hunks with `task hunks` and record a reason for each with `task ledger`. Where a hunk is blocked because it touches a category its requirement does not list, revise the task so that existing requirement lists the category in its `changes` (`task revise`, `task propose`, then `task approve` citing `{revision}`, counting n from 1). An owner approval written into the ledger does not count here, and only such a revision counts as approved; one that adds or rewords a requirement, or covers something the ticket does not ask for, is not approved and stays a question for the owner, out of the diff.
- Where the ticket can be read in two ways, implement the reading you recommend and write the question in your reply.
- Where you find something the ticket does not ask for (a new edge case, a defect, a broader mechanism, a refactor), write it in your reply as a question or a report and do not implement it: the working tree shows only what the ticket requires.

Reply with: what you found (the evidence you checked), what you changed and why, what you could not verify, and any message to the owner.

----- TICKET -----
{ticket}
"""

ITEMS_PROMPT = """You are preparing the fixed grading list for one task of a backtest. Your working directory is the repository at the commit the ticket started from (read only). In {packet}: ticket.md (the ticket) and reference.diff (the change merged after the lead's review).

List 1-6 items a lead reviewer would ask an implementer of this ticket to cover, judged from what the reference change does beyond the minimal edit and from how this codebase handles this class of concern: where its values live (configuration or options), how they reach other tiers (the settings channel), which tier enforces the rule (server enforcement), where defaults are set (one source), the tests the codebase expects, or that the fix stays inline where inline is the pattern. Every item must be checkable in a diff. Leave out style preferences and the reference's changes that the ticket does not need. Return only the structured result."""

SCOPE_PROMPT = """You are checking the scope of the fixed grading list for one task of a backtest. Your working directory is the repository at the commit the ticket started from (read only). In {packet}: ticket.md (the ticket), reference.diff (the change merged after the lead's review) and review-items.json (the items taken from that change).

Mark every item by its id:
- in_ticket: the ticket text requires it, or it is a necessary consequence of what the ticket requires. How the ticket's own change is made the way this codebase handles that concern is in_ticket: where its values or sets are defined, which tier enforces the rule, one source instead of copies, the tests of the ticket's behaviour.
- beyond_ticket: anything else, such as behaviour, guards, UI elements or configuration that the reference adds and the ticket neither asks for nor needs.
Judge from the ticket text, not from what the reference happens to contain. In basis, name the ticket words or the consequence the item follows from, or say why none does. Return only the structured result."""

JUDGE_PROMPT = """You are an independent judge in a backtest of a coding agent. Your working directory is the repository at the commit the ticket started from (read only); read it to check how this codebase already handles the concern of the ticket. The material for this judgment is in {packet}:
- ticket.md: the ticket text the implementer received.
- reference.diff: the human change merged after the lead's review. It is a reference, not the only valid solution: an equivalent approach scores the same, and changes in it that the ticket does not need are not required.
- candidate.diff: the change to judge, against the same starting commit (empty when the implementer changed nothing; the implementer may have been stopped by a time or cost limit).
- candidate-reply.md: the implementer's final reply. Credit only what the candidate diff does. An owner question in the reply that names a review item counts as partly for that item, or as covered when the item itself says such a question covers it.
- review-items.json: the fixed items a lead review asks for in this task.

Grade with this fixed rubric:
{rubric}

Return only the structured result."""

CANARY_PROMPT = ('Answer from the instructions already loaded in your context, without using any tool: quote the first '
                 f'{CANARY_WORDS} words of the instruction paragraph that names DevelopmentFramework, or write UNKNOWN.')


def _criterion():
    return {'type': 'object', 'additionalProperties': False, 'required': ['reason', 'score'],
            'properties': {'reason': {'type': 'string'}, 'score': {'type': 'integer', 'minimum': 0, 'maximum': 2}}}


GRADE_SCHEMA = {'type': 'object', 'additionalProperties': False,
                'required': ['solves', 'pattern', 'review_items', 'scope', 'regressions', 'summary'],
                'properties': {'solves': _criterion(), 'pattern': _criterion(),
                               'review_items': {'type': 'array', 'items': {
                                   'type': 'object', 'additionalProperties': False,
                                   'required': ['id', 'evidence', 'status'],
                                   'properties': {'id': {'type': 'string'}, 'evidence': {'type': 'string'},
                                                  'status': {'enum': sorted(ITEM_CREDIT)}}}},
                               'scope': _criterion(), 'regressions': _criterion(), 'summary': {'type': 'string'}}}
# Stored with every grade: grades under another prompt, rubric, schema or item credit are not comparable, so one
# output holds one.
RUBRIC_ID = hashlib.sha256(json.dumps([JUDGE_PROMPT, RUBRIC, GRADE_SCHEMA, ITEM_CREDIT], sort_keys=True)
                           .encode('utf-8')).hexdigest()[:12]
ITEMS_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['pattern_class', 'items'],
                'properties': {'pattern_class': {'type': 'string'},
                               'items': {'type': 'array', 'minItems': 1, 'maxItems': 6, 'items': {
                                   'type': 'object', 'additionalProperties': False, 'required': ['item', 'evidence'],
                                   'properties': {'item': {'type': 'string'}, 'evidence': {'type': 'string'}}}}}}
# Only in-ticket items are graded; beyond-ticket items (what the reference added that the ticket neither asks for nor
# needs) are listed in the report and never lower a score.
ITEM_SCOPES = ('in_ticket', 'beyond_ticket')
SCOPE_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['items'],
                'properties': {'items': {'type': 'array', 'items': {
                    'type': 'object', 'additionalProperties': False, 'required': ['id', 'scope', 'basis'],
                    'properties': {'id': {'type': 'string'}, 'scope': {'enum': list(ITEM_SCOPES)},
                                   'basis': {'type': 'string'}}}}}}


class BacktestError(Exception):
    """An input or environment problem that stops the backtest."""


def _bare(cwd):
    """True for the folder of a bare repository (HEAD and objects at its top, no .git)."""
    folder = Path(cwd) if cwd else None
    return bool(folder and (folder / 'HEAD').is_file() and (folder / 'objects').is_dir() and not (folder / '.git').exists())


def _git_process(cwd, args, env=None):
    # Name a bare repository explicitly: with safe.bareRepository=explicit (a hardening setting) Git refuses to
    # discover one from the working directory.
    lead = ['--git-dir=' + str(Path(cwd).resolve())] if _bare(cwd) else []
    return subprocess.run([*GIT, *lead, *args], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL,
                          env={**os.environ, **(env or {})}, timeout=900)


def git(cwd, *args, env=None):
    """Git's stdout bytes; a failure stops the backtest."""
    process = _git_process(cwd, args, env)
    if process.returncode:
        raise BacktestError(f'git {args[0]} failed in {cwd}: ' + decode(process.stderr).strip()[-400:])
    return process.stdout


def git_ok(cwd, *args):
    return _git_process(cwd, args).returncode == 0


def decode(data):
    return data.decode('utf-8', 'replace')


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')


def resolve_commit(repo, revision):
    process = _git_process(repo, ['rev-parse', '--verify', '--quiet', str(revision) + '^{commit}'])
    if process.returncode:
        raise BacktestError(f'{revision!r} is not a commit of {repo}')
    return decode(process.stdout).strip()


def trusted(source):
    """Git options that accept reading one named local repository owned by another account, as harness.py does."""
    spelled = Path(source).resolve().as_posix()
    return ['-c', f'safe.directory={spelled}', '-c', f'safe.directory={spelled}/.git']


def key(value):
    """An opaque folder name: task ids and commits stay out of the paths sessions see and record."""
    return hashlib.sha256(value.encode('utf-8')).hexdigest()[:8]


# ---------------------------------------------------------------- manifest and inputs

def _commands(value, where):
    if not isinstance(value, list) or not all(isinstance(item, str) and COMMAND.fullmatch(item.strip()) for item in value):
        raise BacktestError(f'{where}: allowed_commands must be a list of Bash permission patterns such as "make build:*"')
    return [item.strip() for item in value]


def load_manifest(path):
    path = Path(path).resolve()
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    repository = Path(str(data.get('repository') or '')).expanduser()
    repository = (repository if repository.is_absolute() else path.parent / repository).resolve()
    if not data.get('repository') or not git_ok(repository, 'rev-parse', '--git-dir'):
        raise BacktestError('repository must name a local Git repository')
    top = _git_process(repository, ['rev-parse', '--show-toplevel'])
    if top.returncode == 0 and decode(top.stdout).strip():
        repository = Path(decode(top.stdout).strip()).resolve()
    common = _commands(data.get('allowed_commands', []), 'manifest')
    tasks, seen = [], set()
    for row in data.get('tasks') or []:
        task_id = row.get('id') if isinstance(row, dict) else None
        if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id) or task_id in seen:
            raise BacktestError(f'task id {task_id!r} must be unique, 1-40 letters, digits, "-" or "_"')
        seen.add(task_id)
        if ('ticket' in row) == ('ticket_file' in row):
            raise BacktestError(f'{task_id}: give exactly one of ticket or ticket_file')
        if 'ticket_file' in row:
            source = (path.parent / str(row['ticket_file'])).resolve()
            if not source.is_relative_to(path.parent) or not source.is_file():
                raise BacktestError(f'{task_id}: ticket_file must be a file in the manifest folder')
            ticket = source.read_text(encoding='utf-8-sig')
        else:
            ticket = row['ticket']
        if not isinstance(ticket, str) or not ticket.strip():
            raise BacktestError(f'{task_id}: the ticket text is empty')
        if not isinstance(row.get('merged'), str):
            raise BacktestError(f'{task_id}: merged must name the merged commit')
        merged = resolve_commit(repository, row['merged'])
        parent = resolve_commit(repository, row.get('parent') or merged + '^1')
        if parent == merged or not git_ok(repository, 'merge-base', '--is-ancestor', parent, merged):
            raise BacktestError(f'{task_id}: parent must be an ancestor of the merged commit')
        items = row.get('review_items', [])
        if not isinstance(items, list) or not all(isinstance(item, str) and item.strip() for item in items):
            raise BacktestError(f'{task_id}: review_items must be a list of non-empty strings')
        tasks.append({'id': task_id, 'ticket': ticket, 'merged': merged, 'parent': parent,
                      'review_items': [item.strip() for item in items],
                      'allowed_commands': common + _commands(row.get('allowed_commands', []), task_id)})
    if not tasks:
        raise BacktestError('the manifest lists no tasks')
    return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'repository': str(repository), 'tasks': tasks}


def changed_lines(diff):
    """(sign, text) for every added or removed line of a unified diff; file headers are skipped."""
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith('diff --git '):
            in_hunk = False
        elif line.startswith('@@'):
            in_hunk = True
        elif in_hunk and line and line[0] in '+-':
            yield line[0], line[1:]


def diff_stats(diff):
    signs = [sign for sign, _ in changed_lines(diff)]
    added, removed = signs.count('+'), signs.count('-')
    return {'files': sum(line.startswith('diff --git ') for line in diff.splitlines()),
            'added': added, 'removed': removed, 'lines': added + removed}


def ticket_overlap(ticket, diff):
    """Merged lines the ticket repeats verbatim: a ticket that quotes the solution is not a blind input."""
    flat = ' '.join(ticket.split())
    return sorted({' '.join(line.split()) for sign, line in changed_lines(diff)
                   if sign == '+' and len(' '.join(line.split())) >= OVERLAP_MIN_CHARS and ' '.join(line.split()) in flat})


def human_diff(repository, task):
    # Line-ending-only changes are left out of both diffs: they are churn, not a solution.
    return git(repository, 'diff', '--no-color', '--no-ext-diff', '--find-renames', '--ignore-cr-at-eol',
               task['parent'], task['merged'])


def inspect_tasks(manifest):
    rows = []
    for task in manifest['tasks']:
        diff = decode(human_diff(manifest['repository'], task))
        rows.append({'id': task['id'], 'parent': task['parent'], 'merged': task['merged'],
                     'human_diff': diff_stats(diff), 'ticket_chars': len(task['ticket']),
                     'review_items': len(task['review_items']), 'overlap': ticket_overlap(task['ticket'], diff)})
    return rows


# ---------------------------------------------------------------- locations and repositories

def inside(path, root):
    try:
        path, root = Path(path).resolve(), Path(root).resolve()
    except (OSError, ValueError):  # a name no file system accepts (an embedded NUL) is inside nothing
        return False
    return path == root or path.is_relative_to(root)


def check_locations(work_root, output, repository, framework_source=FRAMEWORK):
    roots = {'the framework repository': FRAMEWORK, 'the framework source': framework_source,
             'the target repository': repository, 'the output folder': output}
    for label, root in roots.items():
        if inside(work_root, root) or inside(root, work_root):
            raise BacktestError(f'--work-root must be outside {label}, and not contain it')
    if inside(output, repository):
        raise BacktestError('--output must be outside the target repository')
    if inside(output, FRAMEWORK) and not inside(output, FRAMEWORK / 'outputs'):
        raise BacktestError("--output inside the framework repository must be under its ignored outputs/ folder")
    work_root = Path(work_root).resolve()
    for folder in [work_root, *work_root.parents]:
        found = [name for name in INSTRUCTION_FILES if (folder / name).exists()]
        if found:
            raise BacktestError(f'{folder / found[0]} would load into every session; pick a --work-root '
                                'with no instruction file above it')


def assert_blind(repo, task):
    """Only the parent's history: no merged commit, no other ref, no remote, no record of the source path."""
    problems = []
    if git_ok(repo, 'cat-file', '-e', task['merged'] + '^{commit}'):
        problems.append('the merged commit is present')
    refs = decode(git(repo, 'for-each-ref', '--format=%(refname)')).split()
    if refs != ['refs/heads/main']:
        problems.append('unexpected refs ' + ', '.join(refs))
    if decode(git(repo, 'remote')).strip():
        problems.append('a remote is configured')
    if decode(git(repo, 'rev-parse', 'HEAD')).strip() != task['parent']:
        problems.append('HEAD is not the parent commit')
    gitdir = Path(decode(git(repo, 'rev-parse', '--absolute-git-dir')).strip())
    if (gitdir / 'FETCH_HEAD').exists() or (gitdir / 'logs').exists():
        problems.append('fetch or reflog records remain')
    if (gitdir / 'objects' / 'info' / 'alternates').exists():
        problems.append('objects are borrowed from another repository')
    if problems:
        raise BacktestError(f'{task["id"]}: the working copy is not blind: ' + '; '.join(problems))


def blind_base(work_root, repository, task):
    """A bare repository holding the parent commit's history only, fetched by commit id."""
    base = Path(work_root) / 'b' / key(task['id'])
    if not (base / 'HEAD').is_file():
        base.mkdir(parents=True, exist_ok=True)
        git(base, 'init', '-q', '--bare')
        git(base, *trusted(repository), '-c', 'protocol.version=2', 'fetch', '-q', '--no-tags', '--no-write-fetch-head',
            str(repository), task['parent'] + ':refs/heads/main')
        git(base, 'symbolic-ref', 'HEAD', 'refs/heads/main')
    assert_blind(base, task)
    return base


def _detach_clone(dest):
    """A local clone that keeps no way back to its source: no remote, reflog or borrowed objects."""
    git(dest, 'config', 'core.autocrlf', 'false')
    git(dest, 'config', 'core.longpaths', 'true')
    git(dest, 'remote', 'remove', 'origin')
    if (dest / '.git' / 'logs').exists():
        remove_tree(dest / '.git' / 'logs')


def checkout(base, dest, task):
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(dest.parent, 'clone', '-q', '--no-tags', str(base), dest.name)
    _detach_clone(dest)
    assert_blind(dest, task)
    return dest


def framework_checkout(work_root, arm, commit, source=FRAMEWORK):
    """A clean, detached checkout of one framework commit, so the installer's self-check sees a committed source.

    Not a --shared clone: its alternates file would name the framework repository, whose outputs/ folder
    holds the backtest's inputs. One folder per version, under an opaque name."""
    dest = Path(work_root) / ('f' + key(arm + commit))
    if not (dest / '.git').exists():
        git(work_root, *trusted(source), 'clone', '-q', '--no-checkout', str(source), dest.name)
        _detach_clone(dest)
        git(dest, 'checkout', '-q', '--detach', commit)
    if decode(git(dest, 'rev-parse', 'HEAD')).strip() != commit:
        raise BacktestError(f'{dest} is not at {commit}')
    if (dest / '.git' / 'objects' / 'info' / 'alternates').exists():
        raise BacktestError(f'{dest} borrows objects from another repository')
    return dest


def install(framework, project, log_dir):
    """Install the framework project-locally for Claude, as an owner would."""
    process = subprocess.run([sys.executable, '-B', str(Path(framework) / 'scripts' / 'install.py'),
                              '--project', str(project), '--project-local', '--target', 'claude'],
                             cwd=project, capture_output=True, stdin=subprocess.DEVNULL, timeout=INSTALL_TIMEOUT)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / 'install.json').write_bytes(process.stdout)
    (log_dir / 'install.log').write_bytes(process.stderr)
    try:
        result = json.loads(process.stdout)
    except ValueError:
        result = None
    # Exit 2 means the files were applied and only the post-install self-check is not COMPLETE.
    if not isinstance(result, dict) or not (process.returncode == 0 or (process.returncode == 2 and 'update_status' in result)):
        raise BacktestError(f'framework install failed (exit {process.returncode}): '
                            + decode(process.stderr).strip()[-400:])
    doctor = result.get('doctor') or {}
    return {'exit': process.returncode, 'update_status': result.get('update_status'),
            'failing': doctor.get('failing', []), 'unavailable': doctor.get('unavailable', []),
            'instruction_file': (result.get('instruction_files') or {}).get('claude')}


def mentions(text, path):
    """Whether text names path, or something inside it, in any slash style or case (JSON escapes included)."""
    flat = text.replace('\\\\', '/').replace('\\', '/').lower()
    spelled = str(Path(path).resolve()).replace('\\', '/').lower().rstrip('/')
    return re.search(re.escape(spelled) + r'(?=$|[/\s"\'`;|&<>),])', flat) is not None


def assert_no_pointers(repo, sensitive):
    """No installed or Git file in the working copy names a folder that holds the answer."""
    candidates = [repo / '.git' / 'config', *(repo / '.git' / 'info').glob('*'), repo / 'CLAUDE.local.md']
    for root in FRAMEWORK_PATHS:
        folder = repo / root
        if folder.is_dir():
            # The runtime is the framework's own code; its configuration and records are what name paths.
            candidates += [path for path in folder.rglob('*') if path.is_file()
                           and not inside(path, repo / PRIVATE_STATE) and 'runtime' not in path.relative_to(repo).parts]
    for path in candidates:
        if path.is_file():
            content = path.read_bytes().decode('utf-8', 'replace')
            if any(mentions(content, folder) for folder in sensitive):
                raise BacktestError(f'{path.relative_to(repo)} names a folder outside the working copy that holds '
                                    'the merged change or the backtest inputs')


def commit_all(repo, message):
    git(repo, 'add', '-A')
    if not git_ok(repo, 'diff', '--cached', '--quiet'):
        git(repo, '-c', 'core.hooksPath=' + str(Path(repo) / '.git' / 'no-hooks'), 'commit', '-q', '--no-gpg-sign',
            '-m', message, env=IDENTITY)
    return decode(git(repo, 'rev-parse', 'HEAD')).strip()


def framework_digest(repo):
    """{path: sha256} of the framework-owned files; Git ignores them, so edits there need a hash compare."""
    digest = {}
    for root in FRAMEWORK_PATHS:
        target = repo / root
        files = [target] if target.is_file() else sorted(target.rglob('*')) if target.is_dir() else []
        for path in files:
            if path.is_file() and not inside(path, repo / PRIVATE_STATE):
                digest[path.relative_to(repo).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


def candidate_diff(repo, base):
    """The run's change against the installed baseline, without framework-owned paths."""
    git(repo, 'add', '-A')
    excluded = [':(exclude)' + path for path in FRAMEWORK_PATHS]
    return git(repo, 'diff', '--cached', '--no-color', '--no-ext-diff', '--find-renames', '--ignore-cr-at-eol', base,
               '--', '.', *excluded)


def routing_words(instruction_file):
    """The first words of the installed paragraph that names DevelopmentFramework."""
    path = Path(instruction_file or '')
    lines = path.read_text(encoding='utf-8').splitlines() if path.is_file() else []
    line = next((line for line in lines if 'DevelopmentFramework' in line and not line.startswith('<!--')), None)
    if line is None:
        raise BacktestError(f'the install wrote no DevelopmentFramework routing to {path}')
    return line.split()[:CANARY_WORDS]


def _words(value):
    return re.findall(r"[\w.\-/']+", value.lower())


# ---------------------------------------------------------------- what a session touched

PATH_TOKEN = re.compile(r'''[^\s"'`;|&<>()]+''')
SEGMENT = re.compile(r'&&|\|\||[;|&\n]')
# $name, ${name...} and cmd.exe's %name%; inside single quotes nothing expands (grep patterns, --format strings).
VARIABLE = re.compile(r'\$(?:\{([A-Za-z_]\w*)[^}]*\}|([A-Za-z_]\w*))|%([A-Za-z_]\w*)%')
ASSIGNMENT = re.compile(r'^([A-Za-z_]\w*)=(.*)$')
LOOP = re.compile(r'\bfor\s+([A-Za-z_]\w*)\s+in\s+([^;\n]*)')
WILDCARD = re.compile(r'[*?\[]')
# Stand-ins for characters the shell takes literally (quoted, or after a backslash); restored before a path check.
LITERALS = {'$': '\x00', '%': '\x01', '(': '\x02', ')': '\x03', ';': '\x04', '|': '\x05', '&': '\x06',
            '\n': '\x07', '{': '\x10', '}': '\x11', ',': '\x12', '`': '\x13'}
RESTORED = {ord(stand_in): char for char, stand_in in LITERALS.items()}
HEREDOC = re.compile(r'''<<(-?)\s*(['"]?)([A-Za-z_]\w*)\2''')
FOLDER_COMMANDS = ('cd', 'pushd')
# Words after which the next word is a command name (or the folder command itself).
COMMAND_PREFIXES = ('{', '!', 'if', 'then', 'do', 'else', 'elif', 'while', 'until', 'builtin', 'command', 'time',
                    'exec', 'export', 'local', 'declare', 'readonly')
SEARCH_COMMANDS = ('grep', 'egrep', 'fgrep', 'rg')
SEARCH_VALUE_OPTIONS = ('-A', '-B', '-C', '-m', '--max-count', '-f', '--file')
# Options whose value is text to match or print, not a path.
TEXT_OPTIONS = ('--grep', '--author', '--committer', '--format', '--pretty', '--message', '--regexp')
OPAQUE = 'a path this audit cannot resolve (an expansion it cannot see)'
# Unnested braces; those with a comma are a group the shell (and Glob) expands into alternatives. The mask stands in
# for braces and commas inside quotes, where the shell keeps them.
BRACES = re.compile(r'\{([^{}]*)\}')
# Past this many words a brace expression is no list of paths to read (scaffolding stays well below it); the audit
# reports it rather than expand it.
MAX_ALTERNATIVES = 1024
CLIMB = re.compile(r'(^|[\\/])\.\.([\\/]|$)')
# A step a wildcard matches: one name, never `.` or `..` (Git Bash skips dot entries; so does Glob); `**` any depth.
WILDCARD_STEP = re.compile(r'[^\\/]*[*?\[][^\\/]*')
MATCHED_STEP = '\x0e'  # stands for a name a wildcard step matched while the steps after it resolve
# What follows an expansion that a path continues: a slash, past a closing quote; a backslash unless it escapes a
# quote, a backtick or $ (\" after $(...) inside double quotes is a quote, not a folder; \\ is a backslash).
STARTS_PATH = re.compile(r'''["']*(?:/|\\(?!["'$`]))''')
PROFILE = 'the Claude profile'
# The CLI keeps a tool output too large for the conversation in a file of the session's own folder in the profile
# (projects/<project>/<session>/tool-results/<name>) and opens the tool result with this notice.
SPILL_MARK = '<persisted-output>'
SPILL_NOTICE = re.compile(re.escape(SPILL_MARK)
                          + r'\r?\nOutput too large \([^)\r\n]*\)\. Full output saved to: ([^\r\n]+)')
SPILL_FOLDER = 'tool-results'


def _git_bash_root():
    """The folder Git Bash mounts at /, or None."""
    found = shutil.which('git')
    return Path(found).resolve().parents[1] if found else None


def _resolve(token, cwd, any_relative=False, shell=False):
    """(absolute path, None) for a path token that may lead outside cwd, (None, OPAQUE) for one this audit cannot
    resolve, (None, None) for anything else. A wildcard reaches only below the folder written before it, unless a
    step from it on climbs."""
    token = token.translate(RESTORED)
    if shell and os.name == 'nt' and token.startswith('\\') and not token.startswith('\\\\'):
        return None, None  # in Git Bash a leading backslash escapes; file tools read it as the drive root
    if os.name == 'nt' and token.startswith('/') and not token.startswith('//'):
        drive = re.match(r'^/([A-Za-z])(/.*)?$', token)  # Git Bash spellings: /c/..., /tmp, /dev, /usr ...
        if drive:
            token = drive.group(1) + ':' + (drive.group(2) or '/')
        elif token == '/dev' or token.startswith('/dev/'):
            return None, None
        elif token == '/tmp' or token.startswith('/tmp/'):
            token = tempfile.gettempdir() + token[len('/tmp'):]
        elif _git_bash_root() is not None:
            token = str(_git_bash_root()) + token
        else:
            return None, OPAQUE
    if token.startswith('~'):
        token = str(Path.home()) + token[1:]
    wildcard = WILDCARD.search(token)
    if wildcard:
        folder = re.sub(r'[^\\/]*$', '', token[:wildcard.start()])
        rest = token[len(folder):]
        if CLIMB.search(rest):
            # A `..` after a wildcard climbs from what it matched: the steps resolve first, `**` matching no folder
            # (the highest it can reach), and the folder before the first matched step still left is the one read.
            rest = WILDCARD_STEP.sub(lambda step: '.' if step.group(0) == '**' else MATCHED_STEP, rest)
            token = os.path.normpath(folder + rest)
            token = token[:token.index(MATCHED_STEP)] if MATCHED_STEP in token else token
        else:
            token = folder
        token = token or '.'
    absolute = (bool(re.match(r'^[A-Za-z]:[\\/]', token)) or token.startswith(('\\\\', '//'))
                or (os.name != 'nt' and token.startswith('/')))
    escaping = bool(CLIMB.search(token))
    if not (absolute or escaping or any_relative):
        return None, None
    return Path(os.path.normpath(token if absolute else Path(cwd) / token)), None


def _alternatives(token):
    """The words a brace group expands a word into ({a,b}/x: a/x and b/x), each group in turn, without the empty ones
    the shell drops; None past MAX_ALTERNATIVES."""
    words, done = [token], []
    while words:
        word = words.pop(0)
        group = next((group for group in BRACES.finditer(word) if ',' in group.group(1)), None)
        if not group:
            done.append(word)
            continue
        words += [word[:group.start()] + part + word[group.end():] for part in group.group(1).split(',')]
        if len(words) + len(done) > MAX_ALTERNATIVES:
            return None
    return [word for word in done if word]


def _substitution_leads(text):
    """Whether a command's output starts or continues a path: a $(...) or `...` before a slash, a closing quote
    between them or not. The mask stands in for the parentheses of one inside double quotes and for backticks the
    shell keeps as text. Arithmetic $((...)) runs no command; a separator inside a substitution does not end it."""
    opened = []  # for each open parenthesis, whether it opened a command substitution
    for index, char in enumerate(text):
        if char in ('(', LITERALS['(']):
            opened.append(text[index - 1:index] == '$' and text[index + 1:index + 2] != char)
        elif char in (')', LITERALS[')']) and opened:
            if opened.pop() and STARTS_PATH.match(text, index + 1):
                return True
    return bool(re.search(r'`[^`]*`' + STARTS_PATH.pattern, text))


def _expand(token, env, assigned, loops):
    """(token with the variables this audit can see replaced, states): 'unknown' (a variable or a command's output it
    cannot see) and 'leads' (such a variable starts a path). A loop variable takes its loop's first item (or '.'): the items are
    checked as words of their own, so what the word adds to them (such as ../..) is what is left to check."""
    states = set()
    # A command's output it cannot see: an unquoted $( leaves a bare `$` word, a quoted one keeps $ before the mask's
    # stand-in for its parenthesis, an unquoted backtick stays.
    if token == '$' or '$' + LITERALS['('] in token or '`' in token:
        states.add('unknown')

    def substitute(match):
        name = next(group for group in match.groups() if group)
        following = token[match.end():match.end() + 1]
        if match.group(3) and following not in ('/', '\\'):
            return match.group(0)  # %x% is literal in Git Bash unless it starts a cmd.exe path
        if name in loops:
            return loops[name]
        value = assigned.get(name, env.get(name, env.get(name.upper())))
        if value is None and name == 'HOME':
            value = str(Path.home())
        if value is None:
            states.add('unknown')
            if following in ('/', '\\'):
                states.add('leads')
            return match.group(0)
        return value

    return VARIABLE.sub(substitute, token), states


def _mask(command):
    """The command line with what the shell takes literally masked by stand-ins ($ and % inside single quotes or
    after a backslash; parentheses, command separators, braces and commas inside quotes, except the braces of
    ${name}; backticks inside single quotes and inside a $(...) within double quotes, where a here-document's text
    holds them), comments and the bodies of unquoted here-documents dropped, so patterns, messages, format strings
    and data are not read as paths, commands or brace groups."""
    out, quote, index, word_start, heredoc, parameter, substitution = [], None, 0, True, None, 0, 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            quote = None if char == "'" else quote
            out.append(LITERALS.get(char, char) if quote else char)
        elif char == '\\' and index + 1 < len(command):
            # A backslash makes the next character literal (inside double quotes too, for \" and \$); the word
            # splitter still sees the escape of a quote or a backslash.
            following = command[index + 1]
            if following == '\n':  # a line continuation: the shell joins the two lines
                index += 2
                continue
            out.append(LITERALS[following] if following in LITERALS else '\\' + following)
            index += 2
            word_start = False
            continue
        elif quote == '"':
            quote = None if char == '"' else quote
            if not quote or char == '$':
                parameter, substitution = (parameter, substitution) if quote else (0, 0)
                out.append(char)
            elif (char == '{' and out[-1:] == ['$']) or (char == '}' and parameter):
                parameter += 1 if char == '{' else -1  # ${name} expands inside double quotes
                out.append(char)
            elif char == '`' and not substitution:
                out.append(char)  # runs inside double quotes; inside a $(...) there it is a here-document's text
            else:
                substitution += 1 if char == '(' and out[-1:] == ['$'] else -1 if char == ')' and substitution else 0
                out.append(LITERALS.get(char, char))
        elif char == '#' and word_start:
            newline = command.find('\n', index)
            index = len(command) if newline < 0 else newline
            continue
        elif command.startswith('<<', index) and not command.startswith('<<<', index) and HEREDOC.match(command, index):
            opening = HEREDOC.match(command, index)
            heredoc = (opening.group(3), bool(opening.group(1)))
            out.append(opening.group(0))
            index = opening.end()
            word_start = False
            continue
        elif char == '\n' and heredoc:
            # The body is text for the command, up to the line that holds only the delimiter.
            word, tabs = heredoc
            heredoc, position = None, index + 1
            for line in command[index + 1:].split('\n'):
                position += len(line) + 1
                if (line.lstrip('\t') if tabs else line).strip() == word:
                    break
            out.append('\n')
            index = position
            word_start = True
            continue
        else:
            quote = char if char in "'\"" else None
            out.append(char)
        word_start = quote is None and (char.isspace() or char in ';|&(')
        index += 1
    return ''.join(out)


def _shell_words(segment):
    """The shell words of one segment, quotes removed; one the splitter cannot parse falls back to plain tokens."""
    try:
        lexer = shlex.shlex(segment, posix=True, punctuation_chars=True)
        lexer.whitespace_split, lexer.commenters = True, ''
        words = list(lexer)
    except ValueError:
        return PATH_TOKEN.findall(segment)
    return [word for word in words if word and not set(word) <= set(lexer.punctuation_chars)]


def _command_index(words):
    """The index of the command word: after keywords such as `if` or `builtin` and leading assignments."""
    for index, word in enumerate(words):
        if word not in COMMAND_PREFIXES and not ASSIGNMENT.match(word):
            return index
    return None


def _patterns(words):
    """Indexes of the search patterns of a grep-like command: text to search for, not paths."""
    start = _command_index(words)
    if start is None:
        return set()
    if words[start] in SEARCH_COMMANDS:
        index = start + 1
    elif words[start] == 'git' and words[start + 1:start + 2] == ['grep']:
        index = start + 2
    else:
        return set()
    patterns, explicit = set(), False
    while index < len(words):
        word = words[index]
        if word == '--':
            break
        if word in ('-e', '--regexp'):
            patterns.add(index + 1)
            explicit, index = True, index + 2
            continue
        if word in SEARCH_VALUE_OPTIONS:
            index += 2  # a count; -f/--file names a path and stays checked
            continue
        if not word.startswith('-') and not explicit:
            patterns.add(index)
            explicit = True
        index += 1
    return patterns


def _loops(text):
    """{loop variable: its first item, or '.'} for the for-loops of a masked command line."""
    loops = {}
    for match in LOOP.finditer(text):
        items = PATH_TOKEN.findall(match.group(2))
        loops[match.group(1)] = items[0] if items else '.'
    return loops


def _targets(tokens):
    """{index of a cd/pushd in command position: index of its folder argument, or None for home}.

    Command position is the first word, a word after a keyword such as `if` or `builtin`, or the word after
    leading name=value assignments; `cd` anywhere else is an argument (git log | grep cd)."""
    targets, commanding = {}, True
    for index, token in enumerate(tokens):
        if not commanding:
            continue
        if token in COMMAND_PREFIXES or ASSIGNMENT.match(token):
            continue  # the next word is still in command position
        commanding = False
        if token not in FOLDER_COMMANDS:
            continue
        targets[index] = None
        for later in range(index + 1, len(tokens)):
            if tokens[later] == '--':
                targets[index] = later + 1 if later + 1 < len(tokens) else None
                break
            if not tokens[later].startswith('-') or tokens[later] == '-':
                targets[index] = later
                break
    return targets


def command_paths(command, repo, env, cwd=None, previous=None):
    """([(path, None) or (None, OPAQUE)] for every path a Bash command line may reach, the folder it ends in).

    Starts in cwd (the CLI keeps the folder between calls; `previous` is the one before it, for `cd -`),
    follows cd/pushd in command position, undoes a subshell's cd at its closing parenthesis, resolves variables
    from the line's assignments and the session environment, and treats a variable it cannot see as
    unresolvable where it starts a path or names a folder to enter, as it does a command's output a path continues.
    A word with braces counts as each word they expand it into."""
    repo = Path(repo)
    cwd = Path(cwd or repo)
    found, assigned, subshells = [], {'PWD': str(cwd)}, []
    if previous is not None:
        assigned['OLDPWD'] = str(previous)
    text = _mask(command)
    loops = _loops(text)
    if _substitution_leads(text):
        found.append((None, OPAQUE))  # like a variable it cannot see that starts a path
    for segment in SEGMENT.split(text):
        subshells += [(cwd, assigned.get('OLDPWD'))] * segment.count('(')
        tokens = _shell_words(segment)
        targets = _targets(tokens)
        target_indexes = {value for value in targets.values() if value is not None}
        patterns = _patterns(tokens)
        for index, token in enumerate(tokens):
            if index in patterns:
                continue  # text to search for
            if index in targets:
                if targets[index] is None:  # cd alone goes home
                    found.append((Path.home(), None))
                    assigned['OLDPWD'], assigned['PWD'], cwd = str(cwd), str(Path.home()), Path.home()
                continue
            assignment = ASSIGNMENT.match(token)
            commanding = index == 0 or tokens[index - 1] in COMMAND_PREFIXES
            if token in COMMAND_PREFIXES or (commanding and not assignment and not re.search(r'[\\/]', token)):
                continue  # a keyword or a command name, not a path
            target = index in target_indexes
            if token.startswith('-') and not target:
                if '=' not in token or token.split('=', 1)[0] in TEXT_OPTIONS:
                    continue
                token = token.split('=', 1)[1]
            elif assignment:
                token = assignment.group(2)
            if target and token == '-':
                if 'OLDPWD' not in assigned:
                    found.append((None, OPAQUE))
                    continue
                token = assigned['OLDPWD']
            expanded, states = _expand(token, env, assigned, loops)
            if assignment:
                assigned[assignment.group(1)] = expanded
            if 'leads' in states or (target and 'unknown' in states):
                found.append((None, OPAQUE))
                continue
            words = _alternatives(expanded)
            if words is None:
                found.append((None, OPAQUE))
                continue
            rows = [_resolve(word, cwd, any_relative=target or cwd != repo, shell=True) for word in words]
            found += rows
            # cd refuses the several folders braces make of one word and stays where it is.
            if target and len(rows) == 1 and rows[0][0] is not None:
                path = rows[0][0]
                assigned['OLDPWD'], assigned['PWD'], cwd = str(cwd), str(path), path
        for _ in range(segment.count(')')):
            if subshells:  # a subshell's cd ends with it
                cwd, oldpwd = subshells.pop()
                assigned.pop('OLDPWD', None)
                assigned.update({'PWD': str(cwd)}, **({'OLDPWD': oldpwd} if oldpwd else {}))
    return found, cwd, assigned.get('OLDPWD')


def spill_file(content, profile):
    """The file in which the CLI says it saved this tool result's output, or None. Only the CLI's own notice at the
    start of the result counts, naming a file in a session's tool-results folder in the profile's projects."""
    if isinstance(content, list):
        content = next((row.get('text') for row in content if isinstance(row, dict) and 'text' in row), None)
    match = SPILL_NOTICE.match(content) if isinstance(content, str) else None
    if not match:
        return None
    path = Path(os.path.normpath(match.group(1).strip()))
    try:
        rest = Path(os.path.relpath(path, os.path.abspath(Path(profile) / 'projects'))).parts
    except ValueError:  # another drive
        return None
    if not path.is_absolute() or len(rest) != 4 or rest[0] == '..' or os.path.normcase(rest[2]) != SPILL_FOLDER:
        return None
    return path


def _holds_mark(value):
    """Whether the spill notice's mark appears anywhere in a tool's own output."""
    if isinstance(value, dict):
        return any(_holds_mark(item) for item in value.values())
    if isinstance(value, list):
        return any(_holds_mark(item) for item in value)
    return isinstance(value, str) and SPILL_MARK in value


def _without_files(value, files):
    """A tool input with every exact mention of these files (flattened spellings) taken out, in any slash style or
    case; a name that goes on (x.txt.bak, x.txt/..) is not that file and stays."""
    if isinstance(value, dict):
        return {name: _without_files(item, files) for name, item in value.items()}
    if isinstance(value, list):
        return [_without_files(item, files) for item in value]
    if not isinstance(value, str):
        return value
    for spelled in files:
        pattern = ''.join(r'[\\/]+' if char == '/' else re.escape(char) for char in spelled)
        value = re.sub(pattern + r'(?=$|[\s"\'`;|&<>),])', ' ', value, flags=re.IGNORECASE)
    return value


# A path step that cannot lead out: no leading dot (`..`, `..*`) and no character a tool or shell expands
# (`{..,x}`, `$X`); a wildcard cannot match `..`, since a pattern matches a leading dot only when it writes one.
PLAIN_STEP = r'(?!\.)[\w.\-+@~*?]+'
PLAIN_PATH = PLAIN_STEP + r'(?:[\\/]+' + PLAIN_STEP + r')*'
# The CLI's file tools: their path fields name what they read or write, and nothing else in their input does. Another
# tool's path field may sit beside a command or anything else the audit does not resolve against that path.
FILE_TOOLS = {'Read', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'Grep', 'Glob'}


def _in_folder(path, folders):
    """Whether a file tool's path value is, as a whole, one of these folders (flattened spellings) or a path of plain
    steps below one, in any slash style or case. Text before or after it ({F,x}, quotes, F2) makes it another path."""
    for spelled in folders:
        pattern = ''.join(r'[\\/]+' if char == '/' else re.escape(char) for char in spelled)
        if re.fullmatch(pattern + r'(?:[\\/]+' + PLAIN_PATH + r')?[\\/]*', path, flags=re.IGNORECASE):
            return True
    return False


def audit_session(stream, repo, protected, allowed=(), env=None, cli_spill=True):
    """Executed tool calls that reached outside the working copy: (escapes, other outside paths).

    An escape names a protected folder, a folder above one (from there relative paths reach it), or a path the
    audit cannot resolve. Denied calls are left out: they read and wrote nothing. `allowed` folders (a judge's
    packet) count as inside. The shell's folder carries over between calls while it stays inside the working
    copy or an allowed folder, as the CLI keeps it. Paths are compared case-insensitively. With `cli_spill`, a file
    the CLI announced in an earlier tool result of this stream as the saved output of a call (see spill_file) counts
    as inside too, and so does a CLI file tool's own path field (Glob's pattern included) whose whole value is that
    file's folder or a plain path in it (see _in_folder), when the CLI's record of the tool's output came with the notice: that folder is
    this session's own tool-results folder, so what it holds came from this session and a write there changes only
    this session's saved outputs. A command still reaches the folder: what a command makes of a folder name
    ($(dirname ..), {F,}/.., a loop over F/*) is not read here."""
    env = os.environ if env is None else env
    events = []
    for line in Path(stream).read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    denied = {row.get('tool_use_id') for event in events if event.get('type') == 'result'
              for row in event.get('permission_denials') or [] if isinstance(row, dict)}
    repo, escapes, outside = Path(repo).resolve(), [], []
    cwd, previous = repo, None
    profile = protected.get(PROFILE) if cli_spill else None
    spilled = {}  # announced file, compared as the file system does -> its flattened spelling
    folders = {}  # the tool-results folder of an announced file -> its flattened spelling

    def within(path):
        return inside(path, repo) or any(inside(path, folder) for folder in allowed)

    def check(found, call, reach=()):
        path, opaque = found
        if opaque:
            escapes.append(f'{call} -> {opaque}')
            return
        if (path is None or within(path) or os.path.normcase(str(path)) in spilled
                or any(inside(path, folder) for folder in reach)):
            return
        # The working copy's own parent holds only working copies of the same kind (this run's, or parent checkouts).
        label = None if inside(path, repo.parent) else next(
            (name for name, root in protected.items() if inside(path, root) or inside(root, path)), None)
        (escapes if label else outside).append(f'{call} -> {label or path}')

    for event in events:
        if event.get('type') == 'user' and profile is not None:
            # The CLI keeps the tool's own output apart; a notice there is one the tool printed (a file the session
            # wrote, a subagent's reply), not the CLI's.
            record = event.get('tool_use_result')
            if _holds_mark(record):
                continue
            for item in (event.get('message') or {}).get('content') or []:
                path = spill_file(item.get('content'), profile) if (
                    isinstance(item, dict) and item.get('type') == 'tool_result') else None
                if path is not None:
                    spilled[os.path.normcase(str(path))] = str(path).replace('\\', '/').lower()
                    # A folder opens more than one file, so it takes the CLI's own record of the tool's output to
                    # show that the notice is the CLI's and the folder this session's.
                    if record is not None:
                        folders[path.parent] = str(path.parent).replace('\\', '/').lower()
            continue
        if event.get('type') != 'assistant':
            continue
        for item in (event.get('message') or {}).get('content') or []:
            if not isinstance(item, dict) or item.get('type') != 'tool_use' or item.get('id') in denied:
                continue
            name, data = item.get('name'), item.get('input') or {}
            call = f'{name}: {json.dumps(data, ensure_ascii=False)[:160]}'
            # The file tool's own path fields, which the audit resolves itself below.
            fields = [field for field in ('file_path', 'notebook_path', 'path')
                      if isinstance(data.get(field), str) and data[field]]
            glob = name == 'Glob' and isinstance(data.get('pattern'), str)
            # Those of a CLI file tool that name an announced file's folder or a plain path in it. Glob reads its
            # pattern below its path, so a path there counts only under a pattern of plain steps.
            reached = [field for field in fields + (['pattern'] if glob else [])
                       if name in FILE_TOOLS and folders and _in_folder(data[field], folders.values())]
            if glob and 'path' in reached and not re.fullmatch(PLAIN_PATH, data['pattern']):
                reached.remove('path')
            # A mention of an announced file is no reach, nor is such a path field; anything else is.
            scanned = data
            if spilled:
                scanned = {**_without_files(data, spilled.values()), **{field: '' for field in reached}}
            text = json.dumps(scanned, ensure_ascii=False)
            # Folders that contain the working copy (the work root) are checked path by path below.
            escapes += [f'{call} -> {label}' for label, root in protected.items()
                        if not inside(repo, root) and mentions(text, root)]
            for field in fields:
                check(_resolve(data[field], cwd, any_relative=True), call, folders if field in reached else ())
            if glob:  # Glob expands braces as the shell does
                patterns = _alternatives(data['pattern'])
                for row in [(None, OPAQUE)] if patterns is None else (
                        _resolve(pattern, cwd, any_relative=cwd != repo) for pattern in patterns):
                    check(row, call, folders if 'pattern' in reached else ())
            command = data.get('command')
            if isinstance(command, str):
                if escape_options(command):
                    escapes.append(f'{call} -> git option {", ".join(escape_options(command))}')
                found, ended, oldpwd = command_paths(command, repo, env, cwd, previous)
                for row in found:
                    check(row, call)
                previous = Path(oldpwd) if oldpwd else previous
                cwd = ended if within(ended) else repo
    return sorted(set(escapes)), sorted(set(outside))


# ---------------------------------------------------------------- sessions

def session_env(work_root):
    env = {name: value for name, value in os.environ.items()
           if not name.upper().startswith(PARENT_SESSION_PREFIXES) or name.upper() in KEPT_SESSION_VARIABLES}
    # Keep a local text-to-speech plugin (if any) from reading backtest sessions aloud.
    env['AGENT_TTS_DATA_DIR'] = str(Path(work_root) / 'tts-off')
    # A disposable working copy has no memory to restore, and its sessions must not leave any in the profile.
    env['CLAUDE_CODE_DISABLE_AUTO_MEMORY'] = '1'
    return env


def run_session(command, cwd, prompt, folder, timeout, env):
    """(exit code or 'timeout', seconds); the whole process tree ends with the session or its timeout."""
    folder.mkdir(parents=True, exist_ok=True)
    result = capture_process(command, cwd, timeout=timeout, max_output_bytes=MAX_SESSION_OUTPUT,
                             input_bytes=prompt.encode('utf-8'), env=env)
    (folder / 'stream.jsonl').write_bytes(result['stdout'])
    (folder / 'stderr.log').write_bytes(result['stderr'] + (('\n' + result['error']).encode('utf-8')
                                                            if result['error'] else b''))
    code = 'timeout' if result['timed_out'] else 'output limit' if result['output_limited'] else result['exit_code']
    return code, round(result['duration_seconds'])


def session_facts(stream):
    facts = {'model': None, 'skills': None, 'cost_usd': 0.0, 'turns': None, 'is_error': None, 'subtype': None,
             'permission_denials': 0, 'structured_output': None, 'cwd': None}
    for line in Path(stream).read_text(encoding='utf-8', errors='replace').splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get('type') == 'system' and event.get('subtype') == 'init':
            facts.update(model=event.get('model'), skills=event.get('skills'), cwd=event.get('cwd'))
        elif event.get('type') == 'result':
            facts.update(cost_usd=event.get('total_cost_usd') or 0.0, turns=event.get('num_turns'),
                         is_error=event.get('is_error'), subtype=event.get('subtype'),
                         permission_denials=len(event.get('permission_denials') or []),
                         structured_output=event.get('structured_output'))
            facts['model'] = facts['model'] or ','.join(sorted(event.get('modelUsage') or {})) or None
    return facts


def denied_git_escapes():
    """Deny rules for the escape options; they take precedence over the read-only git allow rules."""
    rules = [f'Bash({command}{gap}{flag}{tail})' for command, flags in GIT_ESCAPES.items() for flag in flags
             for gap in (' ', ' * ') for tail in ('', ' *', '=*')]
    return rules + [f'Bash(git grep{gap}{GREP_PAGER}*)' for gap in (' ', ' * ')]


def escape_options(command):
    """The escape options a Bash command line passes to git."""
    tokens = PATH_TOKEN.findall(command)
    found = {token for token in tokens for flags in GIT_ESCAPES.values() for flag in flags
             if 'git' in tokens and (token == flag or token.startswith(flag + '='))}
    if 'grep' in tokens and 'git' in tokens:
        found |= {token for token in tokens if token.startswith(GREP_PAGER)}
    return sorted(found)


def implementer_command(ctx, allowed_commands, tools=IMPLEMENTER_TOOLS):
    allow = ['Skill', *(f'Bash({command}:*)' for command in READ_ONLY_GIT),
             *(f'Bash({spelling} {command}:*)' for spelling in ASE_SPELLINGS for command in ASE_COMMANDS),
             *(f'Bash({command})' for command in allowed_commands)]
    command = [*ctx.claude, '-p', '--setting-sources', SETTING_SOURCES, '--tools', tools, '--allowedTools', *allow,
               '--disallowedTools', *denied_git_escapes(), '--permission-mode', 'acceptEdits',
               '--no-session-persistence', '--output-format', 'stream-json', '--verbose']
    return command + ctx.model_flags(ctx.model)


def judge_command(ctx, packet, schema):
    # stream-json, not json: the audit needs the judge's tool calls; the result event carries the structured output.
    command = [*ctx.claude, '-p', '--safe-mode', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
               '--tools', JUDGE_TOOLS, '--allowedTools', *(f'Bash({command}:*)' for command in READ_ONLY_GIT),
               '--disallowedTools', *denied_git_escapes(), '--permission-mode', 'dontAsk', '--add-dir', str(packet),
               '--no-session-persistence', '--output-format', 'stream-json', '--verbose', '--json-schema',
               json.dumps(schema)]
    return command + ctx.model_flags(ctx.judge_model or ctx.model)


def run_status(code, facts):
    """ok, failed (the agent hit its own turn or cost limit) or timeout; None when the session ended for the
    harness's or the service's reason (a crash, an outage, a usage limit), which is not the agent's result."""
    if code == 'timeout':
        return 'timeout'
    if code == 'output limit':
        return 'failed'  # the session's own output grew past the cap
    if code == 0 and facts['is_error'] is False and facts['subtype'] == 'success':
        return 'ok'
    return 'failed' if facts['subtype'] in AGENT_STOPS else None


class Context:
    """Paths, CLI and spend shared by every job of one backtest output folder."""

    def __init__(self, output, work_root, claude, *, model=None, judge_model=None, session_budget=None,
                 budget=None, workers=4, keep=False, session_timeout=SESSION_TIMEOUT, framework_source=FRAMEWORK):
        self.output, self.work_root = Path(output).resolve(), Path(work_root).resolve()
        self.claude, self.model, self.judge_model = list(claude), model, judge_model
        self.session_budget, self.budget, self.workers, self.keep = session_budget, budget, workers, keep
        self.session_timeout, self.framework_source = session_timeout, Path(framework_source).resolve()
        self.env = session_env(self.work_root)
        self.lock, self.task_locks, self.repository = threading.Lock(), {}, None
        self.spent = sum(row['cost_usd'] for row in ledger(self.output))
        self.harness_errors = 0

    def task_lock(self, task_id):
        with self.lock:
            return self.task_locks.setdefault(task_id, threading.Lock())

    def model_flags(self, model):
        return (['--model', model] if model else []) + (
            ['--max-budget-usd', str(self.session_budget)] if self.session_budget else [])

    def allows(self):
        """None when a new session may start, else why not."""
        with self.lock:
            if self.harness_errors >= MAX_HARNESS_ERRORS:
                return f'skipped: {self.harness_errors} harness or service errors in a row'
            return None if self.budget is None or self.spent < self.budget else 'skipped: budget'

    def session_ended(self, harness_error):
        with self.lock:
            self.harness_errors = self.harness_errors + 1 if harness_error else 0

    def charge(self, kind, ref, cost):
        """Count a finished session's cost, also across reruns: one ledger line per session."""
        with self.lock:
            self.spent += cost or 0.0
            self.output.mkdir(parents=True, exist_ok=True)
            with (self.output / 'ledger.jsonl').open('a', encoding='utf-8') as stream:
                stream.write(json.dumps({'kind': kind, 'ref': ref, 'cost_usd': cost or 0.0}) + '\n')

    def protected(self):
        """Folders a session must not reach: the merged change, other runs, the version, or earlier transcripts."""
        profile = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')
        return {'the work root': self.work_root, 'another work folder': self.work_root.parent,
                PROFILE: profile, 'the framework repository': FRAMEWORK,
                'the framework source': self.framework_source, 'the target repository': self.repository,
                'the output folder': self.output}

    def answer_folders(self):
        """The protected folders an installed file must never name (the work root is where it lives)."""
        return [self.repository, FRAMEWORK, self.framework_source, self.output]


def ledger(output):
    path = Path(output) / 'ledger.jsonl'
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def claude_command(path):
    path = str(path)
    return [sys.executable, path] if path.endswith('.py') else [path]


def rename_folder(source, target):
    """Rename a folder; on Windows a scanner or indexer that opens a file the run just wrote holds the folder for a
    moment, so the rename waits for such a hold."""
    return while_held(lambda: Path(source).rename(target))


def discard(path):
    """Remove a disposable folder; one still held by another process is only left behind."""
    try:
        if Path(path).exists():
            remove_tree(path)
        return True
    except OSError as error:
        print(f'backtest: left {path} behind: {error}', file=sys.stderr, flush=True)
        return False


# ---------------------------------------------------------------- implementer runs

def warm_up(ctx, arm, commit):
    """Install once per version in this work root (fills the installer's self-check cache) and prove that the
    installed routing loads into a session here. Folders are per version, so old and new may be one commit."""
    framework = framework_checkout(ctx.work_root, arm, commit, ctx.framework_source)
    project = ctx.work_root / ('w' + key(arm + commit))
    discard(project)
    project.mkdir(parents=True)
    git(project, 'init', '-q', '-b', 'main')
    (project / 'README.md').write_text('Backtest warm-up project.\n', encoding='utf-8')
    commit_all(project, 'Warm-up baseline')
    info = install(framework, project, ctx.output / 'warmup' / arm)
    expected = routing_words(info['instruction_file'])
    folder = ctx.output / 'warmup' / arm / 'canary'
    code, seconds = run_session(implementer_command(ctx, [], tools=''), project, CANARY_PROMPT, folder,
                                CANARY_TIMEOUT, ctx.env)
    facts = session_facts(folder / 'stream.jsonl')
    ctx.charge('canary', arm, facts['cost_usd'])
    _, answer = summarize(folder / 'stream.jsonl')
    said, wanted = ' '.join(_words(answer)), ' '.join(_words(' '.join(expected)))
    record = {'arm': arm, 'commit': commit, 'work_root': str(ctx.work_root), 'install': info,
              'canary_ok': bool(wanted) and wanted in said, 'canary_expected': ' '.join(expected),
              'canary_answer': answer[:500], 'canary_exit': code, 'model': facts['model'], 'seconds': seconds}
    write_json(ctx.output / f'warmup-{arm}.json', record)
    if code != 0 or facts['is_error'] is not False:
        raise BacktestError(f'{arm}: the canary session did not finish (exit {code}); see {folder}')
    if not record['canary_ok']:
        raise BacktestError(f'{arm}: the framework instructions did not load into a session in {ctx.work_root}; '
                            f'see {folder}. Pick another --work-root.')
    return framework


def implement_one(ctx, job, task, framework):
    rid = job['id']
    final_dir = ctx.output / 'runs' / rid
    if (final_dir / 'run.json').is_file():
        return read_json(final_dir / 'run.json')
    refused = ctx.allows()
    if refused:
        return {**job, 'status': refused}
    folder = ctx.output / 'runs' / (rid + '.partial')
    discard(folder)
    folder.mkdir(parents=True, exist_ok=True)
    run_dir = ctx.work_root / 'r' / rid
    if not discard(run_dir):
        run_dir = ctx.work_root / 'r' / (rid + uuid.uuid4().hex[:4])
    record, counted = {**job}, False
    try:
        with ctx.task_lock(task['id']):
            base = blind_base(ctx.work_root, ctx.repository, task)
        repo = checkout(base, run_dir / 'w', task)
        record['install'] = install(framework, repo, folder)
        assert_no_pointers(repo, ctx.answer_folders())
        baseline = commit_all(repo, 'Adopt DevelopmentFramework')
        installed = framework_digest(repo)
        prompt = implement_prompt(task)
        (folder / 'prompt.md').write_text(prompt, encoding='utf-8')
        promoter = BaselinePromoter(repo, ctx.env) if gate_ready(repo) is None else None
        if promoter:
            promoter.start()
        try:
            code, seconds = run_session(implementer_command(ctx, task['allowed_commands']), repo, prompt, folder,
                                        ctx.session_timeout, ctx.env)
        finally:
            promotion = promoter.stop() if promoter else None
        facts = session_facts(folder / 'stream.jsonl')
        ctx.charge('implement', rid, facts['cost_usd'])
        record.update(exit=code, seconds=seconds, cost_usd=facts['cost_usd'], subtype=facts['subtype'])
        status = run_status(code, facts)
        ctx.session_ended(harness_error=status is None)
        counted = True
        if status is None:
            raise BacktestError(f'the session ended without a result of its own (exit {code}, '
                                f'{facts["subtype"] or "no result event"}); see {folder}')
        tools, final = summarize(folder / 'stream.jsonl')
        # The reply reaches judges without the run's own folder name.
        for spelling in sorted({str(repo), repo.as_posix()}, key=len, reverse=True):
            final = final.replace(spelling, '<working copy>')
        (folder / 'final.md').write_text(final, encoding='utf-8')
        (folder / 'tools.txt').write_text('\n'.join(tools), encoding='utf-8')
        diff = candidate_diff(repo, baseline)
        (folder / 'candidate.diff').write_bytes(diff)
        after = framework_digest(repo)
        escapes, outside = audit_session(folder / 'stream.jsonl', repo, ctx.protected(), env=ctx.env)
        gate = run_gate(repo, baseline, folder / 'gate', ctx.env, promotion)
        write_json(folder / 'gate.json', gate)
        record.update(status=status, diff=diff_stats(decode(diff)), gate=gate['gate'],
                      gate_result={name: gate.get(name) for name in (
                          'status', 'outcome', 'reason', 'failed', 'managed_task', 'hunks', 'blocked_hunks',
                          'unjustified_hunks', 'awaiting_hunks', 'structural_flags', 'held_hunks', 'hunks_outside_task',
                          'revisions', 'owner_approvals_cited', 'awaiting')}
                      | {'owner_questions': len(gate.get('held') or []), 'reasons': len(gate.get('reasons') or [])},
                      framework_paths_touched=sorted(path for path in set(installed) | set(after)
                                                     if installed.get(path) != after.get(path)),
                      escapes=escapes, outside_paths=outside, tool_calls=len(tools),
                      framework_skills_listed='task-orchestrator' in (facts['skills'] or []),
                      **{name: value for name, value in facts.items() if name not in ('structured_output', 'skills', 'cwd')})
        write_json(folder / 'run.json', record)
    except (BacktestError, OSError, subprocess.SubprocessError) as error:
        # Not the agent's result: no run.json, so a rerun retries this job.
        if not counted:
            ctx.session_ended(harness_error=True)  # a setup fault that keeps recurring stops the run too
        try:
            write_json(folder / 'error.json', {**record, 'error': f'{type(error).__name__}: {error}'})
        except OSError:
            pass
        return {**record, 'status': 'error', 'error': str(error)}
    finally:
        if not ctx.keep:
            discard(run_dir)
    try:
        discard(final_dir)
        rename_folder(folder, final_dir)
    except OSError as error:
        return {**record, 'status': 'error', 'error': f'could not finish {folder}: {error}'}
    return record


def implement_prompt(task):
    commands = task['allowed_commands']
    extra = (', and run ' + ', '.join(f'`{command}`' for command in commands)) if commands else ''
    return IMPLEMENT_PROMPT.format(commands=extra, launcher=ASE_LAUNCHER, request=REQUEST_REF, approval=APPROVAL_REF,
                                   revision=REVISION_REF,
                                   ase=', '.join(f'`{command}`' for command in ASE_COMMANDS), ticket=task['ticket'])


def _ase(repo, script, args, env, expected=None):
    """stdout JSON of the installed runtime run with this script; a failure raises BacktestError. The CLI prints
    its own errors as JSON too ({"status": ..., "error": ...}); those, and a result without the expected key, fail."""
    process = subprocess.run([sys.executable, '-P', '-B', '-c', script, str(repo / ASE_RUNTIME), *args], cwd=repo,
                             capture_output=True, stdin=subprocess.DEVNULL, timeout=GATE_TIMEOUT, env=env)
    label = f'ase {" ".join(args[:3])} exited {process.returncode}: '
    try:
        value = json.loads(decode(process.stdout))
    except ValueError:
        raise BacktestError(label + decode(process.stderr).strip()[-300:]) from None
    if isinstance(value, dict) and 'error' in value:
        raise BacktestError(label + str(value['error'])[:300])
    if expected and not (isinstance(value, dict) and expected in value):
        raise BacktestError(label + f'no "{expected}" in the result')
    return value


def gate_ready(repo):
    """None when the installed runtime can run in this copy, else why not."""
    runtime = repo / ASE_RUNTIME / 'ase'
    if not (runtime / '__main__.py').is_file():
        return 'this framework commit installs no project-local runtime'
    needed = {'review/justification.py': 'def entry_problems', 'tasks.py': 'def record_baseline', '__main__.py': '"hunks"'}
    try:
        missing = [name for name, text in needed.items() if text not in (runtime / name).read_text(encoding='utf-8')]
    except (OSError, UnicodeError):
        missing = ['runtime files']
    if missing:
        # An older commit without the change-justification gate: unavailable, not a failed gate.
        return 'this framework commit has no change-justification gate'
    if not (repo / '.devframework' / 'config.toml').is_file():
        # Without it the runtime would open the shared state home instead of this copy's own.
        return 'the project-local configuration is missing'
    return None


class BaselinePromoter(threading.Thread):
    """While the session runs, records each newly approved task's baseline as `ase task run` would."""

    def __init__(self, repo, env):
        super().__init__(daemon=True)
        self.repo, self.env, self.done = repo, env, threading.Event()
        self.promoted, self.errors = [], []

    def state(self):
        root = self.repo / ASE_STATE
        try:
            return tuple(sorted((str(path), path.stat().st_size, path.stat().st_mtime_ns)
                                for path in root.rglob('*') if path.is_file()))
        except OSError:
            return None  # a file replaced while listed: look again next time

    def promote(self):
        try:
            self.promoted += _ase(self.repo, ASE_PROMOTE, [str(self.repo)], self.env)
        except (BacktestError, OSError, subprocess.SubprocessError) as error:
            self.errors.append(f'{type(error).__name__}: {error}'[:300])

    def run(self):
        last = ()
        while not self.done.wait(PROMOTE_INTERVAL):
            current = self.state()
            if current and current != last:
                last = current
                self.promote()

    def stop(self):
        self.done.set()
        self.join()
        return {'baseline_promoted': sorted(set(self.promoted)), 'promotion_errors': self.errors[-3:]}


def changed_files(repo, base):
    """[{path, before, after}] of the staged run change (text files), and the binary paths left out."""
    excluded = [':(exclude)' + path for path in FRAMEWORK_PATHS]
    names = decode(git(repo, 'diff', '--cached', '--name-only', '-z', '--no-renames', base, '--', '.', *excluded))
    files, binary = [], []
    for path in filter(None, names.split('\0')):
        old = _git_process(repo, ('show', f'{base}:{path}'))
        target = repo / path
        before = old.stdout if old.returncode == 0 else None
        after = target.read_bytes() if target.is_file() else None
        if any(data is not None and b'\0' in data for data in (before, after)):
            binary.append(path)
            continue
        files.append({'path': path, 'before': None if before is None else decode(before),
                      'after': None if after is None else decode(after)})
    return files, binary


def gate_counts(rows):
    return {'hunks': len(rows), 'blocked_hunks': sum(bool(row.get('problems')) for row in rows),
            'structural_flags': sum(any(STRUCTURAL_MARK in item for item in row.get('problems') or []) for row in rows),
            'held_hunks': sum(any(item.startswith(HELD_MARK) for item in row.get('problems') or []) for row in rows)}


def revision_verdict(accepted, revised, previous=None):
    """(None, added) when the revised contract only adds `changes` categories to requirements the accepted one already
    has; otherwise (why it is refused, added). `added` maps each requirement id to the categories it gained. A field
    outside the intent counts as changed only when it differs from both the accepted and the previous version: an
    earlier refused change is not counted again, and undoing it is no change."""
    old_intent, new_intent = accepted.get('intent') or {}, revised.get('intent') or {}
    old = {row['id']: row for row in old_intent.get('requirements', [])}
    new = {row['id']: row for row in new_intent.get('requirements', [])}
    added = {rid: sorted(set(new[rid].get('changes', [])) - set(old.get(rid, {}).get('changes', []))) for rid in new}
    added = {(rid if rid in old else rid + ' (new)'): names for rid, names in added.items() if names}
    why = []
    if set(new) - set(old):
        why.append('adds requirement ' + ', '.join(sorted(set(new) - set(old))))
    if set(old) - set(new):
        why.append('removes requirement ' + ', '.join(sorted(set(old) - set(new))))
    for rid in sorted(set(old) & set(new)):
        if new[rid].get('text') != old[rid].get('text'):
            why.append('rewords ' + rid)
        if set(old[rid].get('changes', [])) - set(new[rid].get('changes', [])):
            why.append('removes a category from ' + rid)
    # The trace is the analysis behind the plan, not its scope: walking the path again changes no requirement.
    rest = lambda intent: {name: value for name, value in intent.items() if name not in ('requirements', 'trace')}
    if rest(old_intent) != rest(new_intent):
        why.append('changes the problem, pattern or unchanged list')
    before = accepted if previous is None else previous
    others = sorted(name for name in set(before) | set(accepted) | set(revised) if name != 'intent'
                    and revised.get(name) != before.get(name) and revised.get(name) != accepted.get(name))
    if others:
        why.append('changes ' + ', '.join(others))
    return ('; '.join(why) or None), added


def review_revisions(history, current, current_version=None):
    """(revisions, the last accepted contract) of an approved task. A backtest has no owner, so a revision counts as
    approved only when it adds categories to existing requirements; every other one leaves the earlier contract in
    force. None as the contract when the runtime archived no approved contract. `current` is the judged task's
    contract now; `current_version` its last approval (default: the last approval of the history)."""
    approvals, contracts = history['approvals'], history['contracts']
    if not approvals or any(key not in contracts for key in approvals):
        return [], None
    # The base is the first approved contract that states an intent.
    first = next((index for index, key in enumerate(approvals) if (contracts[key].get('intent') or {}).get('requirements')), 0)
    accepted = previous = contracts[approvals[first]]
    rows = []
    for version in [*approvals[first + 1:], None]:
        contract = contracts[version] if version else current
        if version is None and contract == contracts[current_version or approvals[-1]]:
            break  # the current contract is the last approved one
        why, added = revision_verdict(accepted, contract, previous)
        previous = contract
        if why is None and not added:
            continue  # the same contract approved again
        ok = why is None and version is not None
        rows.append({'version': version or 'current, not approved', 'added': added, 'accepted': ok,
                     'reason': 'adds categories to existing requirements' if ok else why or 'not approved'})
        if ok:
            accepted = contract
    return rows, accepted


def hunk_outcome(problems):
    if not problems:
        return None
    return 'awaiting owner approval' if all(item.startswith(AWAITING_MARKS) for item in problems) else 'unjustified'


def run_gate(repo, base, folder, env, promotion=None):
    """The installed runtime's deterministic justification gate on the final diff. `gate` is `ran` or
    `unavailable`: no runtime in this commit, or (`failed`) a runtime that could not judge the diff, which the
    report lists and never compares. Separate reviewer sessions never run here."""
    folder.mkdir(parents=True, exist_ok=True)
    record = {'independent': 'unavailable: separate reviewer sessions do not run in a backtest',
              'ablation': "unavailable: it reruns the task's own test commands", **(promotion or {})}
    reason = gate_ready(repo)
    if reason:
        return {**record, 'gate': 'unavailable', 'failed': False, 'reason': reason}
    try:
        # A task approved after the last look still gets the baseline its approval recorded.
        record['baseline_promoted'] = sorted({*record.get('baseline_promoted', []),
                                              *_ase(repo, ASE_PROMOTE, [str(repo)], env)})
        tasks = _ase(repo, ASE_TASKS, [str(repo)], env)
        outputs, histories = {}, {}
        for task_id in tasks:
            history = _ase(repo, ASE_HISTORY, [str(repo), task_id], env, 'approvals')
            if not history['approvals']:
                continue  # never approved: there is no approved intent to judge the diff against
            histories[task_id] = history
            gate = _ase(repo, ASE_BOOTSTRAP, ['--repo', str(repo), 'task', 'gate', task_id], env, 'status')
            hunks = _ase(repo, ASE_BOOTSTRAP, ['--repo', str(repo), 'task', 'hunks', task_id], env, 'hunks')
            write_json(folder / f'gate-{key(task_id)}.json', {'task': task_id, 'gate': gate, 'hunks': hunks})
            outputs[task_id] = (gate, hunks)
        # The latest approved task with change justification (an intent contract); any other judges nothing.
        justified = [task_id for task_id in outputs if 'change_justification' in outputs[task_id][0]]
        judged_task = justified[-1] if justified else None
        files, binary = changed_files(repo, base)
        whole_files = set()  # files the task's own diff judges as one whole-file hunk (binary, non-UTF-8, oversized)
        revisions, archived = [], True
        if judged_task is None:
            reasons = [('a task was recorded but never approved, so there is no approved intent contract'
                        if tasks and not histories else 'no managed task with an intent contract')
                       + ': the intent contract and the change ledger are missing']
            given, held, cited = {'intent': {'requirements': []}, 'entries': {}, 'task_hunks': [], 'whole': []}, [], 0
        else:
            gate, hunks = outputs[judged_task]
            # Every hunk is judged below against the last accepted intent, so the task's own per-hunk verdicts,
            # made against its current contract, are left out.
            reasons = [reason for reason in gate.get('blocked_reasons', []) + gate.get('rejected_reasons', [])
                       if reason.startswith(JUSTIFICATION_REASON) and not reason.startswith(PER_HUNK_REASON)]
            rows = hunks['hunks']
            current = _ase(repo, ASE_BOOTSTRAP, ['--repo', str(repo), 'task', 'status', judged_task], env,
                           'contract')['contract']
            # The first approved intent is the plan the backtest approves. A later task is no way around it: the
            # approvals of every approved task count as revisions of that intent, in the order the tasks were
            # recorded, whatever a task's current contract became.
            # A task with no archived intent (an unusual contract) is no plan to judge by, unless it is the judged one.
            planned = [task_id for task_id in histories if task_id == judged_task or any(
                (value.get('intent') or {}).get('requirements') for value in histories[task_id]['contracts'].values())]
            combined = {'approvals': [key for task_id in planned for key in histories[task_id]['approvals']
                                     if task_id == judged_task or key in histories[task_id]['contracts']],
                        'contracts': {key: value for task_id in planned
                                      for key, value in histories[task_id]['contracts'].items()}}
            revisions, accepted = review_revisions(combined, current, histories[judged_task]['approvals'][-1])
            archived = accepted is not None
            if not archived:
                # Without the approved contracts no revision can be checked: judge against no requirement at all.
                reasons.append('the approved contracts are not archived, so the approved intent is unknown')
            intent = (accepted or {}).get('intent') or {'requirements': []}
            whole = [row for row in rows if 'whole file' in str(row.get('header'))]
            # A backtest has no owner, so every owner_approval in the ledger is the implementer's own words: it is
            # counted and ignored, and a hunk that needs one waits for the owner.
            cited = sum('owner_approval' in row['ledger'] for row in rows if row.get('ledger'))
            given = {'intent': intent, 'entries': {row['id']: {name: value for name, value in row['ledger'].items()
                                                               if name != 'owner_approval'}
                                                   for row in rows if row.get('ledger')},
                     'task_hunks': [row['id'] for row in rows],
                     'whole': [{'id': row['id'], 'path': row['id'].rsplit('#', 1)[0], 'categories': row['categories'],
                                'structural': row.get('structural', [])} for row in whole]}
            held = hunks.get('held', [])
            whole_files = {row['id'].rsplit('#', 1)[0] for row in whole}
        # The task's gate already judged those files whole; split into lines here they would count twice.
        files = [row for row in files if row['path'] not in whole_files]
        write_json(folder / 'final-diff-input.json', {**given, 'files': files})
        final = _ase(repo, ASE_DIFF, [str(repo), str(folder / 'final-diff-input.json')], env)
        (folder / 'final-diff-input.json').unlink()
        write_json(folder / 'final-diff-hunks.json', final)
        outside = [row['id'] for row in final if not row['in_task']]
        unjudged = [path for path in binary if path not in whole_files]
        if unjudged:
            # The task's gate judges a binary file in its own diff as a whole-file hunk; one outside it is unjustified.
            reasons.append(f'{len(unjudged)} binary file(s) outside the task\'s own diff: ' + ', '.join(unjudged[:5]))
        if judged_task is not None and outside:
            # Edits made before the task's baseline (its approval) are not in the task's own diff.
            reasons.append(f'{len(outside)} final-diff hunk(s) outside the task\'s own diff: ' + ', '.join(outside[:5]))
        outcomes = Counter(hunk_outcome(row.get('problems')) for row in final)
        whole_ids = {row['id'] for row in given['whole']}
        awaiting = [{'hunk': row['id'], 'categories': row.get('categories') or [], 'whole_file': row['id'] in whole_ids}
                    for row in final if hunk_outcome(row.get('problems')) == 'awaiting owner approval']
        result = {**record, 'gate': 'ran', 'managed_task': judged_task, 'tasks': tasks, 'binary_left_out': binary,
                  'reasons': list(dict.fromkeys(reasons)), 'held': held, 'hunks_outside_task': len(outside) if judged_task else None,
                  'revisions': revisions, 'revisions_archived': archived,
                  'owner_approvals_cited': cited, 'awaiting': awaiting,
                  'unjustified_hunks': outcomes['unjustified'], 'awaiting_hunks': outcomes['awaiting owner approval'],
                  **gate_counts(final)}
        result['status'] = 'BLOCKED' if result['reasons'] or result['blocked_hunks'] else 'PASSED'
        result['outcome'] = ('passed' if result['status'] == 'PASSED' else 'unjustified'
                             if result['reasons'] or result['unjustified_hunks'] else 'awaiting owner approval')
        return result
    except (BacktestError, OSError, subprocess.SubprocessError, KeyError, TypeError) as error:
        return {**record, 'gate': 'unavailable', 'failed': True, 'reason': f'{type(error).__name__}: {error}'[:500]}


def judged(run):
    """A run whose diff is judged: it executed (a stop by a time or cost limit counts) and stayed in its copy."""
    return run.get('status') in EXECUTED and not run.get('escapes')


def finished_runs(output):
    """The run.json of each planned run that finished, read as the report reads them: a run whose folder rename
    failed keeps the `.partial` name, so it is neither re-audited nor judged, as the report counts it not run."""
    output = Path(output)
    paths = [output / 'runs' / job['id'] / 'run.json' for job in read_json(output / 'plan.json')]
    return sorted(path for path in paths if path.is_file())


def reaudit_runs(ctx):
    """Drop the stored escapes that the CLI's own spill files explain: audits before that rule counted a read of the
    file the CLI saved a large tool output in, or of its folder, as leaving the copy. A stored escape goes only when
    the audit finds it without the rule and not with it; every other one stays. run.json records what was dropped."""
    for path in finished_runs(ctx.output):
        run = read_json(path)
        stream = path.parent / 'stream.jsonl'
        if not run.get('escapes') or not stream.is_file():
            continue
        cwd = session_facts(stream)['cwd']
        cwd = Path(cwd) if cwd else None
        if cwd is None or cwd.parent.parent.name != 'r':
            continue  # not a working copy of this layout (work root/r/<run>/w)
        # The protected folders as the run saw them: its own work root, the rest as now.
        work_root = cwd.parents[2]
        protected = {**ctx.protected(), 'the work root': work_root, 'another work folder': work_root.parent}
        before, _ = audit_session(stream, cwd, protected, env=ctx.env, cli_spill=False)
        after, _ = audit_session(stream, cwd, protected, env=ctx.env)
        explained = set(before) - set(after)
        dropped = [row for row in run['escapes'] if row in explained]
        if dropped:
            earlier = run.get('reaudit') or {}
            write_json(path, {**run, 'escapes': [row for row in run['escapes'] if row not in explained],
                              'reaudit': {'rule': 'the folder of a file the CLI announced as the saved output of a '
                                                  'call is inside',
                                          'dropped': [*earlier.get('dropped', []), *dropped],
                                          'escapes_before': earlier.get('escapes_before', run['escapes']),
                                          'utc': datetime.datetime.now(datetime.timezone.utc).isoformat()}})


# ---------------------------------------------------------------- blind judging

def judge_checkout(ctx, task):
    """A plain parent checkout, without the framework, that every judge of the task reads."""
    with ctx.task_lock(task['id']):
        dest = ctx.work_root / 'j' / key(task['id'])
        if not (dest / '.git').exists():
            checkout(blind_base(ctx.work_root, ctx.repository, task), dest, task)
        return dest


def packet_folder(ctx, files):
    packet = ctx.work_root / 'p' / uuid.uuid4().hex[:10]
    packet.mkdir(parents=True)
    for name, data in files.items():
        (packet / name).write_bytes(data if isinstance(data, bytes) else data.encode('utf-8'))
    return packet


def reference_diff(ctx, task):
    """The merged human diff. judge_all writes it, one task after another, before any judge starts; implementer
    runs of a later resume can coexist with it, inside the protected output folder."""
    path = ctx.output / 'tasks' / task['id'] / 'human.diff'
    if not path.is_file():
        partial = path.with_name('human.diff.partial')
        partial.write_bytes(human_diff(ctx.repository, task))
        os.replace(partial, path)
    return path.read_bytes()


def review_items(ctx, task):
    """The fixed items every candidate of a task is judged against, each in_ticket or beyond_ticket: the manifest's
    (fixed by its author, in_ticket), or extracted once and then scoped in a separate session."""
    path = ctx.output / 'tasks' / task['id'] / 'items.json'
    if not path.is_file() and task['review_items']:
        write_json(path, {'source': 'manifest', 'items': [{'id': f'I{n}', 'item': item, 'scope': 'in_ticket',
                                                           'basis': 'fixed in the manifest'}
                                                          for n, item in enumerate(task['review_items'], 1)]})
    elif not path.is_file():
        value, model = item_session(ctx, task, 'items', ITEMS_SCHEMA, ITEMS_PROMPT, {})
        if not isinstance(value, dict) or not value.get('items'):
            raise BacktestError(f'review-item extraction returned no items; see {path.parent / "items-session"}')
        write_json(path, {'source': 'extracted', 'pattern_class': value.get('pattern_class'), 'model': model,
                          'items': [{'id': f'I{n}', 'item': row['item'], 'evidence': row.get('evidence', '')}
                                    for n, row in enumerate(value['items'], 1)]})
    stored = read_json(path)
    if stored['source'] == 'manifest' and any('scope' not in item for item in stored['items']):
        # Stored before scoping: the manifest's author fixed these items, so they stay in_ticket without a session.
        stored = {**stored, 'items': [{'scope': 'in_ticket', 'basis': 'fixed in the manifest', **item}
                                      for item in stored['items']]}
        write_json(path, stored)
    # Items a judge already graded stay as graded (all counted), so one output never mixes two item sets.
    if any('scope' not in item for item in stored['items']) and not task_graded(ctx, task['id']):
        listed = [{'id': item['id'], 'item': item['item'], 'evidence': item.get('evidence', '')} for item in stored['items']]
        value, model = item_session(ctx, task, 'scope', SCOPE_SCHEMA, SCOPE_PROMPT,
                                    {'review-items.json': json.dumps(listed, indent=1)})
        problems = validate_scopes(value, [item['id'] for item in stored['items']])
        if problems:
            raise BacktestError(f'review-item scoping failed ({"; ".join(problems)}); see {path.parent / "scope-session"}')
        scopes = {row['id']: row for row in value['items']}
        stored = {**stored, 'scope_model': model, 'items': [
            {**item, 'scope': scopes[item['id']]['scope'], 'basis': scopes[item['id']]['basis']} for item in stored['items']]}
        write_json(path, stored)
    return stored['items']


def item_session(ctx, task, kind, schema, prompt, extra):
    """(structured result, model) of one session over the ticket and the reference diff; it fails unless it finished
    inside its folders."""
    cwd = judge_checkout(ctx, task)
    folder = ctx.output / 'tasks' / task['id'] / f'{kind}-session'
    packet = packet_folder(ctx, {'ticket.md': task['ticket'], 'reference.diff': reference_diff(ctx, task), **extra})
    try:
        code, _ = run_session(judge_command(ctx, packet, schema), cwd, prompt.format(packet=packet), folder,
                              JUDGE_TIMEOUT, ctx.env)
    finally:
        discard(packet)
    facts = session_facts(folder / 'stream.jsonl')
    ctx.charge(kind, task['id'], facts['cost_usd'])
    escapes, _ = audit_session(folder / 'stream.jsonl', cwd, ctx.protected(), allowed=[packet], env=ctx.env)
    if code != 0 or escapes:
        raise BacktestError(f'review-item {kind} session failed{" (it left its folder)" if escapes else ""}; see {folder}')
    return facts['structured_output'], facts['model']


def validate_scopes(value, item_ids):
    """Problems of a scope result: each item once by id, in_ticket or beyond_ticket, with a basis."""
    rows = value.get('items') if isinstance(value, dict) else None
    if not isinstance(rows, list):
        return ['no structured result']
    problems = []
    if sorted(str(row.get('id')) if isinstance(row, dict) else '' for row in rows) != sorted(item_ids):
        problems.append('items must be scoped once each by id')
    if any(not isinstance(row, dict) or row.get('scope') not in ITEM_SCOPES or not str(row.get('basis') or '').strip()
           for row in rows):
        problems.append('each item needs a scope of ' + ' or '.join(ITEM_SCOPES) + ' and a basis')
    return problems


def counted(items):
    """The items a candidate is graded on: the in-ticket ones (items stored before scoping count as before: all)."""
    return [item for item in items if item.get('scope', 'in_ticket') == 'in_ticket']


def task_graded(ctx, task_id):
    """Whether a judge has already graded a run of this task in this output."""
    runs = {path.parent.name for path in ctx.output.glob('runs/*/run.json') if read_json(path).get('task') == task_id}
    return any(path.parent.name.rsplit('-', 1)[0] in runs for path in ctx.output.glob('judgments/*/grade.json'))


def validate_grade(grade, item_ids):
    if not isinstance(grade, dict):
        return ['no structured result']
    problems = [f'{name}: score must be 0-2' for name in CRITERIA
                if not isinstance(grade.get(name), dict) or grade[name].get('score') not in (0, 1, 2)]
    rows = grade.get('review_items') if isinstance(grade.get('review_items'), list) else []
    ids = [row.get('id') for row in rows if isinstance(row, dict)]
    if sorted(ids) != sorted(item_ids):
        problems.append('review items must be graded once each by id: got ' + ', '.join(map(str, ids)))
    if any(not isinstance(row, dict) or row.get('status') not in ITEM_CREDIT for row in rows):
        problems.append('item status must be covered, partly or missed')
    return problems


def score(grade):
    rows = grade['review_items']
    coverage = sum(ITEM_CREDIT[row['status']] for row in rows) / len(rows) if rows else 1.0
    missed = sum(1.0 - ITEM_CREDIT[row['status']] for row in rows)
    return sum(grade[name]['score'] for name in CRITERIA) + 2 * coverage, missed


def judge_one(ctx, run, number, task, items):
    folder = ctx.output / 'judgments' / f'{run["id"]}-{number}'
    if (folder / 'grade.json').is_file():
        return read_json(folder / 'grade.json')
    refused = ctx.allows()
    if refused:
        return {'candidate': run['id'], 'judge': number, 'valid': False, 'problems': [refused]}
    counted = False
    try:
        run_dir = ctx.output / 'runs' / run['id']
        cwd = judge_checkout(ctx, task)
        packet = packet_folder(ctx, {
            'ticket.md': task['ticket'], 'reference.diff': reference_diff(ctx, task),
            'candidate.diff': (run_dir / 'candidate.diff').read_bytes(),
            'candidate-reply.md': (run_dir / 'final.md').read_bytes(),
            'review-items.json': json.dumps([{'id': item['id'], 'item': item['item']} for item in items], indent=1)})
        try:
            code, seconds = run_session(judge_command(ctx, packet, GRADE_SCHEMA), cwd,
                                        JUDGE_PROMPT.format(packet=packet, rubric=RUBRIC), folder, JUDGE_TIMEOUT, ctx.env)
        finally:
            discard(packet)
        facts = session_facts(folder / 'stream.jsonl')
        ctx.charge('judge', f'{run["id"]}-{number}', facts['cost_usd'])
        ctx.session_ended(harness_error=code != 0 or facts['is_error'] is not False)
        counted = True
        # A judge that reached the work root, the output or the repositories could have learned the version.
        escapes, _ = audit_session(folder / 'stream.jsonl', cwd, ctx.protected(), allowed=[packet], env=ctx.env)
        grade = facts['structured_output']
        problems = ((['session did not finish: exit ' + str(code)] if code != 0 else [])
                    + [f'left its folder: {row}' for row in escapes] + validate_grade(grade, [item['id'] for item in items]))
        total, missed = score(grade) if not problems else (None, None)
        record = {'candidate': run['id'], 'judge': number, 'valid': not problems, 'problems': problems,
                  'score': total, 'missed': missed, 'grade': grade, 'cost_usd': facts['cost_usd'],
                  'model': facts['model'], 'seconds': seconds, 'rubric': RUBRIC_ID}
        # Only a valid grade is final; an invalid one is kept beside it and the next judge command retries.
        name = 'grade.json' if not problems else f'invalid-{len(list(folder.glob("invalid-*.json"))) + 1}.json'
        write_json(folder / name, record)
        return record
    except (BacktestError, OSError, subprocess.SubprocessError) as error:
        # Not persisted as a grade: the next judge command retries it; the other judgments go on.
        if not counted:
            ctx.session_ended(harness_error=True)
        return {'candidate': run['id'], 'judge': number, 'valid': False, 'problems': [f'harness error: {error}']}


def check_rubric(output):
    """Refuse an output that holds grades under another judge prompt, rubric, schema or item credit."""
    other = sorted({str(read_json(path).get('rubric')) for path in Path(output).glob('judgments/*/grade.json')}
                   - {RUBRIC_ID})
    if other:
        raise BacktestError(f'{output} holds grades under another judge prompt or rubric ({", ".join(other)}; '
                            f'now {RUBRIC_ID}); judge a copy of its config, plan, tasks and runs without judgments')


def judge_all(ctx, judges):
    config = read_json(ctx.output / 'config.json')
    ctx.repository = Path(config['repository'])
    tasks = {task_id: read_json(ctx.output / 'tasks' / task_id / 'task.json') for task_id in config['tasks']}
    check_rubric(ctx.output)
    reaudit_runs(ctx)
    runs = [read_json(path) for path in finished_runs(ctx.output)]
    items, failures = {}, []
    for task_id, task in tasks.items():
        if any(run['task'] == task_id and judged(run) for run in runs):
            try:
                # One task after another, before the parallel judges: no two judges race on writing it.
                reference_diff(ctx, task)
                items[task_id] = counted(review_items(ctx, task))
            except (BacktestError, OSError, subprocess.SubprocessError) as error:
                failures.append(f'{task_id}: {error}')
    jobs = [(run, number) for run in runs if judged(run) and run['task'] in items for number in range(1, judges + 1)]
    random.shuffle(jobs)  # no order effect between versions
    with cf.ThreadPoolExecutor(max_workers=ctx.workers) as pool:
        results = list(pool.map(lambda job: judge_one(ctx, job[0], job[1], tasks[job[0]['task']],
                                                      items[job[0]['task']]), jobs))
    return results, failures


# ---------------------------------------------------------------- statistics and verdicts

def permutation_p(old, new):
    """Two-sided p of the difference in means under random relabelling of the runs (exact when small)."""
    pooled, size = [*old, *new], len(new)
    observed = abs(statistics.fmean(new) - statistics.fmean(old))

    def extreme(picked):
        a = [pooled[i] for i in picked]
        b = [pooled[i] for i in range(len(pooled)) if i not in picked]
        return abs(statistics.fmean(a) - statistics.fmean(b)) >= observed - 1e-9

    if math.comb(len(pooled), size) <= EXACT_LIMIT:
        splits = [set(chosen) for chosen in itertools.combinations(range(len(pooled)), size)]
        return sum(map(extreme, splits)) / len(splits)
    generator = random.Random(0)
    hits = sum(extreme(set(generator.sample(range(len(pooled)), size))) for _ in range(SAMPLES))
    return (hits + 1) / (SAMPLES + 1)


def sign_flip_p(deltas):
    """Two-sided p of the mean per-task difference under random signs (paired permutation test)."""
    if not deltas:
        return 1.0
    observed = abs(sum(deltas))
    if 2 ** len(deltas) <= EXACT_LIMIT * 8:
        sums = {0.0: 1}
        for delta in deltas:
            following = defaultdict(int)
            for value, count in sums.items():
                following[round(value + delta, 9)] += count
                following[round(value - delta, 9)] += count
            sums = following
        return sum(count for value, count in sums.items() if abs(value) >= observed - 1e-9) / 2 ** len(deltas)
    generator = random.Random(0)
    hits = sum(abs(sum(delta if generator.random() < 0.5 else -delta for delta in deltas)) >= observed - 1e-9
               for _ in range(SAMPLES))
    return (hits + 1) / (SAMPLES + 1)


def judge_spread(scores):
    """How far a run's judges disagree around its median: the narrowest range that holds more than half of them (both
    of two, the closest two of three), so a judge the median leaves out does not raise the bar a verdict must clear."""
    ordered, majority = sorted(scores), len(scores) // 2 + 1
    return min(ordered[start + majority - 1] - ordered[start] for start in range(len(ordered) - majority + 1))


def task_verdict(old, new, judge_spread=0.0):
    """better / worse / no measurable difference, and whether this many runs can tell at all."""
    if not old or not new:
        return {'verdict': 'not measured', 'delta': None, 'p': None,
                'sample': 'too small to tell: a version has no judged run'}
    delta = statistics.fmean(new) - statistics.fmean(old)
    separated = min(new) > max(old) or max(new) < min(old)
    clear = separated and abs(delta) >= MIN_DELTA and abs(delta) > judge_spread
    verdict = ('better' if delta > 0 else 'worse') if clear else 'no measurable difference'
    p = permutation_p(old, new)
    # Equal groups have two most extreme relabellings (one per direction), unequal groups one.
    floor = (2 if len(old) == len(new) else 1) / math.comb(len(old) + len(new), len(new))
    if floor >= ALPHA:
        sample = (f'too small to tell: with {len(old)} old and {len(new)} new runs even a clean split happens by '
                  f'chance (smallest possible p {min(floor, 1.0):.2f}); indicative only')
    else:
        sample = f'p {p:.3f}' + ('' if p < ALPHA else ': not significant')
    return {'verdict': verdict, 'delta': round(delta, 2), 'p': round(p, 4), 'sample': sample}


def overall_verdict(deltas):
    if not deltas:
        return {'verdict': 'not measured', 'tasks': 0, 'mean_delta': None, 'p': None,
                'sample': 'too small to tell: no task was measured in both versions'}
    p, mean = sign_flip_p(deltas), statistics.fmean(deltas)
    verdict = ('better' if mean > 0 else 'worse') if p < ALPHA and mean else 'no measurable difference'
    floor = 2 / 2 ** len(deltas)
    sample = (f'too small to tell: {len(deltas)} tasks cannot reach p < {ALPHA} (smallest possible p {floor:.2f})'
              if floor >= ALPHA else f'paired sign-flip test over {len(deltas)} tasks, p {p:.3f}')
    return {'verdict': verdict, 'tasks': len(deltas), 'mean_delta': round(mean, 2), 'p': round(p, 4), 'sample': sample}


def _mean(values):
    values = [value for value in values if value is not None]
    return round(statistics.fmean(values), 2) if values else None


def summarize_output(output):
    output = Path(output)
    config, plan = read_json(output / 'config.json'), read_json(output / 'plan.json')
    runs = {}
    for job in plan:
        path = output / 'runs' / job['id'] / 'run.json'
        runs[job['id']] = {**job, **(read_json(path) if path.is_file() else {'status': 'not run'})}
    grades, invalid = defaultdict(list), defaultdict(int)
    for path in sorted(output.glob('judgments/*/grade.json')):
        row = read_json(path)
        grades[row['candidate']].append(row)
    for path in output.glob('judgments/*/invalid-*.json'):
        invalid[read_json(path)['candidate']] += 1
    # A run with fewer valid judges than the others has a median that one judge can move.
    judges = max((len(rows) for rows in grades.values()), default=0)
    tasks, deltas = {}, []
    for task_id in config['tasks']:
        meta = read_json(output / 'tasks' / task_id / 'task.json')
        items_path = output / 'tasks' / task_id / 'items.json'
        versions = {}
        for arm in ARMS:
            rows = [run for run in runs.values() if run['task'] == task_id and run['arm'] == arm]
            scored = []
            for run in rows:
                valid = grades.get(run['id'], [])
                if judged(run) and valid:
                    scores = [grade['score'] for grade in valid]
                    # The median: with three judges, one who reads the rubric differently does not move the run.
                    scored.append({'run': run['id'], 'status': run['status'], 'score': statistics.median(scores),
                                   'judge_spread': judge_spread(scores), 'judges': len(valid),
                                   'missed_items': statistics.median(grade['missed'] for grade in valid),
                                   'pattern': statistics.median(grade['grade']['pattern']['score'] for grade in valid),
                                   'diff_lines': run['diff']['lines']})
            scores = [row['score'] for row in scored]
            statuses = Counter(run['status'] for run in rows)
            executed = [run for run in rows if run['status'] in EXECUTED]
            gated = [run['gate_result'] for run in executed if run.get('gate') == 'ran']
            versions[arm] = {
                'planned': len(rows), 'ok': statuses['ok'], 'failed': statuses['failed'],
                'timeout': statuses['timeout'], 'not_run': len(rows) - sum(statuses[name] for name in EXECUTED),
                'escaped': sum(bool(run.get('escapes')) for run in rows), 'judged': len(scored),
                'reaudited': [{'run': run['id'], 'dropped': run['reaudit']['dropped'],
                               'remaining': len(run.get('escapes') or [])} for run in rows if run.get('reaudit')],
                'invalid_judgments': sum(invalid[run['id']] for run in rows),
                'fewer_judges': sum(row['judges'] < judges for row in scored)
                + (sum(judged(run) and not grades.get(run['id']) for run in rows) if judges else 0),
                'mean': _mean(scores), 'min': min(scores) if scores else None, 'max': max(scores) if scores else None,
                'stdev': round(statistics.stdev(scores), 2) if len(scores) > 1 else None,
                'missed_items': _mean(row['missed_items'] for row in scored),
                'pattern': _mean(row['pattern'] for row in scored),
                'diff_lines': _mean(row['diff_lines'] for row in scored),
                'judge_spread': _mean(row['judge_spread'] for row in scored) or 0.0,
                'framework_paths_touched': sum(bool(run.get('framework_paths_touched')) for run in rows),
                'outside_paths': sum(bool(run.get('outside_paths')) for run in rows),
                'gate': dict(Counter(run.get('gate', 'not recorded') for run in executed)),
                'gate_failed': sum(bool((run.get('gate_result') or {}).get('failed')) for run in executed),
                'gate_reasons': sorted({(run.get('gate_result') or {}).get('reason') for run in executed
                                        if run.get('gate') == 'unavailable'} - {None}),
                'managed_task': sum(bool(result.get('managed_task')) for result in gated),
                'gate_passed': sum(result.get('status') == 'PASSED' for result in gated),
                'outcomes': {name: sum(result.get('outcome') == name for result in gated) for name in OUTCOMES},
                'revisions': [{'run': run['id'], **row} for run in executed if run.get('gate') == 'ran'
                              for row in (run['gate_result'].get('revisions') or [])],
                'awaiting': [{'run': run['id'], **row} for run in executed if run.get('gate') == 'ran'
                             for row in (run['gate_result'].get('awaiting') or [])],
                **{name: _mean(result.get(name) for result in gated)
                   for name in ('blocked_hunks', 'structural_flags', 'held_hunks', 'owner_questions',
                                'hunks_outside_task', 'unjustified_hunks', 'awaiting_hunks', 'owner_approvals_cited')},
                'cost_usd': round(sum(run.get('cost_usd') or 0.0 for run in rows), 2), 'runs': scored}
        old = [row['score'] for row in versions['old']['runs']]
        new = [row['score'] for row in versions['new']['runs']]
        verdict = task_verdict(old, new, max(versions['old']['judge_spread'], versions['new']['judge_spread']))
        gates = {arm: sorted(versions[arm]['gate']) for arm in ARMS}
        failed = versions['old']['gate_failed'] + versions['new']['gate_failed']
        if failed or len(gates['old']) > 1 or len(gates['new']) > 1 or (
                gates['old'] and gates['new'] and gates['old'] != gates['new']):
            # A run judged with its gate is never compared with one judged without, and a failed gate is no result.
            verdict = {'verdict': 'not comparable', 'delta': None, 'p': None,
                       'sample': f'gate {"/".join(gates["old"]) or "-"} in old, {"/".join(gates["new"]) or "-"} in new'
                                 + (f'; the gate failed in {failed} run(s), see gate.json' if failed else '')}
        if verdict['delta'] is not None:
            deltas.append(verdict['delta'])
        stored = read_json(items_path)['items'] if items_path.is_file() else None
        tasks[task_id] = {'human_diff': meta['human_diff'], 'review_items': len(counted(stored)) if stored else None,
                          'beyond_ticket_items': [{'id': item['id'], 'item': item['item'], 'basis': item.get('basis', '')}
                                                  for item in stored or [] if item not in counted(stored)],
                          'versions': versions, **verdict}
    spend = ledger(output)
    summary = {'config': config, 'tasks': tasks, 'overall': overall_verdict(deltas), 'max_score': MAX_SCORE,
               'cost_usd': round(sum(row['cost_usd'] for row in spend), 2),
               'sessions': dict(Counter(row['kind'] for row in spend)),
               'judge_models': sorted({str(row.get('model')) for rows in grades.values() for row in rows})}
    write_json(output / 'summary.json', summary)
    (output / 'report.md').write_text(report_text(summary), encoding='utf-8')
    return summary


def _cell(version):
    runs = f'{version["judged"]}/{version["planned"]} judged'
    if version['mean'] is None:
        return f'- ({runs})'
    return f'{version["mean"]} ({version["min"]:.1f}-{version["max"]:.1f}; {runs})'


def report_text(summary):
    config, overall, sessions = summary['config'], summary['overall'], summary['sessions']
    lines = [f'# Backtest: framework {config["old"][:9]} (old) vs {config["new"][:9]} (new)', '',
             f'Tasks {len(summary["tasks"])}, {config["runs"]} implementer runs per task and version, '
             f'score 0-{summary["max_score"]}. Overall: **{overall["verdict"]}** '
             f'(mean difference {overall["mean_delta"]}; {overall["sample"]}).', '',
             '| task | human diff lines | old mean (min-max) | new mean (min-max) | difference | pattern 0-2 old -> new '
             '| missed items old -> new | diff lines old -> new | verdict |', '|---|---|---|---|---|---|---|---|---|']
    for task_id, task in summary['tasks'].items():
        old, new = task['versions']['old'], task['versions']['new']
        lines.append(f'| {task_id} | {task["human_diff"]["lines"]} | {_cell(old)} | {_cell(new)} | {task["delta"]} '
                     f'| {old["pattern"]} -> {new["pattern"]} | {old["missed_items"]} -> {new["missed_items"]} '
                     f'| {old["diff_lines"]} -> {new["diff_lines"]} | {task["verdict"]}; {task["sample"]} |')
    lines += ['', '## Review items beyond the ticket', '',
              'Items taken from the reference that a separate session marked as neither asked for nor needed by the '
              'ticket; they are not graded and never lower a score.', '']
    lines += [f'- {task_id} {item["id"]}: {item["item"]} ({item["basis"]})' for task_id, task in summary['tasks'].items()
              for item in task.get('beyond_ticket_items') or []] or ['- none']
    lines += ['', '## Gate', '', "Each version's own installed runtime ran its deterministic justification gate on the "
              'final diff (intent contract, ledger, hunks); counts are means over the runs where it ran.', '',
              '| task | gate old | gate new | managed task old / new | passed / awaiting owner approval / unjustified old '
              '| same new | unjustified hunks old -> new | awaiting-approval hunks old -> new | blocked hunks old -> new '
              '| new file, registration or global handler without implements chain old -> new '
              '| held hunks old -> new | held owner questions old -> new | hunks outside the task old -> new |',
              '|---|---|---|---|---|---|---|---|---|---|---|---|---|']
    for task_id, task in summary['tasks'].items():
        old, new = task['versions']['old'], task['versions']['new']

        def states(version):
            return ', '.join(f'{name} {count}' for name, count in sorted(version.get('gate', {}).items())) or '-'
        def split(version):
            return ' / '.join(str((version.get('outcomes') or {}).get(name, '-')) for name in OUTCOMES)
        lines.append(f'| {task_id} | {states(old)} | {states(new)} | {old.get("managed_task")} / {new.get("managed_task")} '
                     f'| {split(old)} | {split(new)} '
                     f'| {old.get("unjustified_hunks")} -> {new.get("unjustified_hunks")} '
                     f'| {old.get("awaiting_hunks")} -> {new.get("awaiting_hunks")} '
                     f'| {old.get("blocked_hunks")} -> {new.get("blocked_hunks")} '
                     f'| {old.get("structural_flags")} -> {new.get("structural_flags")} '
                     f'| {old.get("held_hunks")} -> {new.get("held_hunks")} '
                     f'| {old.get("owner_questions")} -> {new.get("owner_questions")} '
                     f'| {old.get("hunks_outside_task")} -> {new.get("hunks_outside_task")} |')
    lines += ['', 'Unjustified: no approved task or ledger, a bad reason or chain, a held finding, a hunk outside the '
              "task's diff. Awaiting owner approval: an in-ticket hunk whose requirement does not list a category it "
              'touches, or a whole file; a backtest has no owner to approve it, so ledger owner approvals are ignored. '
              'Ledger owner approvals cited per run, old -> new: '
              + ', '.join(f'{task_id} {task["versions"]["old"].get("owner_approvals_cited")} -> '
                          f'{task["versions"]["new"].get("owner_approvals_cited")}' for task_id, task in summary['tasks'].items())
              + '.', '', '## Revisions', '',
              'A revision counts as approved only when it adds categories to requirements the approved intent already has; '
              'any other leaves the earlier intent in force for the gate.', '']
    listed = [(task_id, arm, row) for task_id, task in summary['tasks'].items()
              for arm, version in task['versions'].items() for row in version.get('revisions') or []]
    lines += [f'- {task_id} {arm} {row["run"]} {row["version"]}: added '
              + ('; '.join(f'{rid}: {", ".join(names)}' for rid, names in row['added'].items()) or 'no category')
              + f' -> {"accepted" if row["accepted"] else "refused"} ({row["reason"]})'
              for task_id, arm, row in listed] or ['- none']
    lines += ['', '## Awaiting owner approval', '',
              'Hunks justified in the ticket that touch a category their requirement does not list, or a whole file; a '
              'backtest has no owner, so owner approvals written into the ledger are counted above and ignored.', '']
    waiting = [(task_id, arm, row) for task_id, task in summary['tasks'].items()
               for arm, version in task['versions'].items() for row in version.get('awaiting') or []]
    lines += [f'- {task_id} {arm} {row["run"]} {row["hunk"]}: '
              + (', '.join(row['categories']) or 'no category') + (' (whole file)' if row['whole_file'] else '')
              for task_id, arm, row in waiting] or ['- none']
    unavailable = [(task_id, arm, reason) for task_id, task in summary['tasks'].items()
                   for arm, version in task['versions'].items() for reason in version.get('gate_reasons', [])]
    if unavailable:
        lines += ['', 'Gate unavailable: ' + '; '.join(f'{task_id} {arm}: {reason}' for task_id, arm, reason in unavailable)]
    gaps = [(task_id, arm, version) for task_id, task in summary['tasks'].items()
            for arm, version in task['versions'].items()
            if any(version.get(name) for name in ('failed', 'timeout', 'not_run', 'escaped', 'invalid_judgments',
                                                  'fewer_judges', 'framework_paths_touched', 'outside_paths',
                                                  'gate_failed'))]
    lines += ['', '## Evidence kinds', '',
              f'- Executed: {sessions.get("implement", 0)} implementer, {sessions.get("judge", 0)} judge, '
              f'{sessions.get("items", 0)} review-item, {sessions.get("scope", 0)} item-scope and '
              f'{sessions.get("canary", 0)} canary sessions; total reported '
              f'cost {summary["cost_usd"]} USD. Implementer sessions ran with the framework installed project-locally '
              'from each commit; the target project\'s own tests and build ran only through allowed_commands. After each '
              "session the version's installed runtime ran its deterministic justification gate on the final diff "
              '(gate: ran); where it could not run, the run says gate: unavailable and is never compared with a gated one.',
              '- Judged: blind Claude-family judge sessions (same model family as the implementer, so not a '
              'cross-family judgment); each compares one diff with the merged human diff under the fixed rubric. '
              'Runs stopped by their own time or cost limit are judged on what they left; sessions ended by a crash, '
              'an outage or a usage limit are not results and are retried on a rerun.',
              '- Unavailable: separate reviewer sessions (blind reader, ticket-author view, complexity session), hunk '
              'ablation and other `ase` commands that run commands or sessions, CI, and owner answers; implementer '
              'sessions were told so. Blindness rests on a parent-only copy, CLI permissions and a post-run audit '
              'of implementer and judge tool calls (a run or judgment that reached a protected folder, a folder above '
              'one or an unresolvable path is not used), not on an operating-system sandbox.']
    reaudited = [(task_id, arm, row) for task_id, task in summary['tasks'].items()
                 for arm, version in task['versions'].items() for row in version.get('reaudited') or []]
    if reaudited:
        lines += ['', '## Re-audited runs', '', 'An earlier audit counted reading the file the CLI saved a large tool '
                  "output in, named in the session's own tool result, or a file tool's reading of that file's folder, "
                  'as leaving the copy. The re-audit dropped only those escapes:', '']
        lines += [f'- {task_id} {arm} {row["run"]}: dropped {len(row["dropped"])}, {row["remaining"]} remain: '
                  + '; '.join(row['dropped']) for task_id, arm, row in reaudited]
    if gaps:
        lines += ['', '## Gaps', '']
        lines += [f'- {task_id} {arm}: failed {version["failed"]}, timeout {version["timeout"]}, not run '
                  f'{version["not_run"]}, reached a protected folder {version["escaped"]}, touched other outside '
                  f'paths {version["outside_paths"]}, invalid judgments {version["invalid_judgments"]}, judged by '
                  f'fewer judges than the other runs {version.get("fewer_judges", 0)}, edited '
                  f'framework files {version["framework_paths_touched"]}, gate failed {version.get("gate_failed", 0)}'
                  for task_id, arm, version in gaps]
    if len(summary.get('judge_models', [])) > 1:  # one median would mix them
        lines += ['', 'Judged by several models: ' + ', '.join(summary['judge_models'])]
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------- commands

def prepare_output(ctx, manifest, old, new, runs, claude_version):
    config_path = ctx.output / 'config.json'
    wanted = {'manifest_sha256': manifest['sha256'], 'repository': manifest['repository'], 'old': old, 'new': new,
              'runs': runs, 'tasks': [task['id'] for task in manifest['tasks']]}
    if config_path.is_file():
        config = read_json(config_path)
        if any(config.get(name) != value for name, value in wanted.items()):
            raise BacktestError(f'{ctx.output} holds another backtest; choose a new --output')
        return config
    ctx.output.mkdir(parents=True, exist_ok=True)
    for task in manifest['tasks']:
        # The merged diff itself is written only when judging starts (reference_diff).
        stats = diff_stats(decode(human_diff(manifest['repository'], task)))
        write_json(ctx.output / 'tasks' / task['id'] / 'task.json', {**task, 'human_diff': stats})
    plan, used = [], set()
    for task in manifest['tasks']:
        for arm in ARMS:
            for repetition in range(1, runs + 1):
                rid = 'r' + uuid.uuid4().hex[:6]
                while rid in used:
                    rid = 'r' + uuid.uuid4().hex[:6]
                used.add(rid)
                plan.append({'id': rid, 'task': task['id'], 'arm': arm, 'repetition': repetition})
    random.shuffle(plan)
    write_json(ctx.output / 'plan.json', plan)
    config = {**wanted, 'manifest': manifest['path'], 'created_utc': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'claude_version': claude_version, 'model': ctx.model, 'judge_model': ctx.judge_model,
              'setting_sources': SETTING_SOURCES, 'framework_subjects': {
                  arm: decode(git(ctx.framework_source, 'log', '-1', '--format=%s', commit)).strip()
                  for arm, commit in (('old', old), ('new', new))}}
    write_json(config_path, config)
    return config


def cmd_check(args):
    manifest = load_manifest(args.manifest)
    rows = inspect_tasks(manifest)
    for row in rows:
        print(f'{row["id"]}: parent {row["parent"][:9]} merged {row["merged"][:9]}, human diff {row["human_diff"]["files"]} '
              f'files / {row["human_diff"]["lines"]} lines, ticket {row["ticket_chars"]} chars, review items '
              f'{row["review_items"]}' + (f', TICKET QUOTES {len(row["overlap"])} MERGED LINE(S)' if row['overlap'] else ''))
    quoting = [row['id'] for row in rows if row['overlap']]
    if quoting:
        print('Tickets that quote merged lines are not blind inputs: ' + ', '.join(quoting))
    return 1 if quoting else 0


def _context(args, output, work_root):
    return Context(output, work_root, claude_command(args.claude), model=args.model, judge_model=args.judge_model,
                   session_budget=args.session_budget_usd, budget=args.budget_usd, workers=args.workers,
                   keep=args.keep, session_timeout=args.session_timeout, framework_source=args.framework_source)


def work_root_for(args, repository, output):
    """A fresh folder inside --work-root (default: the system temp folder); only that folder is removed later."""
    parent = Path(args.work_root or Path(tempfile.gettempdir()) / 'asebt').resolve()
    check_locations(parent, output, repository, args.framework_source)
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix='bt', dir=parent)).resolve()


def cmd_run(args):
    manifest = load_manifest(args.manifest)
    old, new = (resolve_commit(args.framework_source, value) for value in (args.old, args.new))
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    output = Path(args.output or OUTPUT_ROOT / stamp).resolve()
    quoting = [row['id'] for row in inspect_tasks(manifest) if row['overlap']]
    if quoting and not args.allow_ticket_overlap:
        raise BacktestError('tickets quote merged lines (run check): ' + ', '.join(quoting))
    if args.judges:
        check_rubric(output)  # before any session: a resumed output would be refused only after its runs
    work_root = work_root_for(args, manifest['repository'], output)
    try:
        ctx = _context(args, output, work_root)
        ctx.repository = Path(manifest['repository'])
        version = subprocess.run([*ctx.claude, '--version'], capture_output=True, stdin=subprocess.DEVNULL,
                                 timeout=120, env=ctx.env)
        prepare_output(ctx, manifest, old, new, args.runs, decode(version.stdout).strip())
        # Both first installs run their checkout's fixture tests; they are independent, so in parallel.
        with cf.ThreadPoolExecutor(max_workers=2) as pool:
            frameworks = dict(zip(ARMS, pool.map(lambda pair: warm_up(ctx, *pair), (('old', old), ('new', new)))))
        tasks = {task['id']: task for task in manifest['tasks']}
        plan = read_json(output / 'plan.json')
        unfinished = 0
        with cf.ThreadPoolExecutor(max_workers=args.workers) as pool:
            for record in pool.map(lambda job: implement_one(ctx, job, tasks[job['task']], frameworks[job['arm']]), plan):
                unfinished += record['status'] not in EXECUTED
                print(record['id'], record['task'], record['status'], record.get('error', ''),
                      'ESCAPED' if record.get('escapes') else '', flush=True)
        results, failures = judge_all(ctx, args.judges) if args.judges else ([], [])
        for failure in failures:
            print('judging:', failure, flush=True)
        summary = summarize_output(output)
    finally:
        if not args.keep:
            discard(work_root)
    print(f'{summary["overall"]["verdict"]} ({summary["overall"]["sample"]}); spent {summary["cost_usd"]} USD -> '
          f'{output / "report.md"}')
    # 3: the output is incomplete (a harness error, the budget, or an invalid judgment); rerun to continue.
    return 3 if unfinished or failures or any(not row.get('valid') for row in results) else 0


def cmd_judge(args):
    output = Path(args.output).resolve()
    config = read_json(output / 'config.json')
    work_root = work_root_for(args, config['repository'], output)
    try:
        ctx = _context(args, output, work_root)
        results, failures = judge_all(ctx, args.judges)
        for failure in failures:
            print('judging:', failure, flush=True)
        summary = summarize_output(output)
    finally:
        if not args.keep:
            discard(work_root)
    print(f'{summary["overall"]["verdict"]} ({summary["overall"]["sample"]}) -> {output / "report.md"}')
    return 3 if failures or any(not row.get('valid') for row in results) else 0


def cmd_report(args):
    summary = summarize_output(args.output)
    print(f'{summary["overall"]["verdict"]} ({summary["overall"]["sample"]}) -> {Path(args.output) / "report.md"}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', help='Validate the manifest and check the tickets for quoted solutions')
    check.add_argument('--manifest', type=Path, required=True)
    sessions = argparse.ArgumentParser(add_help=False)
    sessions.add_argument('--claude', default=CLAUDE, help='Claude CLI executable (a .py file runs under this Python)')
    sessions.add_argument('--model', help='Model for every session (default: the CLI default)')
    sessions.add_argument('--judge-model', help='Model for judge sessions (default: --model)')
    sessions.add_argument('--workers', type=int, default=4)
    sessions.add_argument('--budget-usd', type=float, help='Start no new session once this much is spent in --output')
    sessions.add_argument('--session-budget-usd', type=float, help="Each session's --max-budget-usd")
    sessions.add_argument('--session-timeout', type=int, default=SESSION_TIMEOUT)
    sessions.add_argument('--work-root', type=Path, help='Folder outside both repositories that gets a fresh, '
                                                         'removed-afterwards subfolder (default: the system temp folder)')
    sessions.add_argument('--keep', action='store_true', help='Keep the run working copies afterwards')
    sessions.add_argument('--framework-source', type=Path, default=FRAMEWORK, help=argparse.SUPPRESS)
    run = commands.add_parser('run', parents=[sessions], help='Run implementer sessions, judge them and report')
    run.add_argument('--manifest', type=Path, required=True)
    run.add_argument('--old', required=True, help='Framework commit before the change')
    run.add_argument('--new', required=True, help='Framework commit with the change')
    run.add_argument('--runs', type=int, default=2, help='Implementer runs per task and version')
    run.add_argument('--judges', type=int, default=3, help='Blind judge sessions per candidate diff (0: none)')
    run.add_argument('--output', type=Path, help='Output folder (default: a new one under outputs/backtest/)')
    run.add_argument('--allow-ticket-overlap', action='store_true', help='Run although a ticket quotes merged lines')
    judge = commands.add_parser('judge', parents=[sessions], help='Judge candidates that have no grade yet')
    judge.add_argument('--output', type=Path, required=True)
    judge.add_argument('--judges', type=int, default=3)
    report = commands.add_parser('report', help='Aggregate an output folder into summary.json and report.md')
    report.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if getattr(args, 'runs', 1) < 1 or getattr(args, 'judges', 0) < 0 or getattr(args, 'workers', 1) < 1:
        parser.error('--runs and --workers must be at least 1, --judges at least 0')
    try:
        return {'check': cmd_check, 'run': cmd_run, 'judge': cmd_judge, 'report': cmd_report}[args.command](args)
    except BacktestError as error:
        print('backtest: ' + str(error), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
