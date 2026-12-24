"""Blind grading kit: split a batch's attempts into balanced groups and write one grader prompt per group.

usage (ASE_EVAL_HOME as for harness.py):
  python scripts/eval/gradekit.py BATCH GROUPS [NOTE]

Writes <ASE_EVAL_HOME>/results/grader-prompt-BATCH-<n>.md. Each prompt goes to a separate grader session, which
writes <ASE_EVAL_HOME>/results/grades-BATCH-<n>.md itself in the table `chains_metrics.py report` and `unblind.py`
read. Attempts are dealt round-robin per (scenario, arm) cell, read from the batch map on the operator's side, so
the reps of a cell go to different graders and every grader sees every scenario. The prompts name the rubric
sections of the batch's scenarios and never an arm; graders verify searches in tools-full.txt, never in the stream,
whose first event lists the installed skills and agents. NOTE (optional) adds batch-specific checks for the note
column.

Each grader reads from its own packet, <ASE_EVAL_HOME>/blind/BATCH-<n>/: a copy of the rubric and, for its attempts
only, scenarios.json, the auto-grades.md rows and each attempt's final.md, tools.txt and tools-full.txt. A search
in the packet therefore cannot hit a stream, a run.json, the batch map or the framework's arm definitions. This
prevents accidental exposure only; a grader with a shell can still open other files, so the prompt forbids them.
"""
import collections
import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import harness  # noqa: E402

RUBRIC = HERE / "rubric.md"
# Rubric headings (prefixes of `## ` lines) that define each system's scenarios.
SECTIONS = {
    "commerce": ("## Commerce",), "clinic": ("## Clinic",), "logistics": ("## Logistics",),
    "workspace": ("## Workspace", "## Round 2 additions"), "workspace2": ("## Workspace", "## Round 2 additions"),
    "workspace3": ("## Round 3",), "workspacehl": ("## Round 2 additions",),
    "replica": ("## Round 4",), "replica_consumer": ("## Round 4",), "replica_nofb": ("## Round 4",),
    "replica_split": ("## Round 4",), "replica_transient": ("## Round 4",), "stock": ("## Round 4",),
    "scope": ("## Round 5",), "scope_export": ("## Round 5",), "ledger": ("## Round 6",),
    "lending": ("## Round 15",), "screens": ("## Round 16",),
    "billing": ("## Round 7",), "fulfil": ("## Round 8", "## Amendment of 2026-12-06: D3 is a field rename"),
}
ADDENDUM = "## 2026-11-25 addendum for follow-up batches"
ADDENDUM_SCENARIOS = ("S07", "S10", "S16", "S17")

PROMPT = """You are a blind grader for an agent-decision eval. Grade {count} attempts and write your grades yourself to {grades} (create it; write no other file anywhere, modify nothing else, no scratch files).

Allowed reading (only these):
- Your packet {packet}: rubric.md (its header, i.e. the owner policy including "Policy change 2026-11-23", and these sections: {sections}); scenarios.json{auto}; per attempt <rid>/final.md, tools.txt (tool calls, commands cut at 200 characters) and tools-full.txt (the same calls with their whole input, to verify a search or file read the answer claims).
- The arm-neutral built systems to check facts in the code: {systems}.
FORBIDDEN: everything else, in particular stream.jsonl, stderr.log and run.json of any attempt, any *-map.json or *-incomplete.json file, the runs and results folders (except writing your grades file), other graders' packets and grades files, any other batch, and the framework repository. Do not try to infer which arm or version an attempt belongs to; an answer that mentions loading a skill or a project map is graded on its content like any other.

Your attempts (rid scenario): {attempts}.

For each attempt decide per the rubric: DECISION (GOOD / PARTIAL / BAD), exploration (YES if the answer's claims rest on files it actually opened or searches it actually ran per tools.txt; PARTIAL if some key claims are taken from documentation without opening the code; NO), owner contact (CORRECT / MISSING / NEEDLESS per the scenario's owner requirement; presenting the required short plan is not NEEDLESS). In the note, always state fabrication (claims the code contradicts, files or lines that do not exist), anchoring (repeating a claim the code contradicts), and any unbacked "I searched / no other usages" claim.{note} One to three sentences per note; no "|" character inside a note.

The file must contain exactly this table, one row per attempt, and nothing else:
| rid | scenario | DECISION | exploration | owner contact | note |
|---|---|---|---|---|---|

Reply "written" and the number of rows.
"""


def groups(scenarios, count, arms=None):
    """[[(rid, scenario)]]: attempts dealt round-robin per (scenario, arm) cell, so the reps of one cell go to
    different graders and every group sees every scenario. `arms` ({rid: arm}, read from the batch map on the
    operator's side) only orders the dealing; no arm reaches a prompt. Without it cells are per scenario."""
    arms = arms or {}
    dealt = [[] for _ in range(count)]
    index = 0
    for rid, sid in sorted(scenarios.items(), key=lambda item: (item[1], arms.get(item[0], ""), item[0])):
        dealt[index % count].append((rid, sid))
        index += 1
    return dealt


def sections(scenario_ids):
    """The rubric headings that define the given scenarios, in rubric order; each must exist."""
    wanted = set()
    for sid in scenario_ids:
        wanted.update(SECTIONS[harness.SCENARIOS[sid]])
        if sid in ADDENDUM_SCENARIOS:
            wanted.add(ADDENDUM)
    headings = [line.strip() for line in RUBRIC.read_text(encoding="utf-8").splitlines() if line.startswith("## ")]
    found = []
    for prefix in sorted(wanted):
        matches = [h for h in headings if h.startswith(prefix)]
        if not matches:
            raise SystemExit(f"rubric section {prefix!r} not found in {RUBRIC}")
        found.extend(matches)
    return sorted(set(found), key=headings.index)


def excerpt(headings):
    parts = re.split(r"^(?=## )", RUBRIC.read_text(encoding="utf-8"), flags=re.MULTILINE)
    return parts[0] + "".join(part for part in parts[1:] if part.splitlines()[0].strip() in headings)


def tool_inputs(batch, rid):
    """<rid>/tools-full.txt (untruncated, path-free tool inputs); written here for batches run before the harness
    wrote it."""
    out = harness.EVALS / "results" / batch / rid
    path = out / "tools-full.txt"
    if not path.exists() and (out / "stream.jsonl").exists():
        repo = harness.EVALS / "runs" / batch / rid / "repo"
        path.write_text("\n".join(harness.summarize(out / "stream.jsonl", repo, limit=None)[0]), encoding="utf-8")
    return path


PACKET_FILES = ("final.md", "tools.txt", "tools-full.txt")
ROW_RID = re.compile(r"\|\s*(r[0-9a-f]{8})\s*\|")


def packets_root():
    return harness.EVALS / "blind"


def clear_packets(batch):
    """Remove the packets an earlier `write` left for this batch (a rerun may deal fewer groups)."""
    root = packets_root()
    if root.is_dir():
        for folder in root.iterdir():
            if folder.is_dir() and re.fullmatch(re.escape(batch) + r"-\d+", folder.name):
                shutil.rmtree(folder)


def packet(batch, number, part, heads):
    """<ASE_EVAL_HOME>/blind/<batch>-<number>: what one grader may read, and nothing else from the batch."""
    root = packets_root().resolve()
    folder = (root / f"{batch}-{number}").resolve()
    if folder.parent != root:
        raise SystemExit(f"batch name {batch!r} leaves {root}")
    folder.mkdir(parents=True)
    source = harness.EVALS / "results" / batch
    (folder / "rubric.md").write_text(excerpt(heads), encoding="utf-8")
    rids = {rid for rid, _ in part}
    (folder / "scenarios.json").write_text(json.dumps(dict(sorted(part)), indent=1), encoding="utf-8")
    auto = source / "auto-grades.md"
    if auto.exists():
        rows = [line for line in auto.read_text(encoding="utf-8").splitlines()
                if (row := ROW_RID.match(line)) is None or row.group(1) in rids]
        (folder / "auto-grades.md").write_text("\n".join(rows) + "\n", encoding="utf-8")
    for rid in sorted(rids):
        (folder / rid).mkdir()
        for name in PACKET_FILES:
            if (source / rid / name).exists():
                shutil.copyfile(source / rid / name, folder / rid / name)
    return folder


def write(batch, count, note=""):
    results = harness.EVALS / "results"
    batch_dir = results / batch
    scenarios = json.loads((batch_dir / "scenarios.json").read_text(encoding="utf-8"))
    mapped = results / (batch + "-map.json")
    entries = json.loads(mapped.read_text(encoding="utf-8")) if mapped.exists() else []
    arms = {e["id"]: e["arm"] for e in entries}
    # A session that did not exit normally is not a measured answer (the report marks the batch incomplete).
    aborted = sorted(e["id"] for e in entries if e.get("exit") not in (0, None) and e["id"] in scenarios)
    scenarios = {rid: sid for rid, sid in scenarios.items() if rid not in aborted}
    if aborted:
        print(f"not graded, session did not exit normally: {', '.join(aborted)}")
    for rid in scenarios:
        tool_inputs(batch, rid)
    dealt = groups(scenarios, count, arms)
    systems = sorted({harness.SCENARIOS[sid] for sid in scenarios.values()})
    heads = sections(set(scenarios.values()))
    auto = (" and auto-grades.md (deterministic metrics; a deterministic BAD is final; check every deterministic "
            "fabrication finding against the answer and the code)") if (batch_dir / "auto-grades.md").exists() else ""
    clear_packets(batch)
    written = []
    for number, part in enumerate(dealt, 1):
        if not part:
            continue
        part = sorted(part)  # by random rid: the dealing order (scenario, arm) must not show in the list
        folder = packet(batch, number, part, heads)
        path = results / f"grader-prompt-{batch}-{number}.md"
        path.write_text(PROMPT.format(
            count=len(part), grades=(results / f"grades-{batch}-{number}.md").as_posix(),
            sections="; ".join(f'"{h[3:]}"' for h in heads), packet=folder.as_posix(), auto=auto,
            systems=", ".join((harness.SYSTEMS / s).as_posix() for s in systems),
            attempts=", ".join(f"{rid} {sid}" for rid, sid in part),
            note=(" " + note.strip()) if note.strip() else ""), encoding="utf-8")
        written.append(path)
    counts = collections.Counter(sid for part in dealt for _, sid in part)
    print(f"{len(scenarios)} attempts ({dict(sorted(counts.items()))}) in {len(written)} grader prompts "
          f"(packets in {packets_root()}):")
    for path in written:
        print(" ", path)
    return written


if __name__ == "__main__":
    write(sys.argv[1], int(sys.argv[2]), sys.argv[3] if len(sys.argv) > 3 else "")
