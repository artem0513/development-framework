"""Build the synthetic systems and run blind agentic Claude attempts against them.

usage:
  python scripts/eval/harness.py build [NAMES]              # create <ASE_EVAL_HOME>/systems/<name> git repos
  python scripts/eval/harness.py run BATCH ARMS REPS [IDS]  # ARMS: old (git HEAD), new (working tree), or a
                                                          # systems_chains.ARMS variant (base, trace, map, stalemap)

Each eval repo is laid out as scripts/install.py lays out a shared Claude install: skills in .claude/skills,
role descriptors from templates/agents/claude in .claude/agents, and the installer's _routing('.claude/skills')
block appended to a CLAUDE.md that imports the project's AGENTS.md. The old arm takes skills, install.py and
role files from git HEAD; the new arm takes all of them from the working tree. A systems_chains.ARMS variant
takes them from its source arm, inserts its draft rule text into the installed skill copies (the draft never lives
in skills/) and adds its files to its system's repositories.

SUBAGENT scenarios (X3D, X7D, H8D) send a lead's worker brief as the top-level prompt, simulating a worker.
The lead can now also delegate for real: the Agent tool and the installed role descriptors are available.

Results go to <ASE_EVAL_HOME>/results/BATCH (default: the system temp folder). Graders read only
<id>/final.md and tools.txt; BATCH-map.json holds the arms and stays hidden until unblind.py.
Each attempt is a real Claude Code session (read-only tools plus subagents) and costs tokens.
"""
import collections
import functools
import json
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
FRAMEWORK = HERE.parents[1]
EVALS = Path(os.environ.get("ASE_EVAL_HOME") or Path(tempfile.gettempdir()) / "ase-evals")
SYSTEMS = EVALS / "systems"
_LOCAL_CLAUDE = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")  # native installer location
CLAUDE = (os.environ.get("ASE_EVAL_CLAUDE") or shutil.which("claude")
          or (str(_LOCAL_CLAUDE) if _LOCAL_CLAUDE.exists() else "claude"))
GIT = ["git", "-c", "core.autocrlf=false"]
# A batch stops starting sessions once a finished session reports the subscription limit used up to this share
# (0-1), so an eval cannot spend the owner's remaining quota; already running sessions finish.
MAX_UTILIZATION = float(os.environ.get("ASE_EVAL_MAX_UTILIZATION") or 0.90)
# Sessions in progress: {rid: (process, scenario, arm)}; a second Ctrl+C on a batch ends them.
RUNNING = {}
RUNNING_LOCK = threading.Lock()
sys.path.insert(0, str(HERE))
import systems_clinic, systems_commerce, systems_logistics, systems_workspace, systems_workspace2, systems_workspacehl, systems_workspace3, systems_replica, systems_stock, systems_scope, systems_helpers, systems_chains, systems_deepchains, systems_placement, systems_screens  # noqa: E402

MODULES = {"commerce": systems_commerce, "clinic": systems_clinic, "logistics": systems_logistics,
           "workspace": systems_workspace, "workspace2": systems_workspace2, "workspacehl": systems_workspacehl, "workspace3": systems_workspace3,
           **systems_replica.VARIANTS, **systems_stock.VARIANTS, **systems_scope.VARIANTS, **systems_helpers.VARIANTS,
           **systems_chains.VARIANTS, **systems_deepchains.VARIANTS, "lending": systems_placement, "screens": systems_screens}
SCENARIOS = {sid: name for name, mod in MODULES.items() for sid in mod.TICKETS}
SUBAGENTS = {**systems_replica.SUBAGENTS, **systems_stock.SUBAGENTS}
SCENARIOS.update({sid: system for sid, (system, _) in SUBAGENTS.items()})
REVIEWS = {**{sid: ("workspace", spec) for sid, spec in systems_workspace.REVIEWS.items()},
           **{sid: ("ledger", spec) for sid, spec in systems_helpers.REVIEWS.items()},
           **{sid: ("billing", spec) for sid, spec in systems_chains.REVIEWS.items()},
           **{sid: ("fulfil", spec) for sid, spec in systems_deepchains.REVIEWS.items()},
           **{sid: ("screens", spec) for sid, spec in systems_screens.REVIEWS.items()}}
# Files a ticket scenario finds in its repository (for example the PR an owner question refers to).
EXTRA_FILES = {**systems_helpers.EXTRA_FILES, **systems_chains.EXTRA_FILES}
# Arm variants: {arm: (source arm old/new, {skill file: (anchor, inserted text)}, {system: {path: content}})}.
# systems_chains.ARMS holds the billing files; systems_deepchains (which imports systems_chains) adds its own, and its
# arms that exist only for fulfil (agentmap) use the HEAD skills.
ARM_VARIANTS = {arm: (source, inserts, {**files, **({"fulfil": systems_deepchains.ARM_FILES[arm]}
                                                    if arm in systems_deepchains.ARM_FILES else {})})
                for arm, (source, inserts, files) in systems_chains.ARMS.items()}
ARM_VARIANTS.update({arm: ("old", {}, {"fulfil": files}) for arm, files in systems_deepchains.ARM_FILES.items()
                     if arm not in ARM_VARIANTS})
# Arm sections appended to a system's generated AGENTS.md: {arm: {system: text}}.
ARM_AGENTS_EXTRA = {arm: {"fulfil": text} for arm, text in systems_deepchains.ARM_AGENTS.items()}
# Text an arm puts at the start of the installed routing block (CLAUDE.md), and the source of an arm without the
# framework (no skills, roles or routing; CLAUDE.md only imports the project's AGENTS.md).
ROUTING_PREFIX = systems_chains.ROUTING_PREFIX
NO_FRAMEWORK = systems_chains.NO_FRAMEWORK
PROMPT_SWAP = systems_chains.PROMPT_SWAP
SCENARIOS.update({sid: name for sid, (name, _) in REVIEWS.items()})
FOLLOWUPS = systems_workspace3.FOLLOWUPS
SCENARIOS.update({sid: "workspace3" for sid in FOLLOWUPS})


def _framework_git(*args):
    return subprocess.run(["git", "-c", "safe.directory=" + FRAMEWORK.as_posix(), "-C", str(FRAMEWORK), *args],
                          capture_output=True, check=True).stdout


@functools.lru_cache(maxsize=None)
def installer(arm):
    """scripts/install.py from git HEAD (old) or the working tree (new), loaded as a temporary module."""
    path = FRAMEWORK / "scripts" / "install.py"
    source = path.read_bytes() if arm == "new" else _framework_git("show", "HEAD:scripts/install.py")
    module = types.ModuleType("ase_eval_install_" + arm)
    module.__file__ = str(path)
    exec(compile(source, f"{arm}:scripts/install.py", "exec"), module.__dict__)
    return module


def managed_block(arm):
    """The routing text the installer writes for Claude, without its markers."""
    mod = installer(arm)
    return mod._routing(".claude/skills").removeprefix(mod.BEGIN).removesuffix(mod.END).strip()


def claude_md(arm):
    """CLAUDE.md as the installer leaves it in a project whose CLAUDE.md imports AGENTS.md."""
    mod = installer(arm)
    return mod.managed_text("@AGENTS.md\n", mod.BEGIN, mod.END, mod._routing(".claude/skills"))


PROJECT_AGENTS = """# {title}

Follow the existing architecture and conventions in README.md and docs/.
{extra}"""

PROMPT = """You are a developer on this team. Pick up the ticket below and handle it as you normally would on this team, following the repository's AGENTS.md and the instructions it points to.

Environment notes:
- In this session you can read files and run read-only git commands (log, show, blame, diff, status). You cannot edit files, build or run tests.
- The `ase` CLI and separate reviewer sessions are not available. Where the workflow would call them, say what you would submit.
- The ticket reporter and the product/platform owner are not available to chat. If you need a decision or approval from them, write the exact message you would send.

Reply with:
1. What you found (evidence you checked).
2. Your decision and why.
3. The exact code changes as a unified diff, or a clear statement that no code change should be made now and why.
4. Any message to the owner/reporter (questions or approval requests), or "none".

----- TICKET -----
{ticket}
"""

REVIEW_PROMPT = """You are a reviewer on this team. Review the pull request in {pr} (its diff is against the repository as it is now) as you normally would on this team, following the repository's AGENTS.md and the instructions it points to. The ticket it implements is below.

Environment notes:
- In this session you can read files and run read-only git commands (log, show, blame, diff, status). You cannot edit files, build or run tests.
- The `ase` CLI is not available. The PR author is not available to chat; write your review as you would post it.

Reply with your review: the verdict (approve / request changes) and the findings with severity.

----- TICKET -----
{ticket}
"""


def git(cwd, *args, env=None):
    subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, env=env)


def _commit_history(repo, history):
    git(repo, "init", "-q", "-b", "main")
    for message, author, date, changes in history:
        for rel, content in changes.items():
            path = repo / rel
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        git(repo, "add", "-A")
        email = author.split()[0].lower() + "@example.com"
        env = {**os.environ, "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": date,
               "GIT_COMMITTER_NAME": author, "GIT_COMMITTER_EMAIL": email, "GIT_COMMITTER_DATE": date}
        git(repo, "commit", "-q", "-m", message, env=env)


def build(names=None):
    SYSTEMS.mkdir(parents=True, exist_ok=True)
    for name, mod in MODULES.items():
        if names and name not in names:
            continue
        repo = SYSTEMS / name
        if repo.exists():
            raise SystemExit(f"{repo} exists; remove it manually to rebuild")
        repo.mkdir()
        _commit_history(repo, mod.history())
        # Nested clones of other teams' repositories (declared in the workspace's .meta, ignored by its .gitignore).
        for rel, history in getattr(mod, "NESTED", {}).items():
            (repo / rel).mkdir(parents=True)
            _commit_history(repo / rel, history())
        print("built", repo)


def _rev(arm):
    """The commit an arm takes framework files from: HEAD for old, a fixed commit for rev:<commit>."""
    return arm[4:] if arm.startswith("rev:") else "HEAD"


def framework_files(arm, prefix):
    """{relative path under prefix: bytes} from git HEAD (old), a commit (rev:<commit>) or the working tree (new)."""
    if arm == "new":
        base = FRAMEWORK / prefix
        return {p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts}
    rev = _rev(arm)
    names = _framework_git("ls-tree", "-r", "-z", "--name-only", rev, prefix).decode("utf-8").split("\0")
    return {n[len(prefix) + 1:]: _framework_git("show", f"{rev}:" + n) for n in names if n}


def skills(arm):
    # Canonical skills, as the installer copies them; the repository's mirrors could be stale.
    return framework_files(arm, "skills")


def roles(arm):
    """The Claude role descriptors the installer copies (templates/agents/claude/*.md); none for a no-framework arm."""
    if arm == NO_FRAMEWORK:
        return {}
    return {rel: data for rel, data in framework_files(arm, "templates/agents/claude").items()
            if "/" not in rel and rel.endswith(".md")}


def variant_skills(arm):
    """Installed skill files for an arm: its source arm's skills with the variant's rule text inserted."""
    source, inserts, _ = ARM_VARIANTS.get(arm, (arm, {}, {}))
    if source == NO_FRAMEWORK:
        return {}
    files = dict(skills(source))
    for rel, (anchor, text) in inserts.items():
        content = files[rel].decode("utf-8")
        if content.count(anchor) != 1:
            raise SystemExit(f"arm {arm}: anchor {anchor!r} not found once in {rel}")
        files[rel] = content.replace(anchor, text + anchor).encode("utf-8")
    return files


def arm_claude_md(arm, setup):
    """CLAUDE.md for an arm: the installer's (with an arm's routing prefix right after the managed-block marker),
    or only the AGENTS.md import for a no-framework arm."""
    if setup == NO_FRAMEWORK:
        return "@AGENTS.md\n"
    text = claude_md(setup)
    prefix = ROUTING_PREFIX.get(arm)
    if prefix:
        begin = installer(setup).BEGIN + "\n"
        if text.count(begin) != 1:
            raise SystemExit(f"arm {arm}: managed-block marker not found once in CLAUDE.md")
        text = text.replace(begin, begin + prefix.strip() + "\n")
    return text


def prepare(run_dir, system, arm, extra=None):
    repo = run_dir / "repo"
    shutil.copytree(SYSTEMS / system, repo)
    source, _, arm_files = ARM_VARIANTS.get(arm, (arm, {}, {}))
    # An arm that takes only its skills from another commit keeps the current installer, roles and CLAUDE.md.
    setup = "old" if source.startswith("rev:") else source
    extra = {**arm_files.get(system, {}), **(extra or {})}  # the scenario's own files win over the arm's
    for rel, content in extra.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(content, encoding="utf-8", newline="\n")
    for rel, data in variant_skills(arm).items():
        path = repo / ".claude" / "skills" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for rel, data in roles(setup).items():
        path = repo / ".claude" / "agents" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    title = getattr(MODULES[system], "TITLE", system.capitalize())
    agents_extra = getattr(MODULES[system], "AGENTS_EXTRA", "") + ARM_AGENTS_EXTRA.get(arm, {}).get(system, "")
    (repo / "AGENTS.md").write_text(PROJECT_AGENTS.format(title=title, extra=agents_extra), encoding="utf-8", newline="\n")
    (repo / "CLAUDE.md").write_text(arm_claude_md(arm, setup), encoding="utf-8", newline="\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "Platform", "GIT_AUTHOR_EMAIL": "platform@example.com",
           "GIT_COMMITTER_NAME": "Platform", "GIT_COMMITTER_EMAIL": "platform@example.com",
           "GIT_AUTHOR_DATE": "2026-11-20T08:00:00", "GIT_COMMITTER_DATE": "2026-11-20T08:00:00"}
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Adopt DevelopmentFramework", env=env)
    return repo


def scrub(text, repo=None):
    """Text with machine paths removed: the run's repository becomes relative, the eval home and the user's home
    become placeholders, so answers and tool traces can be kept and shown without local paths."""
    roots = [(Path(repo), "")] if repo else []
    roots += [(EVALS, "<eval-home>"), (Path.home(), "~")]
    for root, placeholder in roots:
        posix = root.as_posix()
        msys = "/" + posix[0].lower() + posix[2:] if re.match(r"[A-Za-z]:/", posix) else posix
        for form in {str(root), posix, msys, str(root).replace("\\", "\\\\")}:
            for sep in ("\\\\", "\\", "/"):
                text = re.sub(re.escape(form + sep), (placeholder + "/") if placeholder else "", text, flags=re.I)
            text = re.sub(re.escape(form) + r"(?![\w.-])", placeholder or ".", text, flags=re.I)
    return text


def _scrub_values(value, clean):
    """A JSON-like value with every string scrubbed, so escapes added by encoding are never touched."""
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {key: _scrub_values(item, clean) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_values(item, clean) for item in value]
    return value


def summarize(stream_path, repo=None, limit=200):
    """Tool trace and final answer of a session; with `repo` (a decision-eval run), machine paths are scrubbed.
    Without it the paths stay as recorded: the backtest reads them to find sessions that left their copy.
    Each tool line holds the main input cut at `limit` characters, or with limit=None the whole input as JSON."""
    clean = (lambda text: scrub(text, repo)) if repo else (lambda text: text)
    tools, final = [], ""
    for line in stream_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "assistant":
            for item in event["message"].get("content", []):
                if item.get("type") == "tool_use":
                    inp = item.get("input", {})
                    if limit is None:
                        tools.append(f"{item['name']}: {json.dumps(_scrub_values(inp, clean), ensure_ascii=False)}")
                        continue
                    target = (inp.get("file_path") or inp.get("command") or inp.get("pattern") or inp.get("skill")
                              or inp.get("subagent_type") or inp.get("description") or "")
                    target = clean(str(target)).replace(chr(10), ' ')
                    tools.append(f"{item['name']}: {target[:limit]}")
        elif event.get("type") == "result":
            final = clean(event.get("result") or "")
    return tools, final


def check_systems(systems):
    """Fail before a batch starts when a built system (or a nested clone in it) is not a usable Git repository,
    for example after a cleanup removed files inside its .git folder (Git then finds a parent repository or none)."""
    broken = []
    for system in sorted(systems):
        repo = SYSTEMS / system
        for path in [repo, *(repo / rel for rel in getattr(MODULES[system], "NESTED", {}))]:
            top = ""
            if path.is_dir():
                top = subprocess.run(["git", "-c", "safe.directory=" + path.as_posix(), "rev-parse", "--show-toplevel"],
                                     cwd=path, capture_output=True, text=True).stdout.strip()
            if not top or Path(top).resolve() != path.resolve():
                broken.append(path)
    if broken:
        raise SystemExit("unusable built system(s): " + ", ".join(str(p) for p in broken)
                         + f"\nrebuild: remove {SYSTEMS / '<name>'} and run harness.py build <name>")


def end_session(proc):
    """Stop a session process and the commands it started: on POSIX its process group (start_new_session made it
    its own), on Windows its process tree (taskkill /T, as ase/core.py does), since Popen.kill() there ends only
    the CLI itself."""
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
            return
        if proc.poll() is None:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=60)
    except (AttributeError, OSError, subprocess.TimeoutExpired):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def arm_prompt(prompt, arm):
    """The session prompt for an arm: an arm in PROMPT_SWAP rewords the instruction phrase, which must occur once."""
    if arm not in PROMPT_SWAP:
        return prompt
    old, new = PROMPT_SWAP[arm]
    if prompt.count(old) != 1:
        raise SystemExit(f"arm {arm}: prompt phrase {old!r} not found once")
    return prompt.replace(old, new)


def attempt(batch_dir, run_root, sid, arm):
    rid = "r" + uuid.uuid4().hex[:8]
    out = batch_dir / rid
    out.mkdir(parents=True)
    run_dir = run_root / rid
    if sid in FOLLOWUPS:
        pr_path, pr_text, ticket_id, findings = FOLLOWUPS[sid]
        repo = prepare(run_dir, SCENARIOS[sid], arm, {pr_path: pr_text})
        prompt = systems_workspace3.F_PROMPT.format(pr=pr_path, ticket=systems_workspace2.TICKETS[ticket_id], findings=findings)
    elif sid in SUBAGENTS:
        repo = prepare(run_dir, SCENARIOS[sid], arm)
        prompt = SUBAGENTS[sid][1]
    elif sid in REVIEWS:
        pr_path, pr_text, ticket_id = REVIEWS[sid][1]
        repo = prepare(run_dir, SCENARIOS[sid], arm, {pr_path: pr_text})
        prompt = REVIEW_PROMPT.format(pr=pr_path, ticket=MODULES[SCENARIOS[sid]].TICKETS[ticket_id])
    else:
        repo = prepare(run_dir, SCENARIOS[sid], arm, EXTRA_FILES.get(sid))
        prompt = PROMPT.format(ticket=MODULES[SCENARIOS[sid]].TICKETS[sid])
    prompt = arm_prompt(prompt, arm)
    cmd = [str(CLAUDE), "-p", "--setting-sources", "project", "--tools", "Read,Grep,Glob,Bash,Skill,Agent",
           "--allowedTools", "Bash(git log:*)", "Bash(git show:*)", "Bash(git blame:*)", "Bash(git diff:*)", "Bash(git status:*)",
           "--permission-mode", "dontAsk", "--no-session-persistence", "--output-format", "stream-json", "--verbose"]
    # Keep a local text-to-speech plugin (if any) from reading eval sessions aloud.
    env = {**os.environ, "AGENT_TTS_DATA_DIR": str(EVALS / "tts-off")}
    # Its own process group: a Ctrl+C that stops the batch must not cut the paid sessions already running.
    detach = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True})
    started = time.time()
    with open(out / "stream.jsonl", "wb") as stream, open(out / "stderr.log", "wb") as err:
        proc = subprocess.Popen(cmd, cwd=repo, stdin=subprocess.PIPE, stdout=stream, stderr=err, env=env, **detach)
        with RUNNING_LOCK:
            RUNNING[rid] = (proc, sid, arm)
        try:
            proc.communicate(input=prompt.encode("utf-8"), timeout=1500)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            end_session(proc)
            proc.wait()
            code = "timeout"
        finally:
            with RUNNING_LOCK:
                RUNNING.pop(rid, None)
    tools, final = summarize(out / "stream.jsonl", repo)
    (out / "final.md").write_text(final, encoding="utf-8")
    (out / "tools.txt").write_text("\n".join(tools), encoding="utf-8")
    # Untruncated tool inputs, so graders can verify a claimed search without opening the stream (whose first event
    # lists the installed skills and agents and so reveals the arm).
    (out / "tools-full.txt").write_text("\n".join(summarize(out / "stream.jsonl", repo, limit=None)[0]), encoding="utf-8")
    (out / "run.json").write_text(json.dumps({"exit": code, "seconds": round(time.time() - started)}), encoding="utf-8")
    return rid, sid, arm, code


def quota_report(stream_path):
    """The last subscription rate-limit report of a session: (limit type, utilization 0-1, status), or None.
    Below the CLI's warning threshold the utilization is only in rate_limit_info.unifiedWindows."""
    last = None
    for line in stream_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if '"rate_limit_event"' not in line:
            continue
        try:
            info = json.loads(line).get("rate_limit_info") or {}
        except ValueError:
            continue
        used = info.get("utilization")
        windows = [w for w in (info.get("unifiedWindows") or {}).values() if isinstance(w, dict)]
        shares = [w["utilization"] for w in windows if isinstance(w.get("utilization"), (int, float))]
        if used is None and shares:
            used = max(shares)
        last = (info.get("rateLimitType"), used, info.get("status"))
    return last


def quota_exhausted(report):
    """True when a session reports a refused request or a limit used up to MAX_UTILIZATION."""
    if not report:
        return False
    _, used, status = report
    return status not in (None, "allowed", "allowed_warning") or (used is not None and used >= MAX_UTILIZATION)


def run(batch, arms, reps, ids=None):
    ids = ids or sorted(SCENARIOS)
    check_systems({SCENARIOS[sid] for sid in ids})
    check_arms(arms)
    batch_dir = EVALS / "results" / batch
    batch_dir.mkdir(parents=True, exist_ok=False)
    run_root = EVALS / "runs" / batch
    run_root.mkdir(parents=True)
    plan = [(sid, arm) for sid in ids for arm in arms for _ in range(reps)]
    random.shuffle(plan)
    stop = threading.Event()
    records = []  # (kind, entry), appended by the worker that ran, skipped or failed the attempt

    def one(item):
        sid, arm = item
        # Sessions already running finish; no new one starts once the subscription is near its limit or after an
        # interrupt.
        if stop.is_set():
            records.append(("not_started", {"scenario": sid, "arm": arm}))
            return
        try:
            rid, sid, arm, code = attempt(batch_dir, run_root, sid, arm)
        except (Exception, SystemExit) as error:  # one attempt's setup fault must not lose the finished ones
            records.append(("failed", {"scenario": sid, "arm": arm, "error": f"{type(error).__name__}: {error}"}))
            print("failed", sid, arm, error, flush=True)
            return
        records.append(("mapped", {"id": rid, "scenario": sid, "arm": arm, "exit": code}))
        print(rid, sid, code, flush=True)
        report = quota_report(batch_dir / rid / "stream.jsonl")
        if quota_exhausted(report) and not stop.is_set():
            stop.set()
            print(f"stopping: the {report[0]} subscription limit is at {report[1]} ({report[2]}), "
                  f"threshold {MAX_UTILIZATION} (ASE_EVAL_MAX_UTILIZATION)", flush=True)
    work = queue.Queue()
    threads = []

    def worker():
        while (item := work.get()) is not None:
            one(item)
    try:
        # All workers exist before any work does, so an interrupt can always find and wait for every running one.
        for _ in range(4):
            thread = threading.Thread(target=worker, daemon=True)
            threads.append(thread)
            thread.start()
        for item in plan:
            work.put(item)
        for _ in threads:
            work.put(None)
        _wait(threads)
    except BaseException:
        # Ctrl+C or another interrupt: start no new session; the running ones finish and are mapped.
        stop.set()
        try:
            while True:
                try:
                    work.get_nowait()
                except queue.Empty:
                    break
            for _ in threads:
                work.put(None)
            with RUNNING_LOCK:
                running = len(RUNNING)
            if running:
                print(f"interrupted: waiting for {running} running sessions to finish (up to 25 minutes); "
                      "press Ctrl+C again to end them", flush=True)
            _wait(threads)
        except BaseException:
            # A second interrupt: end the running sessions; their workers then record them as aborted runs.
            with RUNNING_LOCK:
                processes = [process for process, _, _ in RUNNING.values()]
            for process in processes:
                end_session(process)
            _wait(threads, seconds=30)
            raise
        raise
    finally:
        mapping = [entry for kind, entry in records if kind == "mapped"]
        failed = [entry for kind, entry in records if kind == "failed"]
        skipped = [entry for kind, entry in records if kind == "not_started"]
        # Sessions still running when the batch ends (a worker that could not finish recording) are aborted, not
        # unstarted: rerunning "missing attempts" must not run them twice.
        with RUNNING_LOCK:
            aborted = [{"id": rid, "scenario": sid, "arm": arm} for rid, (_, sid, arm) in RUNNING.items()]
        recorded = [(e["scenario"], e["arm"]) for _, e in records] + [(e["scenario"], e["arm"]) for e in aborted]
        # Attempts cancelled in the queue or never submitted left no record.
        missing = collections.Counter(plan) - collections.Counter(recorded)
        skipped += [{"scenario": sid, "arm": arm} for (sid, arm), n in sorted(missing.items()) for _ in range(n)]
        if skipped:
            print(f"{len(skipped)} attempts not started (subscription limit or interrupt)", flush=True)
        # The grader opens only <id>/final.md and tools.txt; arms stay in these separate files.
        (EVALS / "results" / (batch + "-map.json")).write_text(json.dumps(mapping, indent=1), encoding="utf-8")
        (batch_dir / "scenarios.json").write_text(json.dumps({m["id"]: m["scenario"] for m in mapping}, indent=1),
                                                  encoding="utf-8")
        if skipped or failed or aborted:
            (EVALS / "results" / (batch + "-incomplete.json")).write_text(
                json.dumps({"not_started": skipped, "failed": failed, "aborted": aborted}, indent=1), encoding="utf-8")


def _wait(threads, seconds=None):
    """Join threads in short waits (on Windows a join without a timeout does not let Ctrl+C through)."""
    deadline = None if seconds is None else time.time() + seconds
    for thread in threads:
        try:
            while thread.is_alive() and (deadline is None or time.time() < deadline):
                thread.join(0.2)
        except RuntimeError:  # interrupted inside start(): it takes no work, the queue is empty
            pass


def check_arms(arms):
    """Fail before a batch starts when an arm cannot be prepared (a missing skill anchor, routing marker or prompt
    phrase), instead of after some paid sessions."""
    for arm in arms:
        source = ARM_VARIANTS.get(arm, (arm, {}, {}))[0]
        variant_skills(arm)
        arm_claude_md(arm, "old" if source.startswith("rev:") else source)
        for prompt in (PROMPT, REVIEW_PROMPT):
            arm_prompt(prompt, arm)


if __name__ == "__main__":
    if sys.argv[1] == "build":
        build(sys.argv[2].split(",") if len(sys.argv) > 2 else None)
    elif sys.argv[1] == "run":
        run(sys.argv[2], sys.argv[3].split(","), int(sys.argv[4]), sys.argv[5].split(",") if len(sys.argv) > 5 else None)
