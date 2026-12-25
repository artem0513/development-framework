# Decision evals for skill changes

Unit tests prove the runtime. They do not show whether a skill edit changes what an agent
decides. `scripts/eval/` measures that with blind A/B runs of real agent sessions.

## What it contains

- `systems_*.py`: synthetic repositories (microservices commerce, clinic, logistics, a
  workspace with PR-review and follow-up cases) with real Git history, ADRs and docs, so the
  deciding evidence is discoverable the way it would be in a real project.
- `rubric.md`: per-scenario GOOD/PARTIAL/BAD decisions, the evidence that decides each case and
  whether owner contact is REQUIRED. It is written before any run and not edited to fit results.
- `harness.py`: builds the systems and runs attempts; `unblind.py`: joins grades with arms.

Scenarios cover: fixing at the source instead of compensating downstream, avoiding new
infrastructure without need (and asking the owner when it is needed), reading history before
asking, proportionate refactoring, reviewer behaviour on proportional PRs, and follow-ups.

## Running

```powershell
python scripts/eval/harness.py build
python scripts/eval/harness.py run b1 old,new 3            # all scenarios, 3 reps per arm
python scripts/eval/harness.py run b2 old,new 3 S03,S04    # selected scenarios
```

`old` uses the skills at Git HEAD, `new` the working tree; an arm with source `rev:<commit>` takes only
its skills from that commit (installer, roles and CLAUDE.md stay current), for cost or regression
comparisons; an arm with source `none` installs no framework (CLAUDE.md only imports AGENTS.md), and an
arm in `systems_chains.ROUTING_PREFIX` adds text at the start of the installed routing block. Results go to `$ASE_EVAL_HOME/results/<batch>` (default: the system temp folder), never
into the repository. `run` refuses to start when a built system or a nested clone in it is not a usable
Git repository; remove it and rebuild it. A batch stops starting sessions once a finished session
reports the subscription limit used up to `ASE_EVAL_MAX_UTILIZATION` (default 0.90) or a refused
request; running sessions finish and the attempts not started are listed, so an eval cannot spend the
owner's remaining quota. `final.md` and `tools.txt` hold no machine paths (the run's
repository becomes relative, the eval home and the user's home become placeholders); `stream.jsonl`
keeps raw paths and stays local.
Sessions are read-only (Read/Grep/Glob and read-only git) and run with project settings only.
Each attempt is a real paid session; size batches deliberately.

## Grading

Graders are separate sessions given `rubric.md` plus each attempt's `final.md`, `tools.txt` and
`tools-full.txt` (the same tool calls with their whole input, to verify a claimed search). They never
see `<batch>-map.json`, `run.json` or `stream.jsonl`, whose first event lists the installed skills
and agents and so reveals the arm. `python scripts/eval/gradekit.py <batch> <graders>` writes one
prompt per grader, dealing the reps of each (scenario, arm) cell to different graders; each grader
writes its own `grades-<batch>-<n>.md`. Each grader reads from its own packet,
`<ASE_EVAL_HOME>/blind/<batch>-<n>/`: the rubric's header and the sections of its scenarios (recorded
results stand in sections of their own and stay out), its attempts' files and their rows of
`scenarios.json` and `auto-grades.md`, so a search there cannot hit a file that reveals the arm. The
packet prevents accidental exposure, not deliberate access: a grader with a shell can still open other
files, and the prompt forbids them. Output one table row per attempt:
`| rid | scenario | DECISION | exploration | owner contact | note |`. Then:

```powershell
cd $env:ASE_EVAL_HOME/results
python <framework>/scripts/eval/unblind.py b1 grades-b1-*.md
```

## Reading results

- Compare arms per scenario; a change is an improvement only if the new arm wins on the
  targeted scenarios without new BAD results elsewhere.
- Three reps are a signal, not significance. Rerun close calls. On the same fixture, the base
  arm's recall varied between 80% and 88% from one 3-rep batch to the next, so a difference below
  about 10 percentage points or of one or two decisions is noise. For an adoption decision use 6
  reps per arm or rerun the close scenarios, and give part of the batch to a second grader:
  `python scripts/eval/chains_metrics.py agreement grades-A*.md -- grades-B*.md`.
- Check `tools.txt` before trusting a decision: an agent that never opened the deciding file
  was lucky, not right. Rules that live only in reference files are rarely read; decisive
  rules belong in SKILL.md.
- Check exposure before reading a rule A/B: `chains_metrics.py report` lists, per arm, how many
  sessions opened the skill the draft rule was inserted into. In the read-only ticket sessions of
  rounds 7-13 almost none did (the orchestrator skill was opened in 0-4 of 15-30 runs per arm),
  while text in the project's AGENTS.md, which CLAUDE.md imports into every session, was always
  read. Whether the eval prompt's wording ("the instructions it points to" rather than "the skills
  they point to") causes the low exposure is a hypothesis Round 14 tests. A rule result with low
  exposure is untested, not negative.
- Apply the latest applicable rubric addendum to new batches. Keep historical grades tied
  to the authority rules they used.

## Adding a scenario

Add the ticket and any history to a `systems_*.py` module, add its rubric entry first, then
run. Turn each real incident into a scenario through the [COE template](coe-template.md).

## Decision boundaries on Codex

`scripts/eval/decision_boundaries.py` prepares separate disposable targets and installs the
workspace policy. The scoring rubric is outside the prompts and is written after a live batch. The prompt
includes the complete captured scenario files. This measures planning from supplied evidence
even when the Windows read-only shell cannot inspect the project. It does not measure tool
discovery, code implementation or execution against infrastructure.

```powershell
python -B scripts/eval/decision_boundaries.py --output D:/Lab/boundary-run --run-live --parallelism 6
```

Omit `--run-live` to prepare packets only, or repeat `--case` to select a subset. Use a new
output directory each time. An independent grader compares each `final.json` with the scenario
source and `rubric.json`. Check the actual plan and owner question even when the decision label
matches. Treat session or input failures separately from decision scores.

## Real-task backtest

Synthetic scenarios can miss a failure that real work shows. `scripts/eval/backtest.py` replays
merged tasks of a real repository with two framework commits and asks whether the change made
the implementer better or worse. The tasks in a manifest are the owner's examples, not a
benchmark: a backtest result is indicative and never on its own the basis for a skill change or
for another eval's conclusion. The repository stays private: the manifest, tickets, diffs,
transcripts and results live under the ignored `outputs/backtest/`, never in a tracked file.

```powershell
python -B scripts/eval/backtest.py check --manifest outputs/backtest-input/manifest.json
python -B scripts/eval/backtest.py run --manifest outputs/backtest-input/manifest.json --old <commit> --new <commit> --runs 2 --judges 3 --budget-usd 300
```

The manifest names the local repository and, per task, an `id`, the `ticket` text (or a
`ticket_file` next to the manifest), the `merged` commit, optionally the `parent` (default: its
first parent), the lead's `review_items` and `allowed_commands` (Bash permission patterns such as
`make build:*`; without them the implementer can read, edit and run read-only git only).

- Blind implementer: every run gets a fresh copy holding only the parent's history (fetched by
  commit id: no remote, tags, reflog, borrowed objects or merged commit), with the framework
  installed project-locally from a detached checkout of the old or new commit. The installer of
  an older commit may first run that commit's fixture tests. A canary session must quote the installed
  routing before any run starts. The merged diff is written to the output folder only when
  judging starts. Git options that read or write outside the copy are denied, and a post-run
  audit of the tool calls leaves out any run that reached a protected folder (the repositories,
  the output folder or another run). This is CLI permissions plus an audit, not a sandbox.
  Reading back the exact file in which the CLI saved a large tool output, as announced in that
  session's own tool result, counts as inside; `judge` re-audits stored runs under this rule,
  drops only the escapes it explains and records them in `run.json` and the report.
  `check` and `run` refuse a ticket that quotes a merged line. The prompt says to implement the
  recommended reading of an ambiguous ticket and write the question, and to report anything the
  ticket does not ask for (a new edge case, a defect, a broader mechanism) without implementing it.
- Real gate: the installed `ase` runtime runs its deterministic commands in the copy (`task quick`,
  `create`, `discover`, `propose`, `revise`, `approve`, `status`, `gate`, `hunks`, `ledger`); those
  that run commands or sessions (`task run`, `verify`, `ablate`, `finish`, lead reviews) do not, so the
  harness records an approved task's baseline the way `task run` would. After the session the
  version's own runtime runs its justification gate on the final diff (intent contract, ledger and
  hunks, checked on the whole final diff, so edits made before the task was approved count as
  unjustified) into `gate.json`. The prompt asks the implementer to gate its final diff before
  replying, as `task finish` does before a push. A hunk whose requirement does not list a category
  it touches is resolved by a revision that adds that category to the existing requirement; the
  harness accepts only such a revision (every revision is listed in the report) and judges against
  the last accepted intent, so a revision that adds or rewords a requirement leaves its hunks blocked.
  Each gated run is "passed", "awaiting owner approval" (only undeclared categories or whole files
  on otherwise justified hunks) or "unjustified" (anything else). A backtest has no owner, so owner
  approvals written into the ledger are counted and ignored. Each run says `gate: ran` or `gate: unavailable` (no runtime in that
  commit, or a runtime that failed, listed in the report); reviewer sessions and ablation are recorded
  as unavailable. A task whose runs differ in gate status, or where a gate failed, is "not comparable"
  and left out of the overall verdict. A finding labelled with a requirement it does not implement
  passes every deterministic check; only the blind reader, which does not run here, catches it.
- Blind judge: a separate Claude session reads the ticket, the merged human diff, one candidate
  diff with the implementer's reply (its folder name removed) and a plain parent checkout, never
  the version. It scores solves, pattern, scope and regressions 0-2 each and grades fixed review
  items (the manifest's, or extracted once per task from the merged diff) for a 0-10 score; the
  rubric is `RUBRIC` in the script. Runs stopped by a time or cost limit are judged on what they left.
  A run's score is the median of its judges (three by default), so one judge who reads the
  rubric differently does not move it. Every grade records a fingerprint of the judge prompt and rubric;
  `run` (when it judges) and `judge` refuse an output that holds grades under another one, so judge a
  copy of its `config.json`, `plan.json`, `tasks/` and `runs/` without `judgments/` instead.
- Verdicts: per task "better" or "worse" needs separated run scores, a mean difference of at least
  one point and more than the judges' own spread (per run, the narrowest range that holds more than half of
  its judges: both of two, the closest two of three); otherwise "no measurable difference". Three judges
  set a lower bar than two, so verdicts from different judge counts are not comparable. The
  report says when the runs cannot reach significance (fewer than four per version for one task,
  fewer than six tasks overall). Judges are Claude-family like the implementer, so this is not a
  cross-family judgment.

Runs and judgments are resumable: rerun the same command with the same `--output` (delete a run
folder to repeat it), or add judges with `judge --output <folder> --judges 4`. `--budget-usd`
stops new sessions once the folder's ledger reaches that much; `--session-budget-usd` caps each
session. Each command works in a new folder inside `--work-root` (default: the system temp
folder) and removes only that folder; it must be outside both repositories and the output, with
no CLAUDE.md, CLAUDE.local.md, AGENTS.md or `.claude/` instructions above it.

## Review-quality evaluation set

The decision evals above measure lead behaviour. Review quality has its own repeatable,
model-based evaluation: `tests/fixtures/review-eval-set.json` holds synthetic change sets in
three common stacks (a C# service, a TypeScript UI and Python jobs), each with an answer key the
reviewer never sees: the expected findings with their severity, and explicit "must not flag"
traps such as a pattern that is the project's own local precedent, an external-protocol
constant kept private, or a direct data-context use the project uses everywhere. One case has
no expected finding and measures false positives only.

```powershell
python scripts/evaluate_review_quality.py --eval-set --backend claude --executable <reviewer CLI>
python scripts/evaluate_review_quality.py --eval-set --backend claude --executable <reviewer CLI> --baseline <earlier summary.json>
```

Each candidate goes through the same request builder and runner a real review uses, without
hints. The run scores found and missed expected findings, false positives (blocking findings
that are neither expected nor allowed) and trap hits, and writes everything to a new folder
under the ignored `outputs/review-eval/`, never committed. `policy.json` records the framework
commit and policy hash of the run.

The rule: a change to review or implementation rules is accepted only if, on this set, misses
do not increase and false positives do not increase compared with the previous policy (run the
same command from a worktree of the previous commit for the baseline). Both runs need the same
cases and the same number of runs per case, and unverified items may not increase either, so a
policy cannot look better by running less or by answering "unverified" instead of finding.

An expected finding counts once, when a blocking finding at its path says what its `pattern`
describes; another blocking finding in that file is a false positive unless the key lists it
under `also_valid`. Findings about the harness's own structural check (`test_artifact.py`) are
counted apart: they judge the harness, not the change. Edit an answer key only to fix the key
(a real defect it missed), never to fit one run's wording, and say so in the run's report. The deterministic fixture
tests in `tests/test_production_reasoning_scenarios.py` stay the fast gate on every change;
this evaluation is the slower model-based one, run on demand and before publishing.
