"""Canonical SQLite task handoffs, never authority."""
import json
import re
from pathlib import Path

from .core import redact
from .inspection import safe_git, safe_snapshot
from .store import now


def _text(value, name, required=True):
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > 20000:
        raise ValueError(name + " must be a nonempty bounded string")
    if redact(value) != value:
        raise ValueError(name + " must not contain credentials")
    return value


def _strings(value, name):
    if not isinstance(value, list) or len(value) > 1000:
        raise ValueError(name + " must be a bounded string list")
    return [_text(item, name) for item in value]


def _observation(repo):
    if not (Path(repo) / ".git").exists():
        return {"repository": str(Path(repo).resolve()), "branch": None, "commit": None,
                "fingerprint": None, "worktree": None, "kind": "filesystem",
                "limitation": "Root identity only; v2 scoped source observations establish content drift"}
    observed = safe_snapshot(repo)
    # rev-parse prints literal HEAD for an unborn branch even on failure.
    if not re.fullmatch(r"[a-fA-F0-9]{40,64}", observed["commit"] or ""):
        observed["commit"] = None
    observed.pop("files")
    observed["repository"] = str(repo)
    observed["worktree"] = safe_git(repo, "status", "--porcelain=v1")
    return observed


def _drift(previous, current):
    return [key for key in ("repository", "branch", "commit", "fingerprint", "worktree")
            if previous and previous.get(key) != current.get(key)]


class Continuity:
    def __init__(self, store):
        self.store = store

    def snapshot(self, task_id):
        self.store.task(task_id)
        row = self.store.db.execute("SELECT * FROM checkpoints WHERE task_id=? ORDER BY revision DESC LIMIT 1", (task_id,)).fetchone()
        if row is None:
            return {"task_id": task_id, "revision": 0, "payload": None, "observation": None}
        result = dict(row)
        for key in ("payload", "observation"):
            result[key] = json.loads(result[key])
        return result

    def checkpoint(self, task_id, expected_revision, payload):
        self.store.task(task_id)
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a nonnegative integer")
        allowed = {"stage", "summary", "next_action", "blockers", "source_refs", "task_url", "changed_paths", "tests", "decisions", "remaining"}
        if not isinstance(payload, dict) or set(payload) - allowed:
            raise ValueError("Unknown checkpoint fields")
        for key in ("stage", "summary", "next_action"):
            _text(payload.get(key), key)
        for key in ("blockers", "source_refs", "changed_paths", "tests", "decisions", "remaining"):
            if key in payload:
                _strings(payload[key], key)
        if "task_url" in payload:
            _text(payload["task_url"], "task_url")
        observation = _observation(self.store.repo)
        db = self.store.db
        db.execute("BEGIN IMMEDIATE")
        try:
            if self.snapshot(task_id)["revision"] != expected_revision:
                raise ValueError("Stale checkpoint revision; reload and reconcile before saving")
            if "task_url" in payload:
                old = db.execute("SELECT locator FROM task_identities WHERE task_id=?", (task_id,)).fetchone()
                if old and old[0] != payload["task_url"]:
                    raise ValueError("Task identity cannot change within a logical task")
                db.execute("INSERT OR IGNORE INTO task_identities VALUES(?,?)", (task_id, payload["task_url"]))
                bound = db.execute("SELECT task_id FROM task_identities WHERE locator=?", (payload["task_url"],)).fetchone()
                if not bound or bound[0] != task_id:
                    raise ValueError("Task identity already belongs to another task")
            db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,?)", (task_id, expected_revision + 1,
                       json.dumps(payload, ensure_ascii=False), json.dumps(observation), now()))
            db.commit()
        except BaseException:
            db.rollback()
            raise
        return self.snapshot(task_id)

    def restore(self, task_id):
        from .delegations import DelegationRegistry
        checkpoint = self.snapshot(task_id)
        current = _observation(self.store.repo)
        previous = checkpoint["observation"]
        drift = _drift(previous, current)
        identity = self.store.db.execute("SELECT locator FROM task_identities WHERE task_id=?", (task_id,)).fetchone()
        return {"task_id": task_id, "task": self.store.task(task_id), "task_url": identity[0] if identity else None,
                "decisions": [dict(r) for r in self.store.db.execute("SELECT * FROM decisions WHERE task_id=? ORDER BY id DESC LIMIT 20", (task_id,))],
                "sessions": [dict(r) for r in self.store.db.execute("SELECT * FROM sessions WHERE task_id=? ORDER BY id DESC LIMIT 10", (task_id,))],
                "checkpoint": checkpoint, "current": current, "drift": drift,
                "delegations": DelegationRegistry(self.store).snapshot(task_id),
                "authority": "Observations only; no execution or publication authorization"}

    def brief(self, task_id):
        from .obligations import describe, report
        from .repositories import repository_path, task_repository
        from .tasks import TaskService, approval_words, owner_notes
        tasks = TaskService(self.store)
        task = tasks.snapshot(task_id)
        if task["legacy_v1"]:
            return self.restore(task_id)
        checkpoint = self.snapshot(task_id)
        current, previous = _observation(self.store.repo), checkpoint["observation"]
        contract, proposal = task["contract"], task.get("proposal") or {}
        try:
            nested = task_repository(self.store.repo, contract)["path"]
            source = _observation(repository_path(self.store.repo, nested)) if nested else current
        except (OSError, ValueError) as error:
            source = {"repository": None, "branch": None, "commit": None, "worktree": "unknown: " + str(error)}
        no_git = ["unknown: no Git root in this folder"]
        changed = no_git if "limitation" in source else source["worktree"].splitlines()
        intent = contract.get("intent") or {}
        listed = report(self.store, task_id, run_gate=False)
        items = [describe(item) for item in listed["tasks"][0]["items"]]
        return {"task_id": task_id, "state": task["state"], "parent_task_id": contract.get("parent_task_id"),
                "checkpoint": {key: checkpoint[key] for key in ("revision", "payload")},
                "next_command": tasks.readiness(task_id, include_progress=True).get("next_action"),
                "request": contract["request"], "scope": contract["scope"].get("resources", []),
                "requirements": [row["id"] + ": " + row["text"] for row in intent.get("requirements", [])],
                "acceptance": [row["id"] + ": " + row["expected"] for row in contract["acceptance"]],
                "answers": [row["id"] + ": " + str(row["resolution"]) for row in contract.get("unknowns", []) if row.get("resolution")],
                "decisions": [row["decision"] + " (" + row["rationale"] + ")" for row in self.store.db.execute(
                    "SELECT decision,rationale FROM decisions WHERE task_id=? ORDER BY id DESC LIMIT 20", (task_id,))],
                "plan": {key: value for key, value in proposal.items() if value and key not in {"task_id", "stage_ids"}},
                "approved_stage_ids": task["approved_stage_ids"], "owner_replies": approval_words(self.store, task),
                "open_items": items,
                "open_items_notes": [line for line in listed["summary"][1:] if line.removeprefix("- ") not in items],
                "tell_owner_in_plan": owner_notes(contract),
                "changed_since_checkpoint": (["unknown: checkpoints do not cover this nested repository"] if source is not current
                                             else no_git if "limitation" in current else _drift(previous, current)),
                "repository": source["repository"], "branch": source["branch"], "commit": source["commit"],
                "uncommitted": changed[:20] + (["and " + str(len(changed) - 20) + " more: `git status`"] if len(changed) > 20 else []),
                "more": "`ase restore " + task_id + " --full` adds the whole contract, sessions and helper records",
                "authority": "Observations only; no execution or publication authorization"}

