"""Generate a project map with a separate Claude CLI session that sees only the code (Round 10).

usage (ASE_EVAL_HOME as for harness.py):
  python scripts/eval/mapgen.py run SYSTEM N      # N independent generations in <ASE_EVAL_HOME>/mapgen/SYSTEM-<i>
  python scripts/eval/mapgen.py choose SYSTEM N   # prints the chosen generation per CHOICE_RULE

Each generation copies <ASE_EVAL_HOME>/systems/SYSTEM (nested clones included) to its own folder; no framework
skills, CLAUDE.md or AGENTS.md go there. The session gets read-only tools and the generic PROMPT below, which names
nothing from the ground truth, the rubric or the scenarios. It is fixed before the first run and not edited after.
Per generation the folder holds stream.jsonl, map.md (the reply) and cost.json (exit, total_cost_usd, tokens, seconds).
"""
import concurrent.futures as cf
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness  # noqa: E402

PROMPT = """Write docs/project-map.md for this workspace so that a developer or agent can find what a change affects. Cover: services and their entry points; events, who publishes them and every consumer, including how handlers are registered; shared tables and who reads them; scheduled jobs; external systems and how they are documented; other repositories in the workspace. Record only what you verified by reading code or config; mark anything unverified. Reply with the full Markdown content of the file only.
"""
# Fixed before any generation: the first generation (lowest index) that exits with code 0 and replies with text.
CHOICE_RULE = "first generation by index with exit code 0 and a non-empty reply"
_FENCE = re.compile(r"\A\s*```[\w-]*\n(.*)\n```\s*\Z", re.S)


def reply_to_map(reply):
    """The reply as the map file; a reply wrapped as a whole in one code fence is unwrapped (fixed before any run)."""
    match = _FENCE.match(reply)
    return (match.group(1) if match else reply).strip() + "\n"


def generate(system, index):
    out = harness.EVALS / "mapgen" / f"{system}-{index}"
    repo = out / system
    out.mkdir(parents=True, exist_ok=False)
    shutil.copytree(harness.SYSTEMS / system, repo)
    cmd = [str(harness.CLAUDE), "-p", "--setting-sources", "project", "--tools", "Read,Grep,Glob,Bash",
           "--allowedTools", "Bash(git log:*)", "Bash(git show:*)", "Bash(git blame:*)", "Bash(git diff:*)",
           "Bash(git status:*)", "--permission-mode", "dontAsk", "--no-session-persistence",
           "--output-format", "stream-json", "--verbose"]
    started = time.time()
    with open(out / "stream.jsonl", "wb") as stream, open(out / "stderr.log", "wb") as err:
        try:
            code = subprocess.run(cmd, cwd=repo, input=PROMPT.encode("utf-8"), stdout=stream, stderr=err,
                                  timeout=1500).returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    _, reply = harness.summarize(out / "stream.jsonl")
    (out / "map.md").write_text(reply_to_map(reply) if reply.strip() else "", encoding="utf-8")
    result = {}
    for line in (out / "stream.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "result":
            result = event
    usage = result.get("usage") or {}
    cost = {"exit": code, "usd": result.get("total_cost_usd"),
            "tokens": sum(usage.get(k) or 0 for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens",
                                                      "cache_read_input_tokens")),
            "seconds": (result.get("duration_ms") or 0) / 1000, "wall_seconds": round(time.time() - started),
            "turns": result.get("num_turns")}
    (out / "cost.json").write_text(json.dumps(cost, indent=1), encoding="utf-8")
    return index, cost


def choose(system, n):
    for index in range(1, n + 1):
        out = harness.EVALS / "mapgen" / f"{system}-{index}"
        cost = json.loads((out / "cost.json").read_text(encoding="utf-8"))
        if cost["exit"] == 0 and (out / "map.md").read_text(encoding="utf-8").strip():
            return index
    return None


if __name__ == "__main__":
    system, n = sys.argv[2], int(sys.argv[3])
    if sys.argv[1] == "run":
        with cf.ThreadPoolExecutor(max_workers=n) as pool:
            for index, cost in pool.map(lambda i: generate(system, i), range(1, n + 1)):
                print(index, json.dumps(cost), flush=True)
    print("chosen:", choose(system, n), "(" + CHOICE_RULE + ")")
