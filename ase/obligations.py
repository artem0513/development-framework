import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import uuid

from . import workspace_state
from .core import redact, test_counts
from .findings import _excerpt
from .framework import STAMP_FIELD, short, stamp
from .inspection import OBJECT_ID, SOURCE_STATUS, safe_git, source_status
from .native_paths import state_io
from .profiles import evaluate_contract_profiles, is_recorded
from .projects import _safe_state
from .prompts import KIND as PROMPT_KIND, PREFIX, resolve
from .remote_remarks import keep as keep_remarks
from .state import append_event, encode, hash_value, read_record, text, transaction, write_record
from .store import now
from .tasks import TERMINAL_STATES, TRACKED_STEPS_FIELD, TaskService
from .workspace_state import WORKSPACE_REPOSITORY

RESULTS = ("PASS", "FAIL", "BLOCKED")
STEP_STATUSES = ("open", "done", "awaiting-owner", "dropped-by-owner")
OPEN_STEP_STATUSES = ("open", "awaiting-owner")
LOG_EXCERPT_LIMIT_BYTES = 64 * 1024
REPORT_LIMIT_BYTES = 1024 * 1024
LINE_ITEM_CHARACTERS = 160
GATE_REASON_LIMIT = 8
WAITING_LIMIT = 3
HELPER_LIMIT = 8
RECORDS_KIND = "recorded_evidence"
AGAIN_KIND = "judged_again"
HEADS_KIND = "repository_heads"
DISPOSITIONS_KIND = "evidence_dispositions"
STEPS_KIND = "plan_steps"
ITEM_PREFIX = "Open item: "
JUDGING_NOTE = ("These records are the implementer's own reports. Judge each clause's observed result and log against "
                "its expected result: a log that stops before the expected result (a 5xx after validation, a missing "
                "dependency) is not PASS, whatever the record says. A clause in owner_accepted_blocked was accepted by "
                "the owner as BLOCKED: it does not keep the criterion from PASS; name it in limitations, not in "
                "missing_coverage.")


def _key(evidence_id, clause_id):
    return evidence_id if clause_id is None else evidence_id + "/" + clause_id


def _recorded_specs(checks):
    return [spec for spec in checks if is_recorded(spec)]


def _spec(tasks, task_id, evidence_id):
    spec = next((item for item in tasks.execution_plan(task_id)["checks"] if item.get("id") == evidence_id), None)
    if spec is None:
        raise ValueError("Unknown evidence id: " + str(evidence_id))
    if not is_recorded(spec):
        raise ValueError("Evidence " + evidence_id + " runs with `ase task check`; only recorded or e2e evidence is recorded")
    return spec


def _binding(task, spec):
    return hash_value([spec, task["contract_hash"]] if spec["kind"] == "verdict" else spec)


def _full_sha(sha, option="--sha"):
    if not isinstance(sha, str) or not OBJECT_ID.fullmatch(sha):
        raise ValueError(option + " must be the full commit id, as `git rev-parse HEAD` prints it")
    return sha


def _repository_key(name):
    return "/".join(part for part in name.replace("\\", "/").split("/") if part not in ("", ".")).casefold()


def _declared_name(store, repository):
    from .repositories import declared_repositories
    names = {"": WORKSPACE_REPOSITORY, **{_repository_key(name): name for name in declared_repositories(store.repo)}}
    return repository if repository in names.values() else names.get(_repository_key(repository))


def is_local(store, repository):
    return _declared_name(store, repository) is not None


def elsewhere(store, contract, checks):
    return only_elsewhere(store, contract, checks) if any(spec["kind"] == "verdict" for spec in checks) else []


def only_elsewhere(store, contract, checks):
    if contract["profile"] != "software":
        return []
    names = sorted({spec["repository"] for spec in _recorded_specs(checks)})
    if len(_recorded_specs(checks)) != len(checks) or any(is_local(store, name) for name in names):
        return []
    return names


def _head(store, repository, heads):
    name = _declared_name(store, repository)
    if name is None:
        entry = heads.get(repository)
        return {"sha": entry["sha"], "dirty": False} if entry else {"error": "its commit is not recorded; run "
                                                                            "`ase task evidence head`"}
    try:
        from .repositories import repository_path
        path = store.repo if name == WORKSPACE_REPOSITORY else repository_path(store.repo, name)
        return {"sha": safe_git(path, "rev-parse", "HEAD"),
                "dirty": bool(source_status(safe_git(path, "status", *SOURCE_STATUS)))}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {"error": "its HEAD could not be read (" + type(error).__name__ + ")"}


def _approved(store, task):
    approval = read_record(store.db, "approval", task["task_id"])["payload"]
    if (not approval or approval.get("proposal_hash") != task["proposal_hash"]
            or approval.get("contract_hash") != task["contract_hash"]):
        return None
    return approval


def technical_lines(value):
    if isinstance(value, dict):
        return [str(name) + ": " + "; ".join(technical_lines(part)) for name, part in value.items()]
    if isinstance(value, list):
        return [line for part in value for line in (["; ".join(technical_lines(part))] if isinstance(part, (dict, list)) else technical_lines(part))]
    return [] if value is None else str(value).strip().splitlines()


def plan_steps(task):
    steps = (task.get("proposal") or {}).get("steps") or []
    if isinstance(steps, str):
        steps = [steps]
    if not isinstance(steps, list):
        return []
    return [{"id": "S" + str(number), "text": str(step)} for number, step in enumerate(steps, 1)]


def decoded(raw, errors="replace"):
    return raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", errors=errors)


def read_log(log, limit=LOG_EXCERPT_LIMIT_BYTES):
    source = Path(log)
    raw = source.read_bytes() if source.stat().st_size <= limit else b""
    if not raw.strip():
        raise ValueError("--log must be a nonempty log excerpt of at most " + str(limit) + " bytes")
    return decoded(raw)


def final_answer(answer):
    *_, last = re.split(r"(?m)^[^\w\n]*ANSWER BEGIN[^\w\n]*$", answer)
    if last == answer:
        return answer, []
    return last, [] if re.search(r"(?m)^[^\w\n]*ANSWER END[^\w\n]*$", last) else ["the line ANSWER END"]


def keep_log(store, task_id, content):
    folder = store.root / "tasks" / task_id / "evidence"
    _safe_state(folder)
    state_io(folder).mkdir(parents=True, exist_ok=True)
    path = folder / (uuid.uuid4().hex + ".log")
    with state_io(path).open("xb") as handle:
        handle.write(content)
    return str(path)


def record(store, task_id, evidence_id, *, result, sha, log, observed, clause_id=None, base=None):
    tasks = TaskService(store)
    task = tasks.snapshot(task_id)
    spec = _spec(tasks, task_id, evidence_id)
    verdict = spec["kind"] == "verdict"
    again = verdict and task["state"] == "COMPLETED"
    if task["state"] in TERMINAL_STATES and not again:
        raise ValueError("A terminal task takes no new evidence")
    if again != (base is not None):
        raise ValueError("--base is for a new verdict on a completed task, and only for it: the commit of the branch it was compared with")
    clauses = [clause["id"] for clause in spec.get("clauses", [])]
    if clauses and clause_id not in clauses:
        raise ValueError("E2E evidence " + evidence_id + " is recorded per clause: --clause " + " | ".join(clauses))
    if not clauses and clause_id is not None:
        raise ValueError("Only e2e evidence has clauses: " + evidence_id)
    if result not in RESULTS:
        raise ValueError("--result must be one of " + ", ".join(RESULTS))
    _full_sha(sha)
    text(observed, "observed result", limit=4000)
    answer, cut = final_answer(redact(read_log(log, REPORT_LIMIT_BYTES))) if verdict else (redact(read_log(log)), [])
    content = answer.encode("utf-8")
    if len(content) > LOG_EXCERPT_LIMIT_BYTES:
        raise ValueError("The verdict is longer than " + str(LOG_EXCERPT_LIMIT_BYTES) + " bytes: save it from the line ANSWER BEGIN on")
    if again:
        _full_sha(base, "--base")
        judged = (read_record(store.db, HEADS_KIND, task_id)["payload"] or {}).get(spec["repository"], {}).get("sha")
        if sha != judged:
            raise ValueError("A completed task is judged again only at its own commit " + str(judged)
                             + "; a later commit needs a task of its own")
    if verdict:
        others = [key for key, other in [*(read_record(store.db, RECORDS_KIND, task_id)["payload"] or {}).items(),
                                         *((row["evidence_id"], row) for row in judged_again(store, task_id))]
                  if (again or key != evidence_id) and other.get("log_sha256") == hashlib.sha256(content).hexdigest()]
        if others:
            raise ValueError("This report is already recorded as " + ", ".join(others)
                             + "; each verdict comes from its own separate session")
    entry = {"evidence_id": evidence_id, "clause_id": clause_id, "result": result, "sha": sha,
             "repository": spec["repository"], "observed": observed, "log": keep_log(store, task_id, content),
             "log_sha256": hashlib.sha256(content).hexdigest(), "spec_sha256": _binding(task, spec), "recorded": now()}
    if verdict and not is_local(store, spec["repository"]):
        from .remote_remarks import serious
        from .remote_work import coverage, difference, left_out
        whole = None if again else last_whole(store, task, spec)
        here = {row["id"] for row in tasks.execution_plan(task_id)["checks"] if row.get("repository") == spec["repository"]}
        criteria = [row["id"] for row in task["contract"]["acceptance"] if spec["role"] == "ac" and here & set(row["evidence_ids"])]
        entry["left_out"] = left_out(spec["role"], answer, sha, criteria, whole) + cut
        if spec["role"] == "review" and result == "PASS":
            entry["left_out"] += ["the FAIL its own line asks for (" + line + ")" for line in serious(answer)]
        _, entry["files_named"], entry["merge_base"] = coverage(answer) or (0, 0, "")
        if whole and difference(answer):
            entry.update(merge_base=whole["merge_base"], files_named=None)
        if whole and (difference(answer) or result == "BLOCKED" or entry["left_out"]):
            previous = read_record(store.db, RECORDS_KIND, task_id)["payload"][_key(evidence_id, clause_id)]
            entry.update(whole=whole, found=[*previous.get("found", []), {key: previous[key] for key in ("sha", "log")}] if previous.get("whole") else [])
    if again:
        entry.update(base=base, **{STAMP_FIELD: stamp()})
    entry["record_sha256"] = hash_value(entry)
    kind = AGAIN_KIND if again else RECORDS_KIND
    with transaction(store.db) as db:
        old = read_record(db, kind, task_id)
        payload = {**(old["payload"] or {}), entry["record_sha256"] if again else _key(evidence_id, clause_id): entry}
        write_record(db, kind, task_id, payload, expected_revision=old["revision"])
        append_event(db, task_id + ":" + kind + ":" + entry["record_sha256"], kind, task_id, entry)
    problem = _log_problem(spec, entry, _criteria(task, payload, read_record(store.db, DISPOSITIONS_KIND, task_id)["payload"] or {})) or (
        cut and ("BLOCKED", "the answer ends before " + cut[0] + ": findings may be missing"))
    remarks = keep_remarks(store, entry, answer) if spec.get("role") == "review" and not problem and not is_local(store, spec["repository"]) else []
    problem = problem or not again and result == "PASS" and _other_scope(store, task, payload.values(), entry)
    return {**entry, **({"remarks": remarks} if remarks else {}), **({"problem": problem[1]} if problem else {})}


def last_whole(store, task, spec):
    entry = (read_record(store.db, RECORDS_KIND, task["task_id"])["payload"] or {}).get(_key(spec["id"], None))
    if not entry or entry["spec_sha256"] != _binding(task, spec) or task["contract"].get("risk") == "HIGH":
        return None
    if entry.get("whole"):
        return entry["whole"]
    from .remote_report import counted
    whole = {key: entry.get(key) for key in ("sha", "result", "log", "merge_base", "files_named")}
    complete = (entry["result"] in ("PASS", "FAIL") and entry.get("merge_base") and not entry.get("left_out") and not _log_problem(spec, entry, {})
                and counted(store, task["task_id"], entry["repository"], entry["sha"]) in (0, entry["files_named"]))
    return whole if complete else None


def judged_again(store, task_id):
    return sorted((read_record(store.db, AGAIN_KIND, task_id)["payload"] or {}).values(), key=lambda entry: entry["recorded"])


def head(store, task_id, repository, sha):
    tasks = TaskService(store)
    closed = tasks.snapshot(task_id)["state"] in TERMINAL_STATES
    named = sorted({spec["repository"] for spec in _recorded_specs(tasks.execution_plan(task_id)["checks"])})
    if repository not in named:
        raise ValueError("No recorded evidence of this task runs in repository " + str(repository)
                         + "; its recorded evidence names: " + (", ".join(named) or "none"))
    if is_local(store, repository):
        raise ValueError("Repository " + repository + " is on this machine; its HEAD is read from Git")
    entry = {"sha": _full_sha(sha), "recorded": now()}
    with transaction(store.db) as db:
        old = read_record(db, HEADS_KIND, task_id)
        current = (old["payload"] or {}).get(repository)
        if current and current["sha"] == sha:
            return {"repository": repository, **current}
        if closed:
            raise ValueError("A closed task keeps the commit it was judged at; a later commit needs a task of its own")
        write_record(db, HEADS_KIND, task_id, {**(old["payload"] or {}), repository: entry},
                     expected_revision=old["revision"])
    return {"repository": repository, **entry}


def dispose(store, task_id, evidence_id, *, clause_id, user_message_ref, reason):
    text(reason, "reason", limit=4000)
    text(user_message_ref, "user_message_ref", limit=2000)
    captured = resolve(store, user_message_ref.strip())
    if captured is None:
        raise ValueError("Only the owner accepts a BLOCKED result: --user-message-ref prompt:<id> from `ase prompt list`. "
                         "Without the hooks that record the owner's messages no such id exists: offer the owner to "
                         "install them (scripts/install_agent_hooks.py)")
    tasks = TaskService(store)
    if evidence_id == WORKSPACE_REPOSITORY:
        if not elsewhere(store, tasks.snapshot(task_id)["contract"], tasks.execution_plan(task_id)["checks"]):
            raise ValueError("Only a task whose code is elsewhere has changes in this workspace accepted; here the gate checks them")
        return workspace_state.accept(store, tasks.snapshot(task_id), captured, user_message_ref.strip(), reason)
    spec = _spec(tasks, task_id, evidence_id)
    key = _key(evidence_id, clause_id)
    with transaction(store.db) as db:
        entry = (read_record(db, RECORDS_KIND, task_id)["payload"] or {}).get(key)
        if (not entry or entry["result"] != "BLOCKED"
                or entry["spec_sha256"] != _binding(tasks.snapshot(task_id), spec)):
            raise ValueError("Only a current BLOCKED record can be accepted by the owner: " + key)
        if captured["captured"] <= entry["recorded"]:
            raise ValueError("The cited owner prompt predates this BLOCKED record; cite the owner decision made after it")
        decision = {"record_sha256": entry["record_sha256"], "user_message_ref": user_message_ref.strip(),
                    "prompt_excerpt": _excerpt(captured["text"]), "reason": reason, "recorded": now()}
        old = read_record(db, DISPOSITIONS_KIND, task_id)
        write_record(db, DISPOSITIONS_KIND, task_id, {**(old["payload"] or {}), key: decision},
                     expected_revision=old["revision"])
    return {"id": key, **decision}


def step(store, task_id, step_id, status, *, note=None, user_message_ref=None):
    if status not in STEP_STATUSES:
        raise ValueError("--status must be one of " + ", ".join(STEP_STATUSES))
    if user_message_ref is not None and status != "dropped-by-owner":
        raise ValueError("--user-message-ref is only for dropped-by-owner")
    tasks = TaskService(store)
    with transaction(store.db) as db:
        task = tasks.snapshot(task_id)
        if task["state"] == "CANCELLED":
            raise ValueError("Task " + task_id + " is CANCELLED; its steps are closed")
        approval = _approved(store, task)
        if approval is None:
            raise ValueError("Plan steps are tracked once the owner approved the current proposal")
        if not approval.get(TRACKED_STEPS_FIELD):
            raise ValueError("This plan was approved before plan steps were tracked; its steps are not checked")
        steps = {item["id"]: item for item in plan_steps(task)}
        if step_id not in steps:
            raise ValueError("Unknown plan step " + str(step_id) + "; the approved proposal has "
                             + (", ".join(steps) or "no steps"))
        entry = {"status": status, "recorded": now()}
        if status != "open":
            entry["note"] = text(note, "step note", limit=2000)
        if status == "dropped-by-owner":
            captured = resolve(store, (user_message_ref or "").strip())
            if captured is None:
                raise ValueError("Only the owner drops an approved step: --user-message-ref prompt:<id> from `ase prompt list`")
            if captured["captured"] <= max([approval["approved_at_utc"], *(
                    row["at"] for row in approval.get("refined", []) if any(line.startswith("+ steps: ") for line in row["difference"]))]):
                raise ValueError("The cited owner prompt predates the plan approval; cite the owner decision to drop this step")
            entry.update(user_message_ref=user_message_ref.strip(), prompt_excerpt=_excerpt(captured["text"]))
        old = read_record(db, STEPS_KIND, task_id)
        stored = old["payload"] or {}
        current = stored.get("steps", {}) if stored.get("proposal_hash") == task["proposal_hash"] else {}
        write_record(db, STEPS_KIND, task_id, {"proposal_hash": task["proposal_hash"], "steps": {**current, step_id: entry}},
                     expected_revision=old["revision"])
        append_event(db, task_id + ":" + STEPS_KIND + ":" + hash_value({"step": step_id, **entry}), STEPS_KIND, task_id,
                     {"step": step_id, **entry})
    return {"step": step_id, "text": steps[step_id]["text"], **entry}


def results_of(name, answer, between=r".*?\b"):
    return [(found[1], found[0].strip()) for found in re.finditer(
        r"(?m)^[^\w\n]*(?:\d+[^\w\n]+)?(?:(?i:criterion)[^\w\n]+)?" + re.escape(name) + r"(?!\w)" + between
        + r"(PASS|FAIL|BLOCKED)(?:E[DS]|S|URE)?\b.*$", answer)]


def _log_problem(spec, entry, criteria):
    try:
        raw = state_io(Path(entry["log"])).read_bytes()
    except (OSError, KeyError, TypeError, ValueError):
        return "BLOCKED", "its recorded log is missing"
    if hashlib.sha256(raw).hexdigest() != entry.get("log_sha256"):
        return "BLOCKED", "its recorded log was altered"
    if spec["kind"] == "verdict" and not _states_verdict(raw.decode("utf-8", errors="replace"), entry):
        return "BLOCKED", (entry["result"] + " recorded, but its log has no line `VERDICT: " + entry["result"]
                           + "` followed by the commit it judged, or states another verdict as well")
    if spec["kind"] == "verdict" and entry["result"] == "PASS":
        log = raw.decode("utf-8", errors="replace")
        against = next((line for name, waived in criteria.items() for result, line in results_of(name, log)
                        if result == "FAIL" or result == "BLOCKED" and not waived), None)
        if against:
            return "BLOCKED", ("PASS recorded, but its log says: " + against[:200]
                               + " (what the base shows is told in words, without FAIL)")
        if entry.get("left_out"):
            return "BLOCKED", ("PASS recorded, but the answer leaves out " + ", ".join(entry["left_out"])
                               + ": ask that chat for a complete new answer")
    if spec["kind"] != "test" or entry["result"] != "PASS":
        return None
    counts = test_counts(raw.decode("utf-8", errors="replace"), spec.get("parser"))
    if counts["failed"] or counts["skipped"]:
        return "FAIL", "PASS recorded, but its log shows failed or skipped tests"
    if counts["total"] <= 0:
        return "BLOCKED", ("PASS recorded, but its log shows no executed test count: the evidence names its `parser` and "
                           "the excerpt keeps the runner's own result lines")
    return None


def _states_verdict(log, entry):
    stated = {word.upper() for word in re.findall(r"(?i)\bverdict\b(?:\W+is)?\W+(PASS|FAIL|BLOCKED)\b", log)}
    line = re.search(r"(?im)^\W*VERDICT\W+" + entry["result"] + r"[^\w\n]*$", log)
    commit = line and re.search(r"\b[0-9a-f]{7,64}\b", log[line.end():].lower())
    return stated == {entry["result"]} and bool(commit) and entry["sha"].startswith(commit[0])


def _criteria(task, records, dispositions):
    waived = {key.partition("/")[0] for key, row in dispositions.items()
              if row["record_sha256"] == (records.get(key) or {}).get("record_sha256")}
    return {row["id"]: bool(waived & set(row["evidence_ids"])) for row in task["contract"]["acceptance"]}


def _other_scope(store, task, records, entry):
    from .remote_report import counted
    base = entry.get("merge_base")
    if not base:
        return None
    current = {_binding(task, spec) for spec in _recorded_specs(TaskService(store).execution_plan(task["task_id"])["checks"])}
    others = [row for row in records if row.get("merge_base") and row["repository"] == entry["repository"] and row["sha"] == entry["sha"]
              and row["spec_sha256"] in current]
    other = next((row["merge_base"] for row in others if not (row["merge_base"].startswith(base) or base.startswith(row["merge_base"]))), None)
    if other:
        return "BLOCKED", ("the verdicts compare with different commits, " + base + " and " + other
                           + ": `git merge-base` there tells which is right; the other chat gives a complete new answer")
    judged = entry.get("whole") or entry
    counts = {judged["files_named"], counted(store, task["task_id"], entry["repository"], judged["sha"]),
              *(whole["files_named"] for row in others if (whole := row.get("whole") or row)["sha"] == judged["sha"])} - {None, 0}
    return ("BLOCKED", "the verdicts and the diff checked here name " + " and ".join(map(str, sorted(counts))) + " files of the change: `git diff "
            "--shortstat " + base + "` there tells which is right; check the whole diff again (`ase task evidence report`), or the chat with "
            "the wrong number gives a complete new answer on the whole change") if len(counts) > 1 else None


def _evaluate_recorded(store, task, specs):
    task_id = task["task_id"]
    records = read_record(store.db, RECORDS_KIND, task_id)["payload"] or {}
    heads = read_record(store.db, HEADS_KIND, task_id)["payload"] or {}
    dispositions = read_record(store.db, DISPOSITIONS_KIND, task_id)["payload"] or {}
    criteria = _criteria(task, records, dispositions)
    repositories, items, accepted, results = {}, [], [], {}
    for spec in specs:
        repository = spec["repository"]
        if repository not in repositories:
            repositories[repository] = _head(store, repository, heads)
            if "error" in repositories[repository]:
                items.append({"kind": "repository", "id": repository, "status": "UNKNOWN_HEAD",
                              "problem": repositories[repository]["error"]})
        current = repositories[repository]
        failed, open_keys, accepted_keys = False, [], []
        for clause in spec.get("clauses") or [None]:
            key = _key(spec["id"], None if clause is None else clause["id"])
            entry = records.get(key)
            item = {"kind": "evidence" if clause is None else "clause", "id": key, "repository": repository}
            if clause is not None:
                item["expected"] = clause["expected"]
            if entry is None or entry.get("spec_sha256") != _binding(task, spec):
                item.update(status="MISSING", problem="not recorded" if entry is None
                            else "recorded for an earlier version of " + ("the requirements" if spec["kind"] == "verdict"
                                                                          else "this evidence"))
            elif "error" in current:
                item.update(status=entry["result"], problem="recorded at " + short(entry["sha"])
                            + "; the current head of " + repository + " is unknown")
            elif entry["sha"] != current["sha"]:
                item.update(status="STALE", problem="recorded at " + short(entry["sha"]) + ", " + repository
                            + " is at " + short(current["sha"]))
            elif current["dirty"]:
                item.update(status="STALE", problem=repository + " has uncommitted changes that the record at "
                            + short(entry["sha"]) + " does not cover")
            elif (log_problem := _log_problem(spec, entry, criteria)) is not None:
                failed |= log_problem[0] == "FAIL"
                item.update(status=log_problem[0], problem=log_problem[1])
            elif entry["result"] == "PASS" and (other_scope := _other_scope(store, task, records.values(), entry)):
                item.update(status=other_scope[0], problem=other_scope[1])
            elif entry["result"] == "PASS":
                continue
            elif (entry["result"] == "BLOCKED"
                  and (dispositions.get(key) or {}).get("record_sha256") == entry["record_sha256"]):
                accepted.append({"id": key, "observed": entry["observed"],
                                 "owner": dispositions[key]["user_message_ref"], "reason": dispositions[key]["reason"]})
                accepted_keys.append(key)
                continue
            else:
                failed |= entry["result"] == "FAIL"
                item.update(status=entry["result"], problem=entry["result"] + ": " + entry["observed"])
            open_keys.append(key + " (" + item["problem"] + ")")
            if spec.get("required", True):
                items.append(item)
        if open_keys:
            results[spec["id"]] = {"status": "FAIL" if failed else "BLOCKED",
                                   "reason": ITEM_PREFIX + "recorded evidence " + "; ".join(open_keys)}
        else:
            results[spec["id"]] = {"status": "PASS", "method": "recorded result at the current head" + (
                "; BLOCKED accepted by the owner: " + ", ".join(accepted_keys) if accepted_keys else "")}
    return {"items": items, "accepted": accepted, "results": results}


def step_statuses(store, task):
    stored = read_record(store.db, STEPS_KIND, task["task_id"])["payload"] or {}
    return stored.get("steps", {}) if stored.get("proposal_hash") == task["proposal_hash"] else {}


def _step_items(store, task):
    approval = _approved(store, task)
    if approval is None or not approval.get(TRACKED_STEPS_FIELD):
        return []
    statuses, items = step_statuses(store, task), []
    for item in plan_steps(task):
        entry = statuses.get(item["id"], {"status": "open"})
        if entry["status"] in OPEN_STEP_STATUSES:
            items.append({"kind": "step", "id": item["id"], "status": entry["status"], "text": item["text"],
                          **({"note": entry["note"]} if entry.get("note") else {})})
    return items


def _checked_items(store, task, plan, *, fresh):
    specs = [spec for spec in plan["checks"] if not is_recorded(spec) and spec.get("required", True)]
    if not specs:
        return []
    bundle = read_record(store.db, "checks", task["task_id"])["payload"]
    if not bundle or bundle.get("contract_hash") != task["contract_hash"] or bundle.get("plan_hash") != plan["plan_hash"]:
        return [{"kind": "evidence", "id": spec["id"], "status": "MISSING",
                 "problem": "not run for the current plan (`ase task check`)"} for spec in specs]
    from .gates import source_snapshot
    if fresh and (bundle.get("source_changed_during_checks") or bundle.get("fingerprint")
                  != source_snapshot(store, task["contract"], task_id=task["task_id"])["fingerprint"]):
        return [{"kind": "evidence", "id": spec["id"], "status": "STALE",
                 "problem": "the source changed after the last check run (`ase task check`)"} for spec in specs]
    profile = evaluate_contract_profiles(task["contract"], specs, bundle.get("results", []))
    items = []
    for spec in specs:
        result = profile["by_id"].get(spec["id"]) or {"status": "MISSING", "reason": "not evaluated"}
        if result["status"] != "PASS":
            items.append({"kind": "evidence", "id": spec["id"], "status": result["status"],
                          "problem": "last check run: " + result.get("reason", result["status"])})
    return items


def open_results(store, task, specs):
    records = read_record(store.db, RECORDS_KIND, task["task_id"])["payload"] or {}
    heads = read_record(store.db, HEADS_KIND, task["task_id"])["payload"] or {}
    accepted = {row["id"] for row in _evaluate_recorded(store, task, specs)["accepted"]}
    for spec in specs:
        for clause in spec.get("clauses") or [None]:
            key = _key(spec["id"], None if clause is None else clause["id"])
            entry = records.get(key)
            if not entry or entry["result"] == "PASS" or key in accepted:
                continue
            current = entry["spec_sha256"] == _binding(task, spec)
            if ((current or spec["kind"] == "verdict")
                    and entry["sha"] == (heads.get(spec["repository"]) or {}).get("sha")):
                log = state_io(Path(entry["log"]))
                report = log.read_text(encoding="utf-8", errors="replace") if spec["kind"] == "verdict" and log.is_file() else ""
                yield {"id": key, "result": entry["result"],
                       "text": ("" if current else "judged before the requirements changed, so check each point against the "
                                "requirements above: ") + entry["observed"] + ("\n" + report if report else "")}


def gate_view(store, task, checks, stage_id):
    evaluation = _evaluate_recorded(store, task, _recorded_specs(checks))
    reasons = [] if stage_id is not None else [
        ITEM_PREFIX + "plan step " + item["id"] + " " + item["status"] + ": " + item["text"]
        for item in _step_items(store, task)]
    return evaluation["results"], reasons


def context_binding(store, task_id):
    payloads = [read_record(store.db, kind, task_id)["payload"] for kind in (RECORDS_KIND, HEADS_KIND, DISPOSITIONS_KIND)]
    return hash_value(payloads) if any(payload is not None for payload in payloads) else None


def packet_files(store, task_id):
    stored = read_record(store.db, RECORDS_KIND, task_id)["payload"]
    if not stored:
        return [], []
    tasks = TaskService(store)
    task = tasks.snapshot(task_id)
    current = {_binding(task, spec) for spec in _recorded_specs(tasks.execution_plan(task_id)["checks"])}
    records = {key: entry for key, entry in stored.items() if entry.get("spec_sha256") in current}
    if not records:
        return [], []
    dispositions = read_record(store.db, DISPOSITIONS_KIND, task_id)["payload"] or {}
    view = {"note": JUDGING_NOTE, "records": records,
            "heads": read_record(store.db, HEADS_KIND, task_id)["payload"] or {},
            "owner_accepted_blocked": {key: decision for key, decision in dispositions.items()
                                       if key in records and decision["record_sha256"] == records[key]["record_sha256"]}}
    content = encode(view)
    files = [{"path": "_ase_context/recorded_evidence.json", "content": content,
              "sha256": hashlib.sha256(content.encode()).hexdigest()}]
    missing = []
    folder = (store.root / "tasks" / task_id / "evidence").resolve()
    for key, entry in sorted(records.items()):
        try:
            if not Path(entry["log"]).resolve().is_relative_to(folder):
                raise ValueError("Recorded log is outside this task's evidence folder")
            raw = state_io(Path(entry["log"])).read_bytes()
            if hashlib.sha256(raw).hexdigest() != entry["log_sha256"]:
                raise ValueError("Recorded log differs from its hash")
        except (OSError, ValueError, KeyError):
            missing.append("Recorded evidence log unavailable: " + key)
            continue
        log = raw.decode("utf-8", errors="replace")
        files.append({"path": "_ase_context/recorded_logs/" + key.replace("/", "__") + ".txt", "content": log,
                      "sha256": hashlib.sha256(log.encode()).hexdigest()})
    return files, missing


def _children(store, task_id):
    for row in store.db.execute("SELECT key,payload FROM runtime_records WHERE kind='task'"):
        child = json.loads(row[1])
        if child and child["contract"].get("parent_task_id") == task_id:
            yield row[0], child


def child_items(store, task):
    required = {stage.get("required_child_task_id") for stage in task["contract"]["stages"]}
    return [{"kind": "child", "id": key, "status": child["state"], "problem": "child task is " + child["state"]
             + (", but a stage requires it: revise the contract without this `required_child_task_id`"
                if child["state"] == "CANCELLED" else "")}
            for key, child in _children(store, task["task_id"])
            if child["state"] not in TERMINAL_STATES or (child["state"] == "CANCELLED" and key in required)]


def dropped_subtasks(store, task_id):
    return [line for key, child in _children(store, task_id)
            for line in (["Subtask dropped, not done: " + key] if child["state"] == "CANCELLED" else []) + dropped_subtasks(store, key)]


def handed_over(store, task_id, contract):
    findings, doubts = [], []
    for stage in contract["stages"]:
        saved = read_record(store.db, "gate", task_id + ":" + stage["id"])["payload"] or {}
        doubts += ["Stage " + stage["id"] + ": " + row for row in saved.get("review_doubts", [])]
    for key, child in _children(store, task_id):
        if child["state"] not in TERMINAL_STATES:
            continue
        saved = read_record(store.db, "gate", key)["payload"] if child["state"] == "COMPLETED" else None
        below, open_points = ((saved.get("owner_findings", []), saved.get("review_doubts", [])) if saved
                              else handed_over(store, key, child["contract"]))
        findings += [{**row, "message": "Subtask " + key + ": " + row["message"]} for row in below]
        doubts += ["Subtask " + key + ": " + row for row in open_points]
    return findings, doubts


def _helper_items(store, task_id):
    from .delegations import DelegationRegistry
    objected, others = [], []
    for row in DelegationRegistry(store).relevant(task_id):
        if row["state"] in {"ACCEPTED", "CANCELLED"}:
            continue
        result = row.get("result_summary")
        answer = (", answered " + result["status"] + ": " + result["summary"][:300]) if result else ""
        (objected if result and result["status"] != "COMPLETE" else others).append(
            {"kind": "helper", "id": row["id"], "status": row["state"], "problem": row["state"] + answer})
    items = objected + others
    if len(items) > HELPER_LIMIT:
        items[HELPER_LIMIT:] = [{"kind": "helper", "id": "others", "status": "OPEN", "problem": str(len(items) - HELPER_LIMIT)
                                 + " more, `ase delegation list " + task_id + "`"}]
    return items


def _open_root_tasks(store, *, approved):
    known = {row[0] for row in store.db.execute("SELECT DISTINCT task_id FROM runtime_events WHERE kind='approval'")}
    rows = store.db.execute("SELECT key,payload FROM runtime_records WHERE kind='task' ORDER BY updated DESC")
    tasks = [(key, json.loads(payload)) for key, payload in rows if (key in known) == approved]
    return [(key, task["state"]) for key, task in tasks
            if task and task["state"] not in TERMINAL_STATES and not task["contract"].get("parent_task_id")]


def active_task_ids(store):
    return [key for key, _ in _open_root_tasks(store, approved=True)]


def waiting_plans(store):
    return [key for key, state in _open_root_tasks(store, approved=False) if state == "AWAITING_APPROVAL"]


def _of_session(store, task_id, session):
    if read_record(store.db, "work_session", task_id + ":" + session)["payload"]:
        return True
    cited = [source.get("locator") for source in read_record(store.db, "task", task_id)["payload"]["contract"].get("sources", [])
             if isinstance(source, dict) and source.get("id") == "REQUEST"]
    cited += [json.loads(row[0]).get("user_message_ref") for row in store.db.execute(
        "SELECT payload FROM runtime_events WHERE kind='approval' AND task_id=?", (task_id,))]
    prompts = [read_record(store.db, PROMPT_KIND, str(ref).strip().partition(" ")[0].removeprefix(PREFIX))["payload"] for ref in cited]
    return any(prompt and prompt["session_id"] == session for prompt in prompts)


def _gate_item(task_id, status, reasons):
    problem = "; ".join(reasons[:GATE_REASON_LIMIT]) or "the gate is " + status
    if len(reasons) > GATE_REASON_LIMIT:
        problem += "; and " + str(len(reasons) - GATE_REASON_LIMIT) + " more (`ase task gate " + task_id + "`)"
    return {"kind": "gate", "id": task_id, "status": status, "problem": problem}


def open_items(store, task_id, *, run_gate=True):
    tasks = TaskService(store)
    task = tasks.snapshot(task_id)
    if task["legacy_v1"]:
        raise ValueError("Legacy task has no v2 obligations; revise it to a v2 contract")
    if task["state"] == "CANCELLED":
        return {"task_id": task_id, "state": task["state"], "items": [], "accepted_blocked": []}
    plan = tasks.execution_plan(task_id)
    specs = _recorded_specs(plan["checks"])
    evaluation = _evaluate_recorded(store, task, specs)
    remote = sorted({spec["repository"] for spec in specs if not is_local(store, spec["repository"])})
    all_remote = bool(elsewhere(store, task["contract"], plan["checks"]))
    items = list(evaluation["items"])
    approval = _approved(store, task)
    report = {"task_id": task_id, "state": task["state"],
              "approval_provenance": approval.get("provenance") if approval else None}
    if approval is None and not task["contract"].get("parent_task_id"):
        items.append({"kind": "approval", "id": task_id, "status": "MISSING",
                      "problem": "the owner has not approved the current proposal"})
    if run_gate and not remote:
        items.extend(_step_items(store, task))
        from .gates import GateService
        gate = GateService(store).gate(task_id)
        report["gate_status"] = gate["status"]
        if gate["status"] != "APPROVED":
            items.append(_gate_item(task_id, gate["status"],
                                    [reason for reason in gate["reasons"] if ITEM_PREFIX not in reason]))
    else:
        items.extend(_checked_items(store, task, plan, fresh=run_gate))
        items.extend(_step_items(store, task))
        if all_remote and task["state"] not in TERMINAL_STATES:
            from .remote_report import report_items
            items.extend(report_items(store, task_id, remote))
        items.extend(child_items(store, task))
        if not (run_gate and all_remote):
            items.extend(_helper_items(store, task_id))
        stored = read_record(store.db, "gate", task_id)["payload"]
        report["last_gate_status"] = stored.get("status") if stored else None
        if all_remote:
            report["note"] = "The code is on another machine (" + ", ".join(remote) + "): the gate answers RECORDED at best."
            if run_gate:
                from .gates import GateService
                gate = GateService(store).gate(task_id)
                report["gate_status"] = gate["status"]
                evaluation["accepted"] = gate["accepted_blocked"]
                listed = {describe(item) for item in items}
                reasons = [reason for reason in gate["reasons"] if reason not in listed]
                if reasons:
                    items.append(_gate_item(task_id, gate["status"], reasons))
        elif remote:
            report["note"] = ("Part of the evidence is in repositories elsewhere (" + ", ".join(remote) + "), so this list "
                              "leaves the gate out. `ase task gate " + task_id + "` decides and still needs its independent "
                              "sessions.")
    report.update(items=items, accepted_blocked=evaluation["accepted"])
    return report


def describe(item):
    if item["kind"] == "step":
        return ("plan step " + item["id"] + " " + item["status"] + ": " + item["text"]
                + (" (" + item["note"] + ")" if item.get("note") else ""))
    line = item["kind"] + " " + item["id"] + ": " + item["problem"]
    return line + ("; expected: " + item["expected"] if item.get("expected") else "")


def _checked(store, task_id, run_gate):
    try:
        return open_items(store, task_id, run_gate=run_gate)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        return {"task_id": task_id, "state": TaskService(store).snapshot(task_id)["state"], "accepted_blocked": [],
                "items": [{"kind": "task", "id": task_id, "status": "UNCHECKED", "problem": "could not be checked ("
                           + redact(error) + "); remove the cause, then run `ase task open-items " + task_id + "` again"}]}


def _line(store, tasks, waiting):
    touched = lambda task: store.db.execute("SELECT MAX(updated) FROM runtime_records WHERE kind NOT IN ('gate', 'workspace_shown') AND (key=? OR key GLOB ?)",
                                            (task["task_id"], task["task_id"] + ":*")).fetchone()[0] or ""
    first, *rest = sorted((task for task in tasks if task["items"]), key=touched, reverse=True)
    said = " ".join(describe(first["items"][0]).split())
    return ("Task " + first["task_id"] + " (" + first["state"] + ") is not done, " + str(len(first["items"])) + " open: "
            + said[:LINE_ITEM_CHARACTERS] + ("…" if len(said) > LINE_ITEM_CHARACTERS else "") + " (all: `ase task open-items " + first["task_id"] + "`)"
            + ("; also open in this chat: " + ", ".join(task["task_id"] for task in rest) if rest else "")
            + ("; plan not approved: " + ", ".join(waiting) if waiting else ""))


def report(store, task_id=None, *, run_gate=True, session=None):
    ids = [task_id] if task_id else active_task_ids(store)
    waiting = [] if task_id else waiting_plans(store)
    others = [key for key in ids + waiting if not _of_session(store, key, session)] if session else []
    ids, waiting = ([key for key in keys if key not in others] for keys in (ids, waiting))
    tasks = [_checked(store, item, run_gate) for item in ids]
    summary = []
    for task in tasks:
        if task["items"]:
            summary.append("Task " + task["task_id"] + " (" + task["state"] + ") is not done:")
            summary.extend("- " + describe(item) for item in task["items"])
        else:
            summary.append("Task " + task["task_id"] + " (" + task["state"] + "): no open items")
        summary.extend("- BLOCKED " + row["id"] + " accepted by the owner (" + row["owner"] + "): " + row["observed"]
                       for row in task["accepted_blocked"])
        if task.get("note"):
            summary.append("- note: " + task["note"])
        elif "last_gate_status" in task:
            summary.append("- last gate run: " + (task["last_gate_status"] or "none") + "; `ase task open-items "
                           + task["task_id"] + "` without --no-gate runs the gate")
    if waiting:
        summary.append("The owner has not approved the plan of " + ", ".join(waiting[:WAITING_LIMIT])
                       + (" and " + str(len(waiting) - WAITING_LIMIT) + " more" if len(waiting) > WAITING_LIMIT else "")
                       + ": no work on it starts before that (`ase task status TASK_ID`)")
    return {"status": "NOT_READY" if any(task["items"] for task in tasks) else "READY", "tasks": tasks,
            "summary": summary, **({"line": _line(store, tasks, waiting)} if any(task["items"] for task in tasks) else {}),
            **({"waiting": waiting} if waiting else {}),
            **({"others": "Open tasks that are not of this session: " + workspace_state.listed(others)
                + " (`ase task open-items` lists every open task)"} if others else {})}
