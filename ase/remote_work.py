from pathlib import Path
import re
import subprocess
import textwrap

from . import remote_remarks, workspace_state
from .core import redact
from .findings import owner_line
from .framework import short
from .inspection import safe_git
from .obligations import (HEADS_KIND, _evaluate_recorded, describe, dropped_subtasks, decoded, elsewhere, handed_over, is_local, judged_again, last_whole, only_elsewhere, open_items, open_results, results_of,
                          RECORDS_KIND, _step_items, plan_steps, step_statuses, technical_lines)
from .native_paths import state_io
from .profiles import COMMAND_KINDS, RECORDED_KINDS, VERDICT_ROLES, is_recorded
from .repositories import _resources, declared_repositories
from .remote_report import DECLARED, WHOLE_DIFF, owner_notes, refuse_closed
from .review.hunks import CATEGORIES
from .state import append_event, hash_value, read_record, transaction, write_record
from .store import now
from .tasks import TaskService, approval_hint, approval_words, finish_command, refined_since
from .workspace_state import WORKSPACE_REPOSITORY, git_top, in_git

RECORDED = "RECORDED"
COMPLETING = ("APPROVED", RECORDED)
ROLES = ("investigate", "implement", "recheck", *VERDICT_ROLES)
TITLES = {"investigate": "QUESTIONS", "implement": "IMPLEMENTATION", "recheck": "SECOND LOOK", "ac": "ACCEPTANCE", "review": "CODE REVIEW"}
BRIEF_EVENT = "remote_brief"
NOTES_FILE = ".devframework/remote.md"
NOTES_LIMIT_BYTES = 4096
MOVABLE_KINDS = COMMAND_KINDS - {"probe"} | RECORDED_KINDS
KEPT_FIELDS = ("id", "kind", "parser", "required", "clauses", "role", "by")
RECORDED_NOTE = ("The code is on another machine, so nothing was verified here: this status rests on the results and "
                 "separate verdicts the lead recorded at the repository's current commit. The change ledger, the lead "
                 "passes and the test-adequacy session of a local task are not part of it.")
BUGFIX_NOTE = (" The cause of the bug and a test that failed before the fix were not checked here either: they are only as "
               "good as the reports from there.")
NO_GIT_NOTE = "This workspace is no Git repository, so files changed here were not looked for."
MERGE_CHECK_NOTE = ("The repository is on another machine: branch, diff size and protected files were not checked "
                    "here. The review there covers them; server-side enforcement is not assumed.")

TEST_KEPT = ("For a test you remove or merge as a repeat name the test that stays and show that it keeps every input (also another order "
             "or place) and every checked result (also that nothing was written). The number of tests or lines is no measure.")
PLAIN_VARIANT = ("For everything beyond the plain way (a cache, lock, concurrent collection, own exception type, retry, swallowed error, "
                 "extra layer or option) run the plainer variant in a temporary copy and name one concrete case where its result "
                 "differs and the caller in this project that reaches it (file:line); a case only your trial makes, like threads you start "
                 "yourself, is none. Try a cache both without it and with a plain collection, concurrent access with the calls that really overlap and "
                 "the number of outside requests, an own exception with the code that catches its base type and the code that reads each "
                 "added field, a swallowed error with the place it becomes visible and the refusal that still holds. What it is meant "
                 "for or how long it lives is no case. What a requirement or the plan names stays, only its form is compared. ")
IMPLEMENT_RULES = (
    "Make the smallest complete change, the way this project already does it: read two or three similar places first and "
    "name them (file:line).",
    "Shared code that does what it promises stays: change the place the task names through its own code, configuration "
    "or styles, or an option the shared code already has. Shared code that gives a wrong result is fixed there, also when "
    "only this place runs into it, not worked around.",
    "Keep access checks, validation, messages, order of actions and signatures unless a requirement above changes them.",
    "No refactoring beyond the one a requirement or the plan above names, no fix of other defects, no new code comments, no new "
    "dependency: report what you notice, one line each.",
    "Do not hide a fault behind a retry, timer, fallback, swallowed error or skipped test.",
    "Stop only a program you started, by its process id, never by its name: others on this machine run the same programs.",
    "Write the tests of this change in the project's own style and place: a unit test for its rule and edge cases, and an "
    "integration test that goes through the real entry point (page, endpoint, command, handler) to what a person or caller "
    "gets. Undo the change once and see each new test fail; a test of unchanged behaviour must fail when you break that "
    "behaviour; report these trials in one line each, without the output of the runner. Make them only in a temporary copy (`git "
    "archive` of the commit, or a copy of the folder when the lead commits), one after another when space is short, never in the "
    "checkout: it stays clean also when you are interrupted. Where the project has no place for one of the two and neither the plan nor "
    "the checks below ask for it, say so instead of building one.",
    TEST_KEPT,
    "If the plan does not fit the code or a requirement is unclear, stop and ask.",
    "Commit on a task branch, unless the notes on this machine leave that to the lead. No push unless told, never to the default branch, no "
    "force push, merge or skipped hook.",
)
REVIEW_POINTS = (
    "a wrong result, or a caller or user of the result the change breaks",
    "changed access, messages, order or signatures nobody asked for",
    "anything neither the requirements nor the acceptance need; repeated code; an added code comment; a deleted, skipped or weakened test, also a "
    "merged one that lost an input or a checked result; a key or password; a hidden fault",
    "shared code changed for one place when a change at that place would do; a workaround at one place for a fault in "
    "shared code",
)
LOOK_STEPS = (
    "For every new function, type, field, parameter, branch, setting, timer, retry, cache or text search the project for what "
    "already does that job, by what it does and not by its name.",
    "Say what would fail without it. If nothing would, delete it; a test that the plan names stays. " + PLAIN_VARIANT + "No such "
    "case: use the plainer variant.",
    "Find what is there twice, sits in the wrong file, or is harder to read than the code around it, and simplify it. " + TEST_KEPT,
    "Read the whole diff of the branch, but change only what this task added: report the rest, one line each with file:line. "
    "Commit unless the notes on this machine leave that to the lead, then run the checks again. If "
    "nothing had to change, commit nothing.",
)
JUDGE_STEPS = (
    "Start with `git rev-parse HEAD` and `git status`: the commit named above and no open change; otherwise answer BLOCKED "
    "and say what you saw.",
    "Take the merge base with the branch it will merge into (`git merge-base`) and read the whole diff from there, every changed file "
    "in full, also what an earlier task changed on this branch. When the lead names the version published before, name the files "
    "changed since it separately. The lead's reason in a "
    "requirement, the commit message and the names of tests are claims: check them in the code.",
    "Try things in a temporary copy of your own outside the repository (`git archive` of the commit) and on free ports: "
    "another judge may work on this machine. Before you answer delete every file you made and stop what you started, by its "
    "process id, never by its name, also in the background; say that nothing of it runs any more. Short of space make one copy after "
    "another.",
    "Run the project's tests at this commit and quote their result line.",
)
AC_STEP = ("For each criterion go the way a person or caller goes (page, endpoint, command), with the data that is there and "
           "with data of your own, and quote what each showed; do the same on the branch it will merge into, and on the version "
           "published before when the lead names one; say in words what they show (no PASS or FAIL for them), and name every other "
           "effect you saw. PASS only for what you saw; a claim you could not confirm is BLOCKED. Another chat reviews the code and breaks it on purpose: leave that out.")
REVIEW_STEPS = (
    "In the copy undo each part of the change: a new test must fail. Break what a test of unchanged behaviour guards: it "
    "must fail too. A long series goes in groups: after each group and before the next write one line in this chat, like GROUP 2 OF 5: "
    "6 changes, 6 tests failed, copy clean.",
    "Search every caller and user of each changed function and follow the value to what a person or caller gets.",
    "Run what nobody mentioned (an explanation does not count) and quote what went in and came out: empty, missing, equal, many, repeated, at the same "
    "moment, without access; where the change catches an error, also an error without a text and an empty list of errors.",
    PLAIN_VARIANT + "No such case is a finding: P2 in what this task added, P3 in anything older, also of an earlier task on this branch.",
    "Confirm each finding in the code: the input, then the wrong result. P1 is a wrong result, lost data, broken access or an "
    "unmet requirement, P2 a defect in ordinary use or a broken project rule, P3 a remark. Any P1 or P2 is FAIL, only P3 is "
    "PASS.",
)
BUGFIX_RULE = ("This is a bug fix. Confirm the cause first (file:line) and write the test that shows it; report the result line "
               "of that test before the fix, where it fails, and after it.")
BUGFIX_POINT = ("the cause named for this bug is not the real one, the fix leaves it in place, or no test fails without the fix "
                "(read the test and the code, do not take it from the report)")
SAMPLE_READ = "CHANGED FILES READ: 11 of 11, merge base 0123456789ab"
SAMPLE_DIFFERENCE = "DIFFERENCE READ: 2 of 2 files, 14 lines, since 0123456789ab"
SMALL_FIX_LINES = 40
VERDICT_LINE = ("write it once, at the very end, between a line ANSWER BEGIN and a line ANSWER END: first line only the word VERDICT, a "
                "colon and one of PASS, FAIL, BLOCKED; second line the full commit id you "
                "judged; third line like {}; then for each step of HOW a line that starts with STEP and its number, like STEP 3: what you ran and what came out "
                "(a step you left out makes the verdict BLOCKED); then ")
SHORT_JUDGE_STEPS = (
    "`git rev-parse HEAD` and `git status`: this commit, nothing open; otherwise BLOCKED.",
    "Read the whole diff from the merge base and each changed file, also of earlier tasks; if a published version is named above, name those changed since.",
    "Try things only in a temporary copy and on a free port; at the end delete it and stop what you started, by process id, never by name.",
    "Run the tests and quote the result line.",
)
SHORT_PLAIN = ("Each cache, lock, concurrent collection, own exception, retry, swallowed error: run the plain variant in a copy, name a case with "
               "another result or number of outside requests and the caller in this project that reaches it, file:line (threads you start yourself, its "
               "purpose or lifetime are none). What the plan names stays, compare its form. ")
SHORT_STEPS = {
    "recheck": ("Search the project for what already does the job of each new thing.",
                "Say what fails without it; if nothing, delete it, but keep each test the plan names. " + SHORT_PLAIN + "No case: use the plain one.",
                "Read the whole diff of the branch. In what this task added simplify what is there twice, misplaced or hard to read; in the rest "
                "change nothing, report what you find with file:line. For a removed or merged test name the one that keeps its inputs and results.",
                "If something changed, commit unless the notes above leave that to the lead, and run the checks again."),
    "ac": (*SHORT_JUDGE_STEPS, "Do what each criterion says as a user would and quote it; say in words what the base shows. PASS only for what you "
                               "saw, otherwise BLOCKED. Do not break the code, another chat does."),
    "review": (*SHORT_JUDGE_STEPS, "In the copy undo each part of the change: a new test must fail.", "Check every caller and user of what changed.",
               "Run each and say what came out (do not explain): empty, missing, equal, repeated, many values, no access; a caught error without text.",
               SHORT_PLAIN + "No case: P2 in what this task added, P3 in older code.",
               "Confirm each finding: input, wrong result. P1 wrong result, P2 defect in ordinary use or broken rule: FAIL; P3 a remark: PASS."),
}
SHORT_LOOK_FOR = ("LOOK FOR: broken callers; changes nobody asked for; repeated code; an added comment; a deleted, skipped, weakened or merged test that lost an input or result; a key; "
                  "a hidden fault; shared code changed for one place.")
SHORT_RULES = ("RULES: the smallest change at the named place; shared code only when it is wrong itself. Keep access, messages, order and signatures "
               "unless a requirement changes them. No refactoring the plan does not name, no comment, dependency, retry or swallowed error. Stop only programs you started, by "
               "process id, never by name. A unit test and one through "
               "the real entry point, each failing without the change (try that in a temporary copy, never in the checkout). Unclear: stop and ask. Commit on a task branch unless the notes above leave that to the lead, no push.")
SHORT_BUGFIX = {"implement": "It is a bug: confirm the cause first (file:line) and write the test that fails before the fix.",
                "review": "It is a bug fix: is the named cause the real one, and does a test fail without the fix?"}
SHORT_DECLARED = "".join("; a line " + name + ": " + asked for name, asked in DECLARED.items())
READ_LINE = SAMPLE_READ + ": of the files `git diff --shortstat` counts from the merge base those you read, and its commit id"
DIFFERENCE_LINE = SAMPLE_DIFFERENCE + ": what `git diff --shortstat` counts since that commit, insertions and deletions together"
SHORT_VERDICT = ("ANSWER in plain text: the line VERDICT: with PASS, FAIL or BLOCKED and nothing after it; the full commit id; a line like {}; for each step a line that starts with STEP "
                 "and its number, like STEP 3: what you ran and saw; ")
SHORT_REPORTS = {
    "investigate": "FIND, each with file:line: the path from entry point to result; every caller and user, with your search; how the project does "
                   "this elsewhere; the smallest change; the commands that build and test; what you could not check.",
    "implement": "ANSWER in plain text: branch and full commit id; changed files; result line of each check and of the new tests without the change; what you did not check; the output of "
                 "`git diff --shortstat` against the base" + SHORT_DECLARED + ". Not the diff.",
    "recheck": "ANSWER: the full commit id; for each step a line that starts with STEP and its number, like STEP 2: what you found" + SHORT_DECLARED + ".",
    "ac": SHORT_VERDICT + "for each criterion a line that starts with its id and then PASS, FAIL or BLOCKED.",
    "review": SHORT_VERDICT + "each finding on its own line: P1, P2 or P3, file:line, the fix.",
}
DIFFERENCE_READ = re.compile(r"(?im)^(?!\+)[^\w\n]*DIFFERENCE READ[^\w\n]*(\d+) of (\d+) files?\W+(\d+) lines?\b[^\n]*?\bsince\W+(?:commit\W+)?([0-9a-f]{7,64})\b")
FILES_READ = re.compile(r"(?im)^(?!\+)[^\w\n]*CHANGED FILES READ[^\w\n]*(\d+) of (\d+)\b.*?\b([0-9a-f]{7,64})\b")
DIFFERENCE_STEP = ("Only what changed since {0} is new: a complete verdict stands for that commit. Run `git merge-base --is-ancestor {0} "
                   "HEAD` and `git diff --shortstat {0} HEAD`. When it is no ancestor, or more than " + str(SMALL_FIX_LINES) + " lines are inserted and deleted "
                   "together, stop: answer BLOCKED and that the whole change must be judged. Otherwise read that difference and every file "
                   "in it in full. The commit message is a claim: check it in the code.")
DIFFERENCE_STEPS = {
    "ac": "Go through every criterion under FOUND BEFORE again as a person or caller goes, also where the difference cannot reach it: it never "
          "worked so far. For the others follow the callers of what changed: where the difference can reach one, go through it again and quote what it "
          "showed; where it cannot, say why, with file:line. PASS only for what you saw or showed out of reach; otherwise BLOCKED.",
    "review": "Run the input of every finding under FOUND BEFORE again and quote in the line of this step what comes out now: a line that starts with P1 or P2 is a "
              "finding still open. In the copy undo the difference: a test must fail, or say why none can.",
}
SHORT_DIFFERENCE = {
    "all": "`git merge-base --is-ancestor {0} HEAD` and `git diff --shortstat {0} HEAD`: no ancestor or more than " + str(SMALL_FIX_LINES) + " lines: BLOCKED, the "
           "whole change must be judged. Otherwise read this difference and its files. Only what is not under FOUND BEFORE passed before.",
    "ac": "Each criterion under FOUND BEFORE: do it again as a user would, always. The others: where the difference reaches one, do it again and quote "
          "it; where not, say why with file:line.",
    "review": "Run the input of each finding above again and say it in this step (a line that starts with P1 or P2 is still open). In the copy undo the difference: a test must fail.",
}
STEPS = {"recheck": LOOK_STEPS, "ac": (*JUDGE_STEPS, AC_STEP), "review": (*JUDGE_STEPS, *REVIEW_STEPS)}
INVESTIGATE_POINTS = (
    "the path from the entry point to the result, one step per line, and where it goes wrong or where the new behaviour "
    "belongs",
    "every caller of the code to change and every user of its result: the search you ran and each place it finds",
    "two or three places where the project already handles this kind of thing",
    "the smallest change at the place the task names and what it leaves unmet; whether shared code on the path itself "
    "gives a wrong result",
    "the branch and commit you looked at, the commands that build and test this code, the tests that cover it, the project's "
    "written rules, and what you could not check",
)


def coverage(answer):
    found = FILES_READ.findall(answer)
    return (int(found[-1][0]), int(found[-1][1]), found[-1][2].lower()) if found else None


def difference(answer):
    found = DIFFERENCE_READ.findall(answer)
    return (*map(int, found[-1][:3]), found[-1][3].lower()) if found else None


def _uncovered_difference(answer, whole):
    read, total, lines, since = difference(answer)
    if not whole:
        return ["the whole change (no complete verdict of this evidence stands to build on)"]
    if not whole["sha"].startswith(since):
        return ["the difference since " + whole["sha"] + ", the last commit judged whole"]
    if lines > SMALL_FIX_LINES:
        return [f"the whole change ({lines} lines are more than a small fix of {SMALL_FIX_LINES})"]
    return [f"files of the difference ({read} of {total} read)"] if read != total else []


def _uncovered(answer, sha, whole):
    read, total, base = coverage(answer) or (0, 0, "")
    if not total or SAMPLE_READ.endswith(base):
        return ["a line like " + SAMPLE_READ + (" or, for a small fix, " + SAMPLE_DIFFERENCE if whole else "")]
    if sha.startswith(base):
        return ["the merge base (it names the judged commit itself)"]
    return [f"files of the change ({read} of {total} read)"] if read != total else []


def left_out(role, answer, sha, criteria=(), whole=None):
    steps = [f"STEP {number}" for number, _ in enumerate(STEPS.get(role, ()), 1)
             if not re.search(rf"(?im)^(?!\+)[^\w\n]*step[^\w\n]+{number}\b", answer)]
    unnamed = [name for name in criteria if not results_of(name, answer, r"[^\w\n]*(?:is[^\w\n]+)?")]
    return [*([] if sha in answer else ["the full commit id " + sha]), *(
        [] if role not in VERDICT_ROLES else _uncovered_difference(answer, whole) if difference(answer) else _uncovered(answer, sha, whole)),
            *("a line that starts with " + name for name in steps),
            *("a line that starts with " + name + " and then PASS, FAIL or BLOCKED" for name in unnamed)]


def task_elsewhere(store, task_id):
    tasks = TaskService(store)
    contract = tasks.snapshot(task_id)["contract"]
    if contract.get("profile") != "software" or not elsewhere(store, contract, contract.get("evidence", [])):
        return []
    return elsewhere(store, contract, tasks.execution_plan(task_id)["checks"])


def next_action(task_id):
    return ("the code of this task is on another machine: `ase task gate " + task_id + "` lists what is missing. For the change "
            "`ase task brief " + task_id + " --role implement`, for a missing verdict the same with ac or review; record what "
            "comes back (`ase task evidence`) and a done plan step (`ase task step`). When the gate answers " + RECORDED + ": "
            + finish_command(task_id))


def _clone_here(root, path):
    try:
        path = (root / path).resolve()
        workspace = (root, *root.parents) if path.is_relative_to(root) else ()
        return next((folder for folder in (path, *path.parents)
                     if folder not in workspace and (folder / ".git").exists()), None)
    except (OSError, ValueError):
        return None


def _clones(store, contract):
    root = Path(store.repo).resolve()
    found = {root / name for name in declared_repositories(root)}
    for resource in _resources(contract):
        try:
            found |= {git.parent for pattern in ("*/.git", "*/*/.git") for git in (root / resource).resolve().glob(pattern)}
        except (OSError, ValueError):
            continue
    return sorted(found)


def _commits_here(store, task, names):
    heads = read_record(store.db, HEADS_KIND, task["task_id"])["payload"] or {}
    top = git_top(store)
    for name in names:
        for folder in [*([top] if top else []), *_clones(store, task["contract"])] if name in heads else []:
            sha = heads[name]["sha"]
            try:
                known = safe_git(folder, "rev-parse", "--verify", "--end-of-options", sha + "^{commit}", check=False) == sha
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
            if known:
                yield ("The recorded commit " + short(sha) + " of " + name + " is in the Git repository " + str(folder)
                       + " on this machine, so the code can be checked here: revise the task to evidence that runs here")


def code_here(store, contract, names):
    if not names:
        return []
    root = Path(store.repo).resolve()
    paths = [*names, *_resources(contract), *filter(None, [(contract.get("repository") or {}).get("path")])]
    clones = sorted({str(clone) for clone in (_clone_here(root, path) for path in paths) if clone})
    return ["The task names code on this machine (" + clone + ", a Git clone) while all its evidence is recorded in a "
            "repository elsewhere: work on it here, with the clone declared in .devframework/config.toml and evidence that "
            "runs here; or, if the code really is elsewhere, use a repository name and a scope that are no clone here"
            for clone in clones]


def refuse_local_run(store, task_id):
    names = task_elsewhere(store, task_id)
    if names:
        here = code_here(store, TaskService(store).snapshot(task_id)["contract"], names)
        raise ValueError("; ".join(here) or "Nothing of this task runs here: " + next_action(task_id))


def resume(store, task_id):
    stopped = read_record(store.db, "stop", task_id)
    if not stopped["payload"] or not task_elsewhere(store, task_id):
        return None
    with transaction(store.db) as db:
        write_record(db, "stop", task_id, None, expected_revision=stopped["revision"])
    return {**TaskService(store).snapshot(task_id), "next_action": next_action(task_id)}


def problems(store, contract, checks):
    names = only_elsewhere(store, contract, checks)
    present = {(spec["repository"], spec["role"]) for spec in checks
               if spec["kind"] == "verdict" and spec.get("required", True)}
    missing = [(name, role) for name in names for role in VERDICT_ROLES if (name, role) not in present]
    found = code_here(store, contract, names)
    if missing:
        found.append("Code changed in a repository on another machine needs separate verdicts recorded from there: "
                     "add evidence " + ", ".join('{"id": "' + role + '", "kind": "verdict", "role": "' + role
                                                 + '", "repository": "' + name + '"}' for name, role in missing)
                     + " (ac: every acceptance criterion judged; review: independent code review), and link it to a "
                       "criterion. If the code is in this workspace, add a check that runs here instead (evidence without "
                       "\"recorded\")")
    if names and not any(spec["kind"] == "test" and spec.get("required", True) for spec in checks):
        found.append("Code on another machine needs a required test recorded from there (kind test, \"recorded\": true)")
    return found


def validate_elsewhere(store, contract):
    found = problems(store, contract, contract["evidence"])
    if found:
        raise ValueError("; ".join(found))


def judged_commits(store, task_id, names):
    heads = read_record(store.db, HEADS_KIND, task_id)["payload"] or {}
    unknown = [name for name in names if name not in heads]
    if unknown:
        raise ValueError("Record the commit first: `ase task evidence head " + task_id + " --repository " + unknown[0]
                         + " --sha <full commit>`")
    return hash_value({name: heads[name]["sha"] for name in names})


def _open_criteria(store, task, plan):
    results = _evaluate_recorded(store, task, [spec for spec in plan["checks"] if is_recorded(spec)])["results"]
    required = {spec["id"] for spec in plan["checks"] if spec.get("required", True)}
    for criterion in task["contract"]["acceptance"]:
        for evidence_id in criterion["evidence_ids"] if criterion.get("mandatory", True) else []:
            result = results.get(evidence_id) or {"status": "MISSING", "reason": "not recorded"}
            if evidence_id not in required and result["status"] != "PASS":
                yield result["status"], "criterion " + criterion["id"] + " rests on " + evidence_id + ": " + result["reason"]


def _high_risk_open(store, task, names):
    if task["contract"].get("risk") != "HIGH":
        return False
    approval = read_record(store.db, "high_risk_approval", task["task_id"])["payload"] or {}
    try:
        judged = judged_commits(store, task["task_id"], names)
    except ValueError:
        return True
    return approval.get("fingerprint") != judged or approval.get("contract_hash") != task["contract_hash"]


def _limits(store, task, accepted, unread):
    root = Path(store.repo).resolve()
    clones = [clone.relative_to(root).as_posix() if clone.is_relative_to(root) else str(clone)
              for clone in _clones(store, task["contract"]) if not workspace_state.compared(store, task["task_id"], clone)]
    return ("" if in_git(store) else " " + NO_GIT_NOTE) + (
        " Changes in these clones here were not looked for: " + ", ".join(clones) + "." if clones else "") + (
        " Could not be read here, so not compared: " + workspace_state.listed(unread) + "." if unread else "") + (
        " The owner accepted without a PASS: " + ", ".join(dict.fromkeys(
            "changes in this workspace" if row["id"] == WORKSPACE_REPOSITORY else row["id"] for row in accepted)) + "."
        if accepted else "")


def recorded_gate(service, task, plan):
    store, contract = service.store, task["contract"]
    names = elsewhere(store, contract, plan["checks"])
    if not names:
        return None
    listed = open_items(store, task["task_id"], run_gate=False)
    accepted = list(listed["accepted_blocked"])
    found = [(item.get("status"), describe(item)) for item in listed["items"] if item["kind"] != "helper"] + list(_open_criteria(store, task, plan))
    accepted += workspace_state.accepted(store, task["task_id"])
    here = workspace_state.compare(store, task)
    if "sha256" in here:
        workspace_state.show(store, task["task_id"], here["sha256"])
        found.append(("BLOCKED", here["problem"] + ". If it has nothing to do with this task, show it to the owner and "
                      "record the answer: `ase task evidence dispose " + task["task_id"] + " --id . --user-message-ref "
                      "prompt:<id> --reason ...`"))
    elif here["problem"]:
        found.append(("BLOCKED", here["problem"]))
    found += [("BLOCKED", reason) for reason in (
        *problems(store, contract, plan["checks"]), *_commits_here(store, task, names),
        *("Stage not approved: " + stage["id"] for stage in contract["stages"]
          if stage["id"] not in task["approved_stage_ids"]),
        *service._authority_blockers(task, None),
        *service._operation_blockers(task, None, service._access_checker()),
        *("Unresolved unknown: " + row["id"] for row in contract.get("unknowns", [])
          if row.get("status", "UNRESOLVED") == "UNRESOLVED"),
        *(["HIGH risk requires the owner's approval of the recorded commit (`ase task approve-high-risk`)"]
          if _high_risk_open(store, task, names) else []))]
    rejected = [reason for status, reason in found if status == "FAIL"]
    blocked = [reason for status, reason in found if status != "FAIL"]
    return {"status": "REJECTED" if rejected else "BLOCKED" if blocked else RECORDED,
            "task_id": task["task_id"], "contract_hash": task["contract_hash"], "proposal_hash": task["proposal_hash"],
            "plan_hash": plan["plan_hash"], "repositories_elsewhere": names,
            "accepted_blocked": accepted, "judged_again": judged_again(store, task["task_id"]),
            "note": RECORDED_NOTE + (BUGFIX_NOTE if contract.get("bugfix_evidence") else "") + _limits(store, task, accepted, here["unread"]),
            "rejected_reasons": rejected, "blocked_reasons": blocked, "reasons": rejected + blocked}


def finish(store, task_id, names, body_file=None):
    from .finish import _mentions, plain_body
    from .gates import GateService
    task = TaskService(store).snapshot(task_id)
    gate = recorded_gate(GateService(store), task, TaskService(store).execution_plan(task_id))
    supplied = Path(body_file).read_text(encoding="utf-8") if body_file and Path(body_file).is_file() else None
    body = plain_body(task, gate) if supplied is None else supplied
    reasons = [] if gate["status"] == RECORDED else ["Gate is " + gate["status"] + ": " + "; ".join(gate["reasons"][:8])]
    said = _mentions(body)
    if said:
        reasons.append("The PR description would mention the framework (" + ", ".join(said) + "); reword it")
    heads = read_record(store.db, HEADS_KIND, task_id)["payload"] or {}
    findings, doubts = handed_over(store, task_id, task["contract"])
    return {"status": "READY" if not reasons else "BLOCKED" if gate["status"] == "BLOCKED" else "NOT_READY",
            "gate_status": gate["status"], "repositories_elsewhere": names,
            "heads": {name: heads[name]["sha"] for name in names if name in heads},
            "accepted_blocked": gate["accepted_blocked"],
            "reasons": reasons, "pr_body": body, "write_body_file": supplied is None,
            "for_the_owner": [*("Plan refined after your yes: " + line for line in refined_since(store, task)), *dropped_subtasks(store, task_id), *map(owner_line, findings), *doubts, *owner_notes(store, task_id),
                              *(line for name in names for line in remote_remarks.for_the_owner(store, task_id, name))],
            "owner_replies": approval_words(store, task), "note": gate["note"], "enforcement": MERGE_CHECK_NOTE}


def _numbered(rows):
    return [str(number) + ". " + row for number, row in enumerate(rows, 1)]


def _checks(checks, repository):
    commands, screens, own = [], [], []
    for spec in checks:
        if spec.get("repository") != repository or spec["kind"] == "verdict":
            continue
        if not spec.get("clauses"):
            commands.append("- " + spec["id"] + ": this project's own " + spec["kind"] + " command for the change")
        (own if spec.get("by") == "assistant" else screens).extend(
            "- " + spec["id"] + "/" + clause["id"] + ": " + clause["scenario"] + " -> " + clause["expected"] for clause in spec.get("clauses") or [])
    return [*(["RUN AFTER THE COMMIT", *commands] if commands else []),
            *(["GO THROUGH THIS YOURSELF in a temporary copy of your change, quote what each showed, then stop what you started for it", *own]
              if own else []),
            *(["THE LEAD GOES THROUGH THIS ITSELF. Leave the task branch checked out and the program started anew from it, and say how "
               "to open it (address and port) and where to click (no passwords)", *screens] if screens else [])]


def _agreed(contract):
    rows = [row if isinstance(row, str) else str(row.get("statement") or row.get("text") or row) for row in contract.get("assumptions") or []]
    return ["Agreed: " + "; ".join(rows)] if rows else []


def _outside(proposal):
    return ["Not part of it: " + "; ".join(proposal["non_goals"])] if proposal.get("non_goals") else []


def _planned(store, task):
    statuses = step_statuses(store, task)
    return [*technical_lines((task.get("proposal") or {}).get("technical")),
            *(step["id"] + ": " + step["text"] for step in plan_steps(task)
              if statuses.get(step["id"], {}).get("status") != "dropped-by-owner")]


def _refined(store, task):
    lines = refined_since(store, task)
    return ["CHANGED AFTER THE OWNER'S YES. A new mechanism, dependency or shared code among it is judged as if the plan did not name it", *lines] if lines else []


def _requirements(task):
    contract, proposal = task["contract"], task.get("proposal") or {}
    outside = _outside(proposal)
    unchanged = proposal.get("unchanged_behavior") or []
    intent = contract.get("intent")
    if not intent:
        return (["Stays unchanged: " + "; ".join(unchanged)] if unchanged else []) + _agreed(contract) + outside
    lines = ["REQUIREMENTS"]
    for row in intent["requirements"]:
        lines.append(row["id"] + ": " + row["text"])
        if row.get("changes"):
            lines.append("   may change " + ", ".join(CATEGORIES[name] for name in row["changes"])
                         + (". The lead's reason, with line numbers from before the change: " + row["in_place"]
                            if "in_place" in row else ""))
    changed = {name for row in intent["requirements"] for name in row.get("changes", [])}
    kept = [CATEGORIES.get(name, name) for name in intent["unchanged"] if name not in changed or name not in CATEGORIES]
    kept += [name for name in unchanged if name not in kept]
    return lines + (["Stays unchanged: " + "; ".join(kept)] if kept else []) + _agreed(contract) + outside


def _waiting(contract, approved):
    named = lambda wanted: {name for stage in contract["stages"] if (stage["id"] in approved) is wanted
                            for name in stage["acceptance_ids"]}
    return named(False) - named(True)


def _later(contract, waiting):
    linked = lambda held: {name for row in contract["acceptance"] if (row["id"] in waiting) is held for name in row["evidence_ids"]}
    return linked(True) - linked(False)


def _acceptance(contract, checks, repository, waiting=()):
    here = {spec["id"] for spec in checks if spec.get("repository") == repository}
    rows = [row for row in contract["acceptance"] if row["id"] not in waiting]
    other = [row["id"] for row in rows if not here & set(row["evidence_ids"])]
    return ["ACCEPTANCE", *(row["id"] + ": " + row["expected"] for row in rows if row["id"] not in other),
            *(["Not in this repository, leave it out: " + ", ".join(other)] if other else [])]


def _to_fix(store, task, plan, repository):
    rows = list(open_results(store, task, [spec for spec in plan["checks"]
                                           if is_recorded(spec) and spec["repository"] == repository]))
    steps = ", ".join(item["id"] for item in _step_items(store, task))
    return ["FIX THIS, found at " + _commit(store, task["task_id"], repository) + (
        "; still to do from the plan: " + steps if steps else "; the rest of the plan is done"),
            *(["Of a P3 below do only what OPEN REMARKS lists and allows."] if any("P3" in row["text"] for row in rows) else []),
            *("- " + row["id"] + " " + row["result"] + ": " + row["text"] for row in rows)] if rows else []


def _accepted(store, task, plan):
    rows = _evaluate_recorded(store, task, [spec for spec in plan["checks"] if is_recorded(spec)
                                                       and spec["kind"] != "verdict"])["accepted"]
    return ["ACCEPTED BY THE OWNER WITHOUT A PASS (name it, it does not keep the verdict from PASS)",
            *("- " + row["id"] + ": " + row["observed"] for row in rows)] if rows else []


def _notes(store, *names):
    path, wanted = Path(store.repo) / NOTES_FILE, {name.casefold() for name in names}
    parts = {part.relative_to(path.with_suffix("")).as_posix()[:-3]: part for part in sorted(path.with_suffix("").rglob("*.md"))}
    own = [*([path] if path.is_file() else []), *(part for name, part in parts.items() if name.casefold() in wanted)]
    try:
        notes = "\n".join(line for part in own for line in decoded(part.read_bytes(), "strict").splitlines()).strip()
    except UnicodeDecodeError:
        raise ValueError("Save " + NOTES_FILE + " and the files beside it as UTF-8") from None
    if len(notes.encode("utf-8")) > NOTES_LIMIT_BYTES:
        raise ValueError(NOTES_FILE + " gives this brief more than " + str(NOTES_LIMIT_BYTES) + " bytes: keep it to at most that")
    return ["ON THIS MACHINE", notes] if notes else [], [name for name in parts if name.casefold() not in wanted]


def _commit(store, task_id, repository):
    entry = (read_record(store.db, HEADS_KIND, task_id)["payload"] or {}).get(repository)
    return "commit " + entry["sha"] if entry else "the current commit of the task branch"


def _before(whole, contract):
    if not whole:
        return []
    lines = ["JUDGED BEFORE: " + whole["result"] + " for the whole change at " + whole["sha"]]
    found = []
    for judged in (whole, *whole["since"]):
        log = decoded(state_io(Path(judged["log"])).read_bytes())
        found += [short(judged["sha"]) + ": " + line for line in [
            *remote_remarks.found_before(log),
            *(line for row in contract["acceptance"] for result, line in results_of(row["id"], log) if result != "PASS")]]
    return [*lines, *(["FOUND BEFORE", *("- " + line for line in found)] if found else [])]


def _judge_steps(role, whole):
    steps = STEPS[role]
    return (steps[0], DIFFERENCE_STEP.format(whole["sha"]), *steps[2:4], DIFFERENCE_STEPS[role], *steps[5:]) if whole else steps


def _short_judge_steps(role, whole):
    steps = SHORT_STEPS.get(role, ())
    return (steps[0], SHORT_DIFFERENCE["all"].format(whole["sha"]), *steps[2:4], SHORT_DIFFERENCE[role], *steps[5:]) if whole else steps


def _text(store, task, plan, role, repository, others, notes, whole):
    contract, task_id, checks = task["contract"], task["task_id"], plan["checks"]
    goal = ["GOAL", contract["request"].strip(),
            *(["The task also covers " + ", ".join(others) + ", with a brief of its own: what the text below says about it is not "
               "yours to change or judge."] if others else [])]
    bugfix = bool(contract.get("bugfix_evidence"))
    report = ("The lead sees only your reply, never the output of your tools: quote results as they are, no \"see above\".\n"
              "REPORT here in the chat, plain text, at most 25 lines" + (
                  " besides those for steps and criteria: " if role in VERDICT_ROLES else ": "))
    if role == "investigate":
        return ["Read only, change nothing.", *notes, *goal, *_requirements(task),
                "FIND, each with file:line", *_numbered(INVESTIGATE_POINTS),
                report + "one block per point. Below it the files on the path, whole and with line numbers, and the raw output of "
                         "your searches."]
    if role == "implement":
        waiting = _waiting(contract, task["approved_stage_ids"])
        later = _later(contract, waiting)
        pattern = (contract.get("intent") or {}).get("pattern")
        return ["You change and run the code; the plan below is approved. The lead on another machine directs the task and answers "
                "your questions.", *notes, *goal,
                *_requirements(task), *_acceptance(contract, checks, repository, waiting), "PLAN",
                *(["How the project does it: " + pattern] if pattern else []), *_planned(store, task),
                *_to_fix(store, task, plan, repository),
                "RULES", *_numbered([*([BUGFIX_RULE] if bugfix else []), *IMPLEMENT_RULES]),
                *_checks([spec for spec in checks if spec["id"] not in later], repository),
                report + "branch and full commit id; each changed file with its reason; what you saw in each check; what you did "
                         "not check; what you started or created outside the repository; questions. A check that could not "
                         "reach its expected result is BLOCKED, not passed.\nBelow it, as printed: for each check the command and "
                         "the output of one clean run at this commit (of a long one the end with the counts), then "
                         + WHOLE_DIFF + "."]
    opening = (f"Read only: no change, commit or push by you. Judge {_commit(store, task_id, repository)}. That the branch or a draft "
               "pull request is already on the server is the lead's matter and no finding; its code is what you judge. ")
    if role == "recheck":
        return [f"Read {_commit(store, task_id, repository)} once more as someone who did not write it.", *notes, *goal,
                *_requirements(task), "PLAN", *_planned(store, task), *_refined(store, task), "What was written for the lines above, needed or not, is what this task "
                "added. Everything else on the branch, also of an earlier task or a version published before, is older code.", "HOW", *_numbered(STEPS[role]),
                report + "the full commit id, the new one if you changed something; then for each step above a line that starts "
                         "with STEP and its number, like STEP 2: what you searched for and found, what you removed.\nBelow it, when "
                         "there is a new commit, the output of each check and the whole diff, as before."]
    if role == "ac":
        return [opening + "You did not write it: trust nothing in its description.", *notes, *goal, *_requirements(task),
                *_acceptance(contract, checks, repository), *_accepted(store, task, plan), *_before(whole, contract),
                "HOW", *_numbered(_judge_steps(role, whole)),
                report + VERDICT_LINE.format(DIFFERENCE_LINE if whole else READ_LINE) + "one line per criterion: its id, PASS, FAIL or BLOCKED, then file:line or the result "
                                        "you saw."]
    return [opening + "You did not write it" + ("." if whole else ": compare it with the branch it will merge into, the whole diff."), *notes, *goal,
            *_requirements(task), *_acceptance(contract, checks, repository), *_accepted(store, task, plan),
            "The plan asks for these checks, so their tests are needed: " + ", ".join(
                spec["id"] for spec in checks if spec.get("repository") == repository and spec["kind"] != "verdict"),
            "THE APPROVED PLAN NAMES", *_planned(store, task), *_refined(store, task), *_before(whole, contract), "HOW", *_numbered(_judge_steps(role, whole)),
            "LOOK FOR", *_numbered([*([BUGFIX_POINT] if bugfix else []), *REVIEW_POINTS]),
            report + VERDICT_LINE.format(DIFFERENCE_LINE if whole else READ_LINE) + "each finding on a line of its own that starts with P1, P2 or P3, then file:line, what goes wrong "
                                    "and the fix."]


def _short(store, task, plan, role, repository, others, notes, whole):
    contract, proposal = task["contract"], task.get("proposal") or {}
    intent = contract.get("intent") or {}
    kept = [name for name in dict.fromkeys([*intent.get("unchanged", []), *(proposal.get("unchanged_behavior") or [])]) if name not in CATEGORIES]
    bugfix = [SHORT_BUGFIX[role]] if contract.get("bugfix_evidence") and role in SHORT_BUGFIX else []
    waiting = _waiting(contract, task["approved_stage_ids"]) if role == "implement" else ()
    here = [spec for spec in plan["checks"] if spec.get("repository") == repository and spec["kind"] != "verdict"
            and spec["id"] not in _later(contract, waiting)]
    commit, steps = _commit(store, task["task_id"], repository), _numbered(_short_judge_steps(role, whole))
    wanted = [*([row["id"] + ": " + row["text"] + (" (agreed: may change " + ", ".join(row["changes"]).replace("_", " ") + ")" if row.get("changes") else "")
                 for row in intent.get("requirements", [])] or [contract["request"].strip()]),
              *(["Unchanged: " + "; ".join(kept)] if kept else []), *_agreed(contract), *_outside(proposal),
              *([", ".join(others) + " has a brief of its own: its part is not yours."] if others else [])]
    if role == "investigate":
        lines = ["Read only.", *notes, *wanted]
    elif role == "implement":
        lines = ["Change the code.", *notes, *wanted, *_acceptance(contract, plan["checks"], repository, waiting), "PLAN",
                 *_planned(store, task), *_to_fix(store, task, plan, repository), SHORT_RULES, *bugfix, "CHECKS: " + ", ".join(spec["id"] for spec in here),
                 *("Go through it yourself in a temporary copy of your change, then stop what you started for it: " + clause["scenario"] + " -> "
                   + clause["expected"] for spec in here if spec.get("by") == "assistant" for clause in spec["clauses"]),
                 *(["Leave the program started from this branch and say how to open it."]
                   if any(spec.get("clauses") and spec.get("by") != "assistant" for spec in here) else [])]
    elif role == "recheck":
        lines = [f"Read {commit} as someone who did not write it.", *notes, *wanted, "PLAN", *_planned(store, task), *_refined(store, task),
                 "What was written for the lines above, needed or not, is what this task added; the rest of the branch is older code.", "STEPS", *steps]
    else:
        lines = [f"Read only. Judge {commit}. You did not write it.", *notes, *wanted,
                 *_acceptance(contract, plan["checks"], repository), *_accepted(store, task, plan),
                 *(["THE PLAN NAMES", *_planned(store, task), *_refined(store, task)] if role == "review" else []), *_before(whole, contract), "STEPS", *steps,
                 *([SHORT_LOOK_FOR] if role == "review" else []), *bugfix]
    return [*filter(None, lines), SHORT_REPORTS[role].format(SAMPLE_DIFFERENCE if whole else SAMPLE_READ)]


def _messages(content, limit):
    first, last = "Part {} of a brief: do nothing, answer only READY\n", "The last part of the brief: now do it\n"
    room = limit - len(first) - 2
    if room < 200:
        raise ValueError("--limit is the number of characters one message takes, at least 260")
    pieces = [piece for line in content.splitlines()
              for piece in ([line] if len(line) <= room else textwrap.wrap(line, room, break_on_hyphens=False))]
    parts = [pieces[0]]
    for piece in pieces[1:]:
        if len(parts[-1]) + 1 + len(piece) > room:
            parts.append(piece)
        else:
            parts[-1] += "\n" + piece
    return [(first.format(number) if number < len(parts) else last) + part for number, part in enumerate(parts, 1)] if len(parts) > 1 else [content]


def _judged_whole(store, task, plan, role, repository):
    head = (read_record(store.db, HEADS_KIND, task["task_id"])["payload"] or {}).get(repository) or {}
    records = read_record(store.db, RECORDS_KIND, task["task_id"])["payload"] or {}
    for spec in plan["checks"]:
        whole = last_whole(store, task, spec) if spec["kind"] == "verdict" and spec["role"] == role and spec["repository"] == repository else None
        if whole and whole["sha"] == head.get("sha"):
            raise ValueError("The recorded commit " + short(whole["sha"]) + " is the one already judged: record the new commit first "
                             "(`ase task evidence report`)")
        if whole:
            last = records[spec["id"]]
            return {**whole, "since": [*last["found"], last] if last.get("whole") else []}
    raise ValueError("--difference builds on a complete PASS or FAIL of the same requirements at an earlier commit, and there is none: "
                     "hand over the whole brief")


def move_elsewhere(store, task_id, repository):
    if is_local(store, repository):
        raise ValueError(repository + " is a repository on this machine: give the name of the one on the other machine, or remove the declared clone")
    tasks = TaskService(store)
    task = tasks.snapshot(task_id)
    contract, checks = {key: value for key, value in task["contract"].items() if key != "repository"}, tasks.execution_plan(task_id)["checks"]
    unfit = [spec["id"] for spec in checks if spec["kind"] not in MOVABLE_KINDS]
    if unfit:
        raise ValueError("Evidence that cannot be recorded from another machine: " + ", ".join(unfit) + "; change it with `ase task revise`")
    away = lambda spec: is_recorded(spec) and not is_local(store, spec["repository"])
    evidence = [spec if away(spec) else {**{key: spec[key] for key in KEPT_FIELDS if key in spec}, "recorded": True, "repository": repository}
                for spec in checks]
    names, judged = {spec["id"] for spec in evidence}, {(spec["repository"], spec.get("role")) for spec in evidence}
    added = [{"id": role if role not in names else role + "-elsewhere", "kind": "verdict", "role": role, "recorded": True, "repository": repository}
             for role in VERDICT_ROLES if (repository, role) not in judged]
    acceptance = [{**row, "evidence_ids": [*row["evidence_ids"], *(spec["id"] for spec in added)]} for row in contract["acceptance"]]
    with transaction(store.db) as db:
        moved = tasks.revise(task_id, {**contract, "evidence": evidence + added, "acceptance": acceptance}, expected_revision=task["revision"])
        if moved["contract_hash"] == task["contract_hash"]:
            return {"task_id": task_id, "state": task["state"], "repository": repository, "note": "it is there already; nothing changed"}
        if task.get("proposal"):
            moved = tasks.propose(task_id, {key: value for key, value in task["proposal"].items() if key != "task_id"}, expected_revision=moved["revision"])
            tasks._carry_steps(db, task, moved["proposal_hash"])
    if workspace_state._kept(store, task_id)["files"] is None:
        workspace_state.remember(store, task_id)
    return {"task_id": task_id, "state": moved["state"], "repository": repository, "evidence": [spec["id"] for spec in evidence + added],
            "tell_owner": "Changes made in this workspace before the move are not looked for: say so when there were any",
            "next_action": approval_hint(moved)}


def brief(store, task_id, role, repository=None, short=False, limit=None, difference=False):
    if role not in ROLES:
        raise ValueError("--role must be one of " + ", ".join(ROLES))
    tasks = TaskService(store)
    task, plan = tasks.snapshot(task_id), tasks.execution_plan(task_id)
    here = code_here(store, task["contract"], elsewhere(store, task["contract"], plan["checks"]))
    if here:
        raise ValueError("; ".join(here))
    names = sorted({spec["repository"] for spec in plan["checks"]
                    if is_recorded(spec) and not is_local(store, spec["repository"])})
    if not names:
        raise ValueError("Every repository of this task is on this machine: work on it here, no brief is needed")
    if repository is None and len(names) > 1:
        raise ValueError("Name the repository: --repository " + " | ".join(names))
    repository = repository or names[0]
    if repository not in names:
        raise ValueError("Unknown repository " + repository + "; on another machine: " + ", ".join(names))
    if role in ("implement", "recheck"):
        refuse_closed(task)
    waiting = [stage for stage in (task.get("proposal") or {}).get("stage_ids", []) if stage not in task["approved_stage_ids"]]
    if role == "implement" and (waiting or not task["approved_stage_ids"]):
        raise ValueError("The implementation brief follows the owner's approval of the plan (`ase task approve`)"
                         + ("; not approved: " + ", ".join(waiting) if waiting else ""))
    if difference and role not in VERDICT_ROLES:
        raise ValueError("--difference is for the judges: --role " + " or ".join(VERDICT_ROLES))
    whole = _judged_whole(store, task, plan, role, repository) if difference else None
    notes, for_others = _notes(store, role, repository, task_id)
    notes += remote_remarks.lines(store, task_id, repository, role)
    content = redact("\n".join([f"Chat name: {TITLES[role]} of {task_id} ({repository})", *(_short if short else _text)(
        store, task, plan, role, repository, [name for name in names if name != repository], notes, whole)]))
    entry = {"role": role, "repository": repository, "text": content, "issued": now()}
    with transaction(store.db) as db:
        append_event(db, task_id + ":" + BRIEF_EVENT + ":" + hash_value(entry), BRIEF_EVENT, task_id, entry)
    return {**entry, "task_id": task_id, "characters": len(content), "ascii": content.isascii(),
            **({"notes_for_others_left_out": for_others} if for_others else {}),
            **({"messages": _messages(content, limit)} if limit else {}),
            "chat": "the chat that will write the code" if role == "implement" else
                    "the chat that wrote the code" if role == "recheck" else
                    "any chat, it may write the code later" if role == "investigate" else
                    "the chat that gave the verdict before, or a new one that did not write the code" if whole else "a new chat that did not write the code"}
