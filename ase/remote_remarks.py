import re

from .framework import short
from .state import read_record, text, transaction, write_record

KIND = "remote_remark"
FINDING = r"(?m)^(?!\+)[^\w\n]*(?:\d+ ?[.)|][^\w\n]*)?%s\b(?!\W*M\d+\b)[.)\]]*[^\w\n./\\@+(\[]*(\S.*?:\d+.*)$"
REMARK, SERIOUS = re.compile(FINDING % "P3"), re.compile(FINDING % "P[12]")
FOUND = re.compile(r"(?m)^(?!\+)[^\w\n]*(?:\d+ ?[.)|][^\w\n]*)?(P[12]\b.*)$")
OPEN = {"implement": "OPEN REMARKS of earlier reviews. Fix one only in code this task adds or where the plan names it; say for each in one line: fixed, kept with the "
                     "reason, or outside this task, with file:line",
        "review": "OPEN REMARKS of earlier reviews. Say for each in one line whether it still holds, with file:line; raise one as a "
                  "finding only when it is a P1 or P2 by the steps below"}
OPEN["recheck"] = OPEN["implement"]
ANSWERED = "ANSWERED EARLIER. Raise one again only with new evidence"


def found_before(answer):
    return [line.strip() for line in FOUND.findall(answer)]


def serious(answer):
    return [line.strip()[:120] for line in SERIOUS.findall(answer) if re.search(r"[./]", re.split(r":\d", line)[0])]


def _repeats(row, remark, sha):
    words = lambda line: re.findall(r"\w+", (line if row["sha"] == sha else re.sub(r":\d+(?:-\d+)?", "", line)).casefold())
    return (row["sha"] == sha or "answer" not in row) and words(row["text"]) == words(remark)


def _line(name, row):
    return name + " at " + short(row["sha"]) + ": " + row["text"] + (" -> " + row["answer"] if "answer" in row else "")


def keep(store, entry, answer):
    kept = {}
    with transaction(store.db) as db:
        saved = read_record(db, KIND, entry["repository"])
        rows = saved["payload"] or {}
        known = list(rows.values())
        for remark in (line.strip(" *`|\r")[:500] for line in REMARK.findall(answer)):
            same = next((row for row in known if _repeats(row, remark, entry["sha"])), None)
            if not same:
                row = kept["M" + str(len(rows) + len(kept) + 1)] = {"text": remark, "sha": entry["sha"]}
                known.append(row)
            elif same["sha"] != entry["sha"]:
                known.remove(same)
        if kept:
            write_record(db, KIND, entry["repository"], {**rows, **kept}, expected_revision=saved["revision"])
    return [_line(name, row) for name, row in kept.items()]


def _rows(store, repository):
    return sorted((read_record(store.db, KIND, repository)["payload"] or {}).items(), key=lambda item: int(item[0][1:]))


def _in_change(row, files):
    place = re.split(r":\d", row["text"])[0].replace("\\", "/")
    return any(place.endswith(name) or ("/" + name).endswith("/" + place.rpartition(" ")[2]) for name in files or ())


def lines(store, task_id, repository, role):
    from .remote_report import changed_files
    rows, files = _rows(store, repository) if role in OPEN else [], changed_files(store, task_id, repository)
    left = [_line(name, row) for name, row in rows if "answer" not in row]
    done = [_line(name, row) for name, row in rows if "answer" in row and role == "review" and (row["answered_in"] == task_id or _in_change(row, files))]
    return [*([OPEN[role], *left] if left else []), *([ANSWERED, *done] if done else [])]


def for_the_owner(store, task_id, repository):
    return [repository + ": remark " + _line(name, row) for name, row in _rows(store, repository)
            if row.get("answered_in", task_id) == task_id]


def answer(store, task_id, repository, name, words):
    with transaction(store.db) as db:
        saved = read_record(db, KIND, repository)
        rows = saved["payload"] or {}
        if name not in rows:
            raise ValueError("Unknown remark " + name + " of " + repository + "; kept are: " + (", ".join(rows) or "none"))
        row = {**rows[name], "answer": text(words, "answer", limit=1000), "answered_in": task_id}
        write_record(db, KIND, repository, {**rows, name: row}, expected_revision=saved["revision"])
    return {"id": name, "repository": repository, **row}
