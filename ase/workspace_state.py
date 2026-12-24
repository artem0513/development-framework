import hashlib
import os
from pathlib import Path
import subprocess

from .core import redact
from .framework import short
from .inspection import OBJECT_ID, SOURCE_STATUS, _run, is_bytecode_cache, safe_git, source_status, trusted_git
from .native_paths import native_path
from .project_local import is_private_path
from .repositories import _resources
from .review.comments import language
from .state import hash_value, read_record, transaction, write_record
from .store import now

WORKSPACE_REPOSITORY = "."
FILES_KIND = "workspace_files"
SHOWN_KIND = "workspace_shown"
LISTED_FILES_LIMIT = 10
UNREAD = "unread:"
SHEBANG_LIMIT = 200
GIT_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def git_top(store):
    root = Path(store.repo).resolve()
    top = next((folder for folder in (root, *root.parents) if (folder / ".git").exists()), None)
    if top in (None, root):
        return top
    try:
        trusted_git()
    except ValueError:
        return top
    try:
        return top if safe_git(top, "rev-parse", "--show-toplevel", check=False) else None
    except ValueError:
        return None
    except (OSError, subprocess.SubprocessError):
        return top


def in_git(store):
    root, top = Path(store.repo).resolve(), git_top(store)
    if top is None or top == root:
        return top is not None
    listed = root.relative_to(top).as_posix().encode("utf-8") + b"/\0"
    try:
        return not _run(top, ["check-ignore", "-z", "--no-index", "--stdin"], False, listed)
    except GIT_ERRORS:
        return True


def _content(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def files(folder, prefix=""):
    found = {}
    listed = _run(folder, ["ls-files", "--cached", "--others", "--exclude-standard", "-z"])
    for raw in sorted(set(listed.split(b"\0")) - {b""}):
        name = raw.decode("utf-8", "backslashreplace")
        shown = prefix + name
        if name.rstrip("/") == ".":
            found[prefix or name] = UNREAD + "repository"
            continue
        if is_bytecode_cache(name) or is_private_path(shown):
            continue
        try:
            path = native_path(folder / os.fsdecode(raw))
            if path.is_symlink():
                target = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
                found[shown] = "link:" + target + ":" + _content(path) if path.is_file() else UNREAD + target
            elif (path / ".git").exists():
                found.update(files(folder / os.fsdecode(raw), shown.rstrip("/") + "/"))
            else:
                found[shown] = _content(path)
        except FileNotFoundError:
            continue
        except GIT_ERRORS as error:
            found[shown] = UNREAD + type(error).__name__
    return found


def _kept(store, task_id):
    return read_record(store.db, FILES_KIND, task_id)["payload"] or {"files": None, "accepted": []}


def _keep(store, task_id, value):
    with transaction(store.db) as db:
        write_record(db, FILES_KIND, task_id, value, expected_revision=read_record(db, FILES_KIND, task_id)["revision"])


def remember(store, task_id):
    if in_git(store):
        _keep(store, task_id, {"files": files(Path(store.repo).resolve()), "accepted": []})


def accepted(store, task_id):
    return _kept(store, task_id)["accepted"]


def compared(store, task_id, folder):
    root = Path(store.repo).resolve()
    known = _kept(store, task_id)["files"] or {}
    return folder.is_relative_to(root) and any(
        path.startswith(folder.relative_to(root).as_posix() + "/") for path in known)


def _covers(store, contract):
    root, scopes = Path(store.repo).resolve(), []
    for resource in _resources(contract):
        written = Path(os.path.normpath(root / resource))
        try:
            folders = (written, written.resolve())
        except (OSError, RuntimeError):
            folders = (written,)
        scopes += [folder.relative_to(root) for folder in folders if folder.is_relative_to(root)]

    def covers(path):
        try:
            with native_path(root / path).open(encoding="utf-8", errors="replace") as stream:
                start = stream.readline(SHEBANG_LIMIT)
        except (OSError, ValueError):
            start = ""
        return language(path, start) is not None or any(Path(path).is_relative_to(scope) for scope in scopes)
    return covers


def listed(paths):
    more = len(paths) - LISTED_FILES_LIMIT
    return ", ".join(paths[:LISTED_FILES_LIMIT]) + (" and " + str(more) + " more" if more > 0 else "")


def compare(store, task):
    root, kept = Path(store.repo).resolve(), _kept(store, task["task_id"])
    if not in_git(store):
        if kept["files"] is None:
            return {"problem": None, "unread": []}
        return {"problem": "Git does not read this workspace any more, so changes made here since the approval are not known",
                "unread": [], "sha256": hash_value({"git": False}), "files": None}
    known, covers = kept["files"], _covers(store, task["contract"])
    try:
        current = files(root)
        if known is None:
            entries = [entry for entry in source_status(safe_git(root, "status", *SOURCE_STATUS)).split("\0") if entry]
            head = OBJECT_ID.fullmatch(safe_git(root, "rev-parse", "HEAD", check=False))
    except GIT_ERRORS as error:
        return {"problem": "Git could not read this workspace, so changes made here are not known: " + redact(error)[:300],
                "unread": []}
    unread = [path for path, value in current.items() if value.startswith(UNREAD)]
    paths = [path for path in sorted({*(known or {}), *current}) if (known or {}).get(path) != current.get(path) and covers(path)]
    if known is None:
        problem = ("the state of this workspace at the first approval is not recorded, so changes made here since then are not "
                   "known. Git shows " + ("commit " + short(head[0]) if head else "no commit") + " and "
                   + ("not committed: " + listed([entry.strip().split(" ", 1)[-1].strip() for entry in entries])
                      if entries else "nothing uncommitted"))
    elif paths:
        problem = ("files changed in this workspace since " + ("the owner last accepted it" if kept["accepted"] else "the approval")
                   + " (" + listed(paths) + "). If this is code of the task, it needs evidence that runs here (repository \""
                   + WORKSPACE_REPOSITORY + "\")")
    else:
        return {"problem": None, "unread": unread}
    return {"problem": problem, "unread": unread, "sha256": hash_value({"known": known is not None, "files": {p: current.get(p) for p in paths}}),
            "files": current if known is None else {**{path: value for path, value in known.items() if path not in paths},
                                                    **{path: current[path] for path in paths if path in current}}}


def show(store, task_id, sha256):
    with transaction(store.db) as db:
        old = read_record(db, SHOWN_KIND, task_id)
        if (old["payload"] or {}).get("sha256") != sha256:
            write_record(db, SHOWN_KIND, task_id, {"sha256": sha256, "shown": now()}, expected_revision=old["revision"])


def accept(store, task, captured, user_message_ref, reason):
    task_id = task["task_id"]
    state = compare(store, task)
    if state["problem"] is None:
        raise ValueError("No change in this workspace waits for the owner's decision")
    if "sha256" not in state:
        raise ValueError(state["problem"])
    shown = read_record(store.db, SHOWN_KIND, task_id)["payload"] or {}
    if shown.get("sha256") != state["sha256"]:
        raise ValueError("The gate has not shown this state: " + state["problem"] + ". Run `ase task gate " + task_id
                         + "` and show the owner what it says about this workspace first; a file that a program keeps "
                         "rewriting belongs in .gitignore, and out of the index (`git rm --cached`) if Git tracks it")
    if captured["captured"] <= shown["shown"]:
        raise ValueError("The cited owner prompt predates what the gate showed about this workspace; cite the owner decision "
                         "made after it")
    decision = {"id": WORKSPACE_REPOSITORY, "observed": state["problem"], "owner": user_message_ref, "reason": reason,
                "recorded": now()}
    _keep(store, task_id, {"files": state["files"], "accepted": [*accepted(store, task_id), decision]})
    return decision
