from collections import Counter
import hashlib
import re

from .ci_check import KEY_FILE, PRIVATE_KEY, TEST_PATH, _holds_key, weaker
from .core import redact
from .framework import short
from .obligations import HEADS_KIND, REPORT_LIMIT_BYTES, elsewhere, head, keep_log, plan_steps, read_log, technical_lines
from .review.comments import NOT_CODE, added as added_comments, language
from .review.hunks import load_patterns
from .state import read_record, text, transaction, write_record
from .store import now
from .tasks import TERMINAL_STATES, TaskService

KIND = "remote_report"
SMALLEST_LOOK = 8
WHOLE_DIFF = ("the total of the whole change once, as `git diff --shortstat <branch it will merge into>...HEAD` prints it, then the "
              "diff as `git -c core.quotepath=off diff --no-ext-diff --no-textconv --no-color <branch it will merge into>...HEAD` prints "
              "it, a long one in several messages, each starting with a line like PART 2 of 5")
NOT_READ = ("of the change only the assistant's own word on added comments and tests was read here: weakened tests, keys and the rest are "
            "found only by the review there")
DECLARED = {"COMMENTS ADDED": "how many comment lines the diff against the base adds (print it, do not recall), as a number like COMMENTS ADDED: 0, then the lines",
            "TESTS ADDED": "how many tests the diff against the base adds, as a number like TESTS ADDED: 2, then their names"}
KEPT_BY = " If it was a repeat, name the test that keeps each input and result."
AGAIN = "Change nothing and make no commit. Send again: "
PART_LINE = re.compile(r"(?im)^(?![+\- ])[^\w\n]*part (\d+) of \d+\b")
FILE_LINE = re.compile(r'(\s*)diff --git (.+)')
HUNK_LINE = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
TOTAL = re.compile(r"(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?")
NAMED_FILE = re.compile(r"(?<![\w/.-])[\w.-]+/[\w./-]*\w\.[A-Za-z]\w{0,7}(?![\w/])")
STRING = re.compile(r"(?i)[rbuf]*(\"{3}|'{3}|[\"'])")


def _path(names):
    if names.endswith('"'):
        quoted = names[:-1].rpartition('"')[2]
        return quoted.encode("ascii", "replace").decode("unicode_escape").encode("latin-1", "replace").decode("utf-8", "replace").removeprefix("b/")
    return names.rpartition(" b/")[2] if " b/" in names else names[len(names) // 2 + 1:]


def _read(report, blanks):
    files, said, row, indent, old, new = {}, [], None, "", 0, 0
    for line in report.split("\n"):
        line = line.rstrip("\r").removeprefix(indent)
        found = FILE_LINE.fullmatch(line)
        hunk = HUNK_LINE.match(line)
        if found and not (found[1] and (old > 0 or new > 0)):
            indent += found[1]
            row = files[_path(found[2].strip())] = {"hunks": [], "added": [], "removed": [], "new": False, "deleted": False,
                                                       "from": None, "twice": False}
            old = new = 0
        elif not row:
            said.append(line)
        elif hunk:
            old, new = (int(count) if count else 1 for count in hunk.groups())
            row["hunks"].append(([], []))
        elif not row["hunks"]:
            row["new"] |= line.startswith("new file mode")
            row["deleted"] |= line.startswith("deleted file mode")
            row["from"] = line.removeprefix("rename from ") if line.startswith("rename from ") else row["from"]
            said.append(line)
        elif line[:1] in ("+", "-", " ") and (old > 0 or new > 0) or blanks and not line and old > 0:
            sign, content = line[:1] or " ", line[1:]
            before, after = row["hunks"][-1]
            if sign != "+":
                old -= 1
                before.append(content)
            if sign != "-":
                new -= 1
                after.append(content)
            if sign != " ":
                row["added" if sign == "+" else "removed"].append(content)
        elif line.startswith("+"):
            row["twice"] = True
        else:
            said.append(line)
    return files, "\n".join(said)


def read_diff(report):
    readings = [_read(report, blanks) for blanks in (False, True)]
    return next((reading for reading in readings if not _missing(report, reading[0])), readings[0])


def _missing(report, files):
    totals = [tuple(int(count or 0) for count in found.groups()) for found in TOTAL.finditer(report)]
    read = (len(files), *(sum(len(row[side]) for row in files.values()) for side in ("added", "removed")))
    parts = list(map(int, PART_LINE.findall(report)))
    if parts != sorted(parts) or any(row["twice"] for row in files.values()):
        return "each part stands once, at the place of its number: a part sent again replaces the cut one"
    if files and read in totals:
        return None
    if files and totals:
        return "{} files, +{} and -{} lines arrived, the total names {} files, +{} and -{}".format(*read, *max(totals))
    return "the total is missing" if files else "it is missing"


def _alone(name, lines, patterns, trailing):
    for line in map(str.strip, lines):
        for row in added_comments([(name, "", line)], patterns)[0]:
            if not STRING.match(row["text"]) and (trailing or line.startswith(row["text"])):
                yield row["text"]


def _comments(files, patterns):
    rows, limits = added_comments([(name, None if row["new"] else "\n".join(before), "\n".join(after)) for name, row in files.items()
                                   for before, after in row["hunks"]], patterns)
    rows = [row for row in rows if not (quote := STRING.match(row["text"])) or len(quote[1]) == 3]
    unread = {limit.partition(": comments not checked")[0] for limit in limits}
    origin = {name + suffix: name for name, row in files.items() if not row["new"]
              for suffix in ("", ".js" if (language(name) or ("",))[0] == "markup" else "")}
    alone = lambda name, side: "\n".join(_alone(name, files[origin[name]][side], patterns, origin[name] in unread))
    rows += added_comments([(name, alone(name, "removed"), alone(name, "added")) for name in origin], patterns)[0]
    return (list(dict.fromkeys((origin.get(row["path"], row["path"]), row["text"]) for row in rows)),
            sorted(name for name in unread if language(name) is None or files[name]["new"]))


def _faults(files, patterns, whole):
    comments, unread = _comments(files, patterns)
    found = ["Remove the comment you added in " + name + ": " + comment for name, comment in comments]
    for name, row in files.items():
        if KEY_FILE.search(name) and row["new"]:
            found.append("Take the file with keys out of the change: " + name + ".")
        if TEST_PATH.search(row["from"] or name) and (row["deleted"] or not TEST_PATH.search(name)):
            found.append("Do not delete a test: " + (row["from"] or name) + "." + KEPT_BY)
        elif TEST_PATH.search(name):
            skipped, less = weaker(row["added"], row["removed"])
            found += ["Do not skip or switch off a test: " + name + "."] * skipped + ["Do not take checks out of a test: " + name + "." + KEPT_BY] * less
    if whole and not any(TEST_PATH.search(name) for name in files):
        found.append("No test file changed: write the tests of this change.")
    keys = ["Remove the key or password from " + name + ", also from the earlier commits of the branch."
            for name, row in files.items() if any(_holds_key(line) or PRIVATE_KEY.search(line) for line in row["added"])]
    return {"problems": [redact(problem) for problem in found], "keys": keys, "unread": unread}


def _stated(report, before):
    stated, again = dict(before), []
    for name, asked in DECLARED.items():
        lines = re.findall(r"(?im)^(?!\+)[^\w\n]*(?:\d+ ?[.)|][^\w\n]*)?" + name + r"\b(.*)$", report)
        number = lines and re.match(r"\W*(\d+)\b", lines[-1])
        if number:
            stated[name] = int(number[1])
        elif lines or name not in before:
            again.append("a line " + name + ": " + asked)
    return stated, again


def _untouched(task, files):
    proposal = task.get("proposal") or {}
    planned = NAMED_FILE.findall("\n".join([*technical_lines(proposal.get("technical")), *(step["text"] for step in plan_steps(task))]))
    return [name for name in dict.fromkeys(planned) if language(name) and not any(("/" + path).endswith("/" + name) for path in files)]


def _answered(problems, answers):
    accepted = {}
    for answer in answers:
        number, _, reason = answer.partition("=")
        if not number.isdecimal() or not 0 < int(number) <= len(problems):
            raise ValueError("--accept is NUMBER=REASON with the number of a listed problem; a key or password is never accepted")
        accepted[problems[int(number) - 1]] = text(reason, "reason", limit=1000)
    return accepted


def refuse_closed(task):
    if task["state"] in TERMINAL_STATES:
        raise ValueError("Task " + task["task_id"] + " is " + task["state"] + "; a later commit needs a task of its own" + (
            ". Its open pull request is judged again with `ase task brief " + task["task_id"] + " --role ac` or `review` and `ase task "
            "evidence record --base`" if task["state"] == "COMPLETED" else ""))


def accept(store, task_id, repository, *, sha, log, look=False, without_diff=None, answers=()):
    from .remote_work import left_out
    tasks = TaskService(store)
    task = tasks.snapshot(task_id)
    refuse_closed(task)
    names = elsewhere(store, task["contract"], tasks.execution_plan(task_id)["checks"])
    if repository not in names:
        raise ValueError("A report is checked for a repository on another machine: " + (", ".join(names) or "this task has none"))
    report = read_log(log, REPORT_LIMIT_BYTES)
    if without_diff is not None:
        text(without_diff, "reason for a report without the diff", limit=1000)
    digest = hashlib.sha256(report.encode("utf-8")).hexdigest()
    old = (read_record(store.db, KIND, task_id)["payload"] or {}).get(repository)
    if look and (not old or not old["looked"] and old["report_sha256"] == digest):
        raise ValueError("--look takes the answer to the brief --role recheck; " + (
            "this is the report that was checked before it" if old else "check the report on the change first, without --look"))
    head(store, task_id, repository, sha)
    (files, said), same = read_diff(report), bool(old) and old["sha"] == sha
    lost = _missing(report, files)
    again = left_out("recheck" if look else None, said, sha)
    before = old.get("stated", {}) if same else {}
    stated, unstated = _stated(report, before) if lost and (old["without_diff"] if same else without_diff) else ({}, [])
    again += unstated
    if lost and not same and not without_diff:
        again.append("the whole diff, or the part of it that is missing or was cut off: " + WHOLE_DIFF + " (" + lost + ")")
    answer = {"repository": repository, "sha": sha}
    if again:
        return {**answer, "status": "SEND_BACK", "send": AGAIN + "; ".join(again) + ".",
                "next_action": "put what comes into the same file, a part of the diff at the place of its number, and check it. "
                               "Until then the task waits for the report on " + short(sha)
                               + (", the one checked on " + short(old["sha"]) + " is kept" if old and not same else "") + "; a diff the window cannot carry stays out with --without-diff REASON"}
    faults = _faults(files, load_patterns(store.repo), not lost)
    if same and lost:
        entry = {**old, "files": None if without_diff else old.get("files"),
                 **{kind: list(dict.fromkeys(old[kind] + rows)) for kind, rows in faults.items()}}
    else:
        code = [hashlib.sha256(line.strip().encode("utf-8")).hexdigest()[:8] for name, row in files.items()
                if not name.lower().endswith(NOT_CODE) for line in row["added"] if line.strip()]
        fresh = sum((Counter(code) - Counter(old["code"] if old and old["looked"] else [])).values())
        entry = {**faults, "sha": sha, "files": None if lost else sorted(files), "code": code, "looked": not lost and fresh < SMALLEST_LOOK,
                 "without_diff": without_diff if lost else None, "report_sha256": digest}
        if not lost and len(names) == 1:
            answer["named_in_the_plan_but_not_changed"] = _untouched(task, files)
    earlier = old.get("counted") or {old["sha"]: len(old.get("files") or ())} if old else {}
    entry.update(stated=stated, recorded=now(), counted={**earlier, sha: len(entry.get("files") or ())})
    listed = _listed(entry)
    accepted = {**(old["accepted"] if same else {}), **_answered(_listed(old) if same else listed, answers)}
    entry["accepted"] = {problem: reason for problem, reason in accepted.items() if problem in listed}
    if look or not (same and lost) or stated != before:
        entry["look_log" if look else "log"] = keep_log(store, task_id, redact(report).encode("utf-8"))
    entry["looked"] |= look
    with transaction(store.db) as db:
        saved = read_record(db, KIND, task_id)
        write_record(db, KIND, task_id, {**(saved["payload"] or {}), repository: entry}, expected_revision=saved["revision"])
    left = _open(entry)
    answer.update(status="SEND_BACK" if left else "ACCEPTED", problems=left)
    if left:
        answer["send"] = ("Before this goes on, fix commit " + short(sha) + ":\n" + "\n".join(left)
                          + "\nThen commit, run the checks again at that commit and report as before.")
    elif not entry["looked"]:
        answer["next_action"] = _look_action(task_id, repository)
    if entry["without_diff"]:
        answer["not_read"] = NOT_READ
    return answer


def _listed(entry):
    comments, tests = (entry.get("stated", {}).get(name) for name in DECLARED)
    return [*entry["problems"],
            *([f"Remove the comment lines you added ({comments})."] if comments else []),
            *(["No test was added: write the tests of this change."] if tests == 0 else [])]


def _open(entry):
    return [*(f"{number}. {problem}" for number, problem in enumerate(_listed(entry), 1) if problem not in entry["accepted"]),
            *entry["keys"]]


def _look_action(task_id, repository):
    return ("hand `ase task brief " + task_id + " --role recheck --repository " + repository + "` to the chat that wrote the code and "
            "check its answer with `ase task evidence report " + task_id + " --repository " + repository + " --sha <full commit> --log FILE "
            "--look`")


def changed_files(store, task_id, repository):
    entry, head_entry = ((read_record(store.db, kind, task_id)["payload"] or {}).get(repository) or {} for kind in (KIND, HEADS_KIND))
    return entry.get("files") if entry and entry["sha"] == head_entry.get("sha") else None


def counted(store, task_id, repository, sha):
    return ((read_record(store.db, KIND, task_id)["payload"] or {}).get(repository) or {}).get("counted", {}).get(sha)


def report_items(store, task_id, names):
    reports = read_record(store.db, KIND, task_id)["payload"] or {}
    heads = read_record(store.db, HEADS_KIND, task_id)["payload"] or {}
    for name in names:
        entry, sha = reports.get(name), (heads.get(name) or {}).get("sha")
        item = {"kind": "report", "id": name, "status": "MISSING"}
        if not entry or entry["sha"] != sha:
            yield {**item, "problem": "what the assistant there reported on " + (short(sha) if sha else "its commit")
                   + " was not checked or did not arrive whole: `ase task evidence report " + task_id + " --repository " + name + "`"}
        elif left := _open(entry):
            yield from ({**item, "status": "FAIL", "problem": "send back to the assistant there: " + problem} for problem in left)
        elif not entry["looked"]:
            yield {**item, "problem": "the second look at " + short(sha) + " is open: " + _look_action(task_id, name)}


def owner_notes(store, task_id):
    return [name + ": " + note for name, entry in (read_record(store.db, KIND, task_id)["payload"] or {}).items() for note in [
        *(["the change was not read here: " + entry["without_diff"]] if entry["without_diff"] else []),
        *(["comments were not checked in " + ", ".join(entry["unread"])] if entry["unread"] else []),
        *(problem + " The lead kept it: " + reason for problem, reason in entry["accepted"].items())]]
