import json
from pathlib import Path
import re

from .project_local import _plain_git, find_local_config

SCRIPTS = {"pretooluse_guard.py": "command guard", "prompt_capture.py": "prompt capture",
           "stop_guard.py": "completion guard", "task_status.py": "task status", "second_look.py": "second look"}
ENTRIES = {"claude": {"pretooluse_guard.py": 2, "prompt_capture.py": 1, "stop_guard.py": 1, "task_status.py": 2, "second_look.py": 4},
           "codex": {"pretooluse_guard.py": 1, "prompt_capture.py": 1, "stop_guard.py": 1, "task_status.py": 2},
           "copilot": {"pretooluse_guard.py": 1, "prompt_capture.py": 1}}
LOCAL = {"claude": ".claude/settings.local.json", "codex": ".codex/hooks.json", "copilot": ".github/copilot/settings.local.json"}
CODEX_TRUST = ("Codex runs these hooks only in a project the user trusts and only after the user has reviewed them, "
               "again after an entry changed: /hooks in the CLI, Settings > Hooks in the app; until then it skips them")
SHARED = {"claude": ".claude/settings.json"}
TOKEN = re.compile(r'"([^"]*)"|(\S+)')
OWN_SCRIPT = re.compile(r"[\\/]templates[\\/]hooks[\\/]([^\\/]+)$")


def framework_script(path):
    match = OWN_SCRIPT.search(str(path))
    return match[1] if match and match[1] in SCRIPTS else None


def parts(command):
    return [quoted or plain for quoted, plain in TOKEN.findall(str(command).removeprefix("& "))]


def command_script(command):
    return next(filter(None, map(framework_script, parts(command)[1:])), None)


def _list(value):
    return value if isinstance(value, list) else []


def _programs(path):
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    entries = [entry for group in hooks.values() for entry in _list(group)
               if isinstance(entry, dict)] if isinstance(hooks, dict) else []
    rows = [parts(hook.get("command", "")) for entry in entries for hook in _list(entry.get("hooks")) if isinstance(hook, dict)]
    rows += [[str(entry["exec"]), *map(str, _list(entry.get("args")))] for entry in entries if entry.get("exec")]
    found = [(row[0], next(filter(framework_script, row[1:]), None)) for row in rows if row]
    return [row for row in found if row[1]]


def installed(folder):
    found = {}
    for agent in LOCAL:
        rows = [row for path in _places(folder, agent) for row in _programs(path)]
        if rows:
            found[agent] = rows
    return found


def _git_folders(folder):
    lines = (_plain_git(folder, "rev-parse", "--git-dir", "--git-common-dir", "--show-prefix") or "").splitlines()
    return [*((Path(folder) / line).resolve() for line in lines[:2]), *lines[2:]] or [None, None]


def codex_main_checkout(folder):
    own, common, *inside = _git_folders(folder)
    return common.parent.joinpath(*inside) if own != common and _git_folders(common.parent)[1] == common else None


def _places(folder, agent):
    folder = Path(folder)
    checkout = codex_main_checkout(folder) if agent == "codex" and (folder / ".codex").is_dir() and not (folder / ".git").is_dir() else None
    return [(checkout or folder) / LOCAL[agent], *([folder / SHARED[agent]] if agent in SHARED else [])]


def personal(folder):
    team = _plain_git(folder, "ls-files", "--", LOCAL["codex"])
    return {agent: name for agent, name in LOCAL.items() if agent != "codex" or not team}


def local_files(folder):
    return [name for name in personal(folder).values() if _programs(Path(folder) / name)]


def nested_only(folder):
    folder = Path(folder)
    try:
        children = sorted(child for child in folder.iterdir() if child.is_dir() and not child.name.startswith("."))
    except OSError:
        return []
    return [child for child in children if installed(child)]


def workspace_above(folder):
    folder = Path(folder).resolve()
    return next((parent for parent in folder.parents if (parent / ".devframework/config.toml").is_file()), None)


def session_project(repo):
    try:
        config = find_local_config()
    except ValueError:
        config = None
    return str(config["root"]) if config else repo


def missing_programs(folder, files=None):
    paths = [_places(folder, agent)[0] if agent == "codex" else Path(folder) / name for agent, name in (files or personal(folder)).items()]
    return sorted({path for file in paths for row in _programs(file) for path in row
                   if Path(path).is_absolute() and not Path(path).is_file()})


def report(folder, prompts=None):
    found = installed(folder)
    lines = []
    for agent in found:
        places = _places(folder, agent)
        files = [[framework_script(script) for _, script in _programs(path)] for path in places]
        source = "" if places[0].is_relative_to(folder) else " (from the main checkout, " + str(places[0]) + ")"
        present = {name: max(names.count(name) for names in files) for name in SCRIPTS}
        absent = [SCRIPTS[name] + (" in " + str(count - present[name]) + " of " + str(count) + " places" if present[name] else "")
                  for name, count in ENTRIES[agent].items() if present[name] < count]
        lines.append(agent + source + ": " + ", ".join(label for name, label in SCRIPTS.items() if present[name])
                     + ("; not installed: " + ", ".join(absent) if absent else ""))
    if not found:
        nested = [child.name for child in nested_only(folder)]
        lines = ["none in this folder" + (", only in " + ", ".join(nested) + ": they do not run in a session opened here"
                                          if nested else " (they are optional)")]
    elif any(framework_script(script) == "prompt_capture.py" for rows in found.values() for _, script in rows):
        lines.append("last prompt captured " + prompts[0]["captured"] if prompts else
                     "no prompt captured yet: hooks load when a new bot session starts in this folder")
    if "codex" in found:
        lines.append(CODEX_TRUST)
    absent = missing_programs(folder, SHARED)
    if absent:
        lines.append("the team's " + SHARED["claude"] + " runs hooks that are not on this machine: " + ", ".join(absent)
                     + "; the installer never changes that file")
    return lines
