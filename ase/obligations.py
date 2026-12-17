import hashlib
import json
from pathlib import Path
import subprocess
import uuid

from .core import redact, test_counts
from .findings import _excerpt
from .framework import short
from .inspection import OBJECT_ID, SOURCE_STATUS, safe_git, source_status
from .native_paths import state_io
from .profiles import evaluate_contract_profiles, is_recorded
from .projects import _safe_state
from .prompts import resolve
from .state import append_event, encode, hash_value, read_record, text, transaction, write_record
from .store import now
from .tasks import TERMINAL_STATES, TRACKED_STEPS_FIELD, TaskService

RESULTS = ("PASS", "FAIL", "BLOCKED")
STEP_STATUSES = ("open", "done", "awaiting-owner", "dropped-by-owner")
OPEN_STEP_STATUSES = ("open", "awaiting-owner")
WORKSPACE_REPOSITORY = "."
LOG_EXCERPT_LIMIT_BYTES = 64 * 1024
GATE_REASON_LIMIT = 8
RECORDS_KIND = "recorded_evidence"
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


def _full_sha(sha):
    if not isinstance(sha, str) or not OBJECT_ID.fullmatch(sha):
        raise ValueError("--sha must be the full commit id, as `git rev-parse HEAD` prints it")
    return sha


def _is_local(store, repository):
    if repository == WORKSPACE_REPOSITORY:
        return True
    from .repositories import declared_repositories
    return repository in declared_repositories(store.repo)


def _head(store, repository, heads):
    if not _is_local(store, repository):
        entry = heads.get(repository)
        return {"sha": entry["sha"], "dirty": False} if entry else {"error": "its pushed head is not recorded; run "
                                                                            "`ase task evidence head`"}
    try:
        from .repositories import repository_path
        path = store.repo if repository == WORKSPACE_REPOSITORY else repository_path(store.repo, repository)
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


def plan_steps(task):
    steps = (task.get("proposal") or {}).get("steps") or []
    if isinstance(steps, str):
        steps = [steps]
    if not isinstance(steps, list):
        return []
    return [{"id": "S" + str(number), "text": str(step)} for number, step in enumerate(steps, 1)]


def record(store, task_id, evidence_id, *, result, sha, log, observed, clause_id=None):
    tasks = TaskService(store)
    task = tasks.snapshot(task_id)
    if task["state"] in TERMINAL_STATES:
        raise ValueError("A terminal task takes no new evidence")
    spec = _spec(tasks, task_id, evidence_id)
    clauses = [clause["id"] for clause in spec.get("clauses", [])]
    if clauses and clause_id not in clauses:
        raise ValueError("E2E evidence " + evidence_id + " is recorded per clause: --clause " + " | ".join(clauses))
    if not clauses and clause_id is not None:
        raise ValueError("Only e2e evidence has clauses: " + evidence_id)
    if result not in RESULTS:
        raise ValueError("--result must be one of " + ", ".join(RESULTS))
    _full_sha(sha)
    text(observed, "observed result", limit=4000)
    source = Path(log)
    raw = source.read_bytes() if source.stat().st_size <= LOG_EXCERPT_LIMIT_BYTES else b""
    if not raw.strip():
        raise ValueError("--log must be a nonempty log excerpt of at most " + str(LOG_EXCERPT_LIMIT_BYTES) + " bytes")
    content = redact(raw.decode("utf-8", errors="replace")).encode("utf-8")
    folder = store.root / "tasks" / task_id / "evidence"
    _safe_state(folder)
    state_io(folder).mkdir(parents=True, exist_ok=True)
    path = folder / (uuid.uuid4().hex + ".log")
    with state_io(path).open("xb") as handle:
        handle.write(content)
    entry = {"evidence_id": evidence_id, "clause_id": clause_id, "result": result, "sha": sha,
             "repository": spec["repository"], "observed": observed, "log": str(path),
             "log_sha256": hashlib.sha256(content).hexdigest(), "spec_sha256": hash_value(spec), "recorded": now()}
    entry["record_sha256"] = hash_value(entry)
    with transaction(store.db) as db:
        old = read_record(db, RECORDS_KIND, task_id)
        payload = {**(old["payload"] or {}), _key(evidence_id, clause_id): entry}
        write_record(db, RECORDS_KIND, task_id, payload, expected_revision=old["revision"])
        append_event(db, task_id + ":" + RECORDS_KIND + ":" + entry["record_sha256"], RECORDS_KIND, task_id, entry)
    return entry


def head(store, task_id, repository, sha):
    tasks = TaskService(store)
    tasks.snapshot(task_id)
    named = sorted({spec["repository"] for spec in _recorded_specs(tasks.execution_plan(task_id)["checks"])})
    if repository not in named:
        raise ValueError("No recorded evidence of this task runs in repository " + str(repository)
                         + "; its recorded evidence names: " + (", ".join(named) or "none"))
    if _is_local(store, repository):
        raise ValueError("Repository " + repository + " is on this machine; its HEAD is read from Git")
    entry = {"sha": _full_sha(sha), "recorded": now()}
    with transaction(store.db) as db:
        old = read_record(db, HEADS_KIND, task_id)
        current = (old["payload"] or {}).get(repository)
        if current and current["sha"] == sha:
            return {"repository": repository, **current}
        write_record(db, HEADS_KIND, task_id, {**(old["payload"] or {}), repository: entry},
                     expected_revision=old["revision"])
    return {"repository": repository, **entry}


def dispose(store, task_id, evidence_id, *, clause_id, user_message_ref, reason):
    text(reason, "reason", limit=4000)
    text(user_message_ref, "user_message_ref", limit=2000)
    captured = resolve(store, user_message_ref.strip())
    if captured is None:
        raise ValueError("Only the owner accepts a BLOCKED result: --user-message-ref prompt:<id> from `ase prompt list`")
    tasks = TaskService(store)
    spec = _spec(tasks, task_id, evidence_id)
    key = _key(evidence_id, clause_id)
    with transaction(store.db) as db:
        entry = (read_record(db, RECORDS_KIND, task_id)["payload"] or {}).get(key)
        if not entry or entry["result"] != "BLOCKED" or entry["spec_sha256"] != hash_value(spec):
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
            if captured["captured"] <= approval["approved_at_utc"]:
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


def _log_problem(spec, entry):
    try:
        raw = state_io(Path(entry["log"])).read_bytes()
    except (OSError, KeyError, TypeError, ValueError):
        return "BLOCKED", "its recorded log is missing"
    if hashlib.sha256(raw).hexdigest() != entry.get("log_sha256"):
        return "BLOCKED", "its recorded log was altered"
    if spec["kind"] != "test" or entry["result"] != "PASS":
        return None
    counts = test_counts(raw.decode("utf-8", errors="replace"), spec.get("parser"))
    if counts["failed"] or counts["skipped"]:
        return "FAIL", "PASS recorded, but its log shows failed or skipped tests"
    if counts["total"] <= 0:
        return "BLOCKED", "PASS recorded, but its log shows no executed test count"
    return None


def _evaluate_recorded(store, task_id, specs):
    records = read_record(store.db, RECORDS_KIND, task_id)["payload"] or {}
    heads = read_record(store.db, HEADS_KIND, task_id)["payload"] or {}
    dispositions = read_record(store.db, DISPOSITIONS_KIND, task_id)["payload"] or {}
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
            if entry is None or entry.get("spec_sha256") != hash_value(spec):
                item.update(status="MISSING", problem="not recorded" if entry is None
                            else "recorded for an earlier version of this evidence")
            elif "error" in current:
                item.update(status=entry["result"], problem="recorded at " + short(entry["sha"])
                            + "; the current head of " + repository + " is unknown")
            elif entry["sha"] != current["sha"]:
                item.update(status="STALE", problem="recorded at " + short(entry["sha"]) + ", " + repository
                            + " is at " + short(current["sha"]))
            elif current["dirty"]:
                item.update(status="STALE", problem=repository + " has uncommitted changes that the record at "
                            + short(entry["sha"]) + " does not cover")
            elif (log_problem := _log_problem(spec, entry)) is not None:
                failed |= log_problem[0] == "FAIL"
                item.update(status=log_problem[0], problem=log_problem[1])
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


def _step_items(store, task):
    approval = _approved(store, task)
    if approval is None or not approval.get(TRACKED_STEPS_FIELD):
        return []
    stored = read_record(store.db, STEPS_KIND, task["task_id"])["payload"] or {}
    statuses = stored.get("steps", {}) if stored.get("proposal_hash") == task["proposal_hash"] else {}
    items = []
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


def gate_view(store, task, checks, stage_id):
    evaluation = _evaluate_recorded(store, task["task_id"], _recorded_specs(checks))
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
    current = {hash_value(spec) for spec in _recorded_specs(TaskService(store).execution_plan(task_id)["checks"])}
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


def active_task_ids(store):
    tasks = TaskService(store)
    ids = []
    for row in store.db.execute("SELECT key,payload FROM runtime_records WHERE kind='task' ORDER BY updated DESC"):
        value = json.loads(row[1])
        if (value and value.get("state") not in TERMINAL_STATES and not value["contract"].get("parent_task_id")
                and _approved(store, tasks.snapshot(row[0])) is not None):
            ids.append(row[0])
    return ids


def open_items(store, task_id, *, run_gate=True):
    tasks = TaskService(store)
    task = tasks.snapshot(task_id)
    if task["legacy_v1"]:
        raise ValueError("Legacy task has no v2 obligations; revise it to a v2 contract")
    plan = tasks.execution_plan(task_id)
    specs = _recorded_specs(plan["checks"])
    evaluation = _evaluate_recorded(store, task_id, specs)
    remote = sorted({spec["repository"] for spec in specs if not _is_local(store, spec["repository"])})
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
            reasons = [reason for reason in gate["reasons"] if ITEM_PREFIX not in reason]
            problem = "; ".join(reasons[:GATE_REASON_LIMIT]) or "the gate is " + gate["status"]
            if len(reasons) > GATE_REASON_LIMIT:
                problem += "; and " + str(len(reasons) - GATE_REASON_LIMIT) + " more (`ase task gate " + task_id + "`)"
            items.append({"kind": "gate", "id": task_id, "status": gate["status"], "problem": problem})
    else:
        items.extend(_checked_items(store, task, plan, fresh=run_gate))
        items.extend(_step_items(store, task))
        items.extend({"kind": "child", "id": key, "status": child["state"], "problem": "child task is " + child["state"]}
                     for key, child in _children(store, task_id) if child["state"] != "COMPLETED")
        stored = read_record(store.db, "gate", task_id)["payload"]
        report["last_gate_status"] = stored.get("status") if stored else None
        if remote:
            report["note"] = ("The full gate needs the repositories on this machine, and these are elsewhere: "
                              + ", ".join(remote) + ". Recorded evidence, the last check run and plan steps decide.")
    report.update(items=items, accepted_blocked=evaluation["accepted"])
    return report


def describe(item):
    if item["kind"] == "step":
        return ("plan step " + item["id"] + " " + item["status"] + ": " + item["text"]
                + (" (" + item["note"] + ")" if item.get("note") else ""))
    line = item["kind"] + " " + item["id"] + ": " + item["problem"]
    return line + ("; expected: " + item["expected"] if item.get("expected") else "")


def report(store, task_id=None, *, run_gate=True):
    ids = [task_id] if task_id else active_task_ids(store)
    tasks = [open_items(store, item, run_gate=run_gate) for item in ids]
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
    return {"status": "NOT_READY" if any(task["items"] for task in tasks) else "READY", "tasks": tasks,
            "summary": summary}
