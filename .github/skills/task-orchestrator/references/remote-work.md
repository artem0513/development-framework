# Work in a repository on another machine

Where the repository is decides the mode.

| The repository is | Who writes and runs the code | Where the plan, approval and log are |
| --- | --- | --- |
| On this machine | You, by the normal workflow; no brief is needed | Here |
| On another machine you reach only through a window or chat (a virtual desktop, a remote session) with its own assistant | That assistant, from the brief you hand it | Here: you stay the lead |

The assistant there does not know this workflow. What it must follow is in the brief, and what it reports is a claim until a separate chat there confirms it.

## Set up once

Use a folder on this machine as the workspace of that project; it needs no Git and no copy of the code. Install the framework into it like into any project. Install nothing on the other machine, and change no settings there, unless the owner asks for it.

## The contract

A software task whose code is elsewhere has only recorded evidence, all naming that repository: the checks to run there, at least one of them a test, and two separate verdicts. Creating the task without them fails, and the gate checks it again. Neither its name nor the scope may be a clone on this machine: a clone here is declared and worked on here. A parent task accepts only `APPROVED` children, so give this work a task of its own, not a required child.

```json
{"id": "sort-orders", "schema_version": 2, "profile": "software", "request": "Sort the order list by date, newest first",
 "scope": {"resources": ["notes"], "effects": ["file_write"]},
 "acceptance": [{"id": "AC1", "expected": "The newest order is the first row", "evidence_ids": ["unit", "ac", "review"]}],
 "evidence": [
  {"id": "unit", "kind": "test", "recorded": true, "repository": "orders-app", "parser": "dotnet"},
  {"id": "ac", "kind": "verdict", "role": "ac", "repository": "orders-app"},
  {"id": "review", "kind": "verdict", "role": "review", "repository": "orders-app"}],
 "stages": [{"id": "code", "acceptance_ids": ["AC1"], "depends_on": []}]}
```

With two or more repositories elsewhere, each has its own test and its own two verdicts, and a criterion lists the evidence of the repository where it is met: a brief holds only the criteria of its repository. This is the smallest contract; the normal fields (`intent`, `change_justification`, `unknowns`) apply as well. `task create` asks for the `intent` when change justification is on: give its problem, requirements and unchanged parts first and add the `trace` with `ase task revise` after step 1. `parser` is the test runner there (`dotnet`, `node`, `pytest` or `unittest`; leave it out for Bun). Behaviour a person sees needs an `e2e` evidence with its clauses as well ([recorded evidence](recorded-evidence.md)).

## The cycle

1. **Investigate.** `ase task brief TASK --role investigate` prints a read-only question for the assistant there: path, callers, similar places, the smallest local change. Fill the intent, its `trace` and `in_place` from the answer; ask again about a claim without `file:line`.
2. **Plan and approval.** Agree the plan with the owner here, as for any task. `--role implement` works only after the approval of every stage in it.
3. **Implement.** Hand over the text of `ase task brief TASK --role implement`. A question that comes back is answered from the contract, or by the owner; never let the assistant there decide scope, access or a public contract.
4. **Record.** Save the report as a text file on this machine, outside the workspace, then `ase task evidence head TASK --repository R --sha <full commit>` and one `ase task evidence record` per check. A new commit makes earlier records stale: run and record again.
5. **Judge.** Open a new chat there for each of `--role ac` and `--role review`; the chat that wrote the code never judges it. When a separate reviewer can read the code from here (for example the pull request), it may give the verdict instead. Record each report as it came under its own evidence id: its first line is `VERDICT: PASS`, `FAIL` or `BLOCKED` with nothing after it, then the commit id. Another verdict anywhere in the text, another commit first, or a criterion marked `FAIL` or `BLOCKED` under `VERDICT: PASS` is not accepted. A verdict belongs to the requirements it judged: after a revision both are given again, also at the same commit.
6. **Finish.** Fix findings by a new `--role implement` brief: it contains the `FAIL` and `BLOCKED` results recorded at the current commit, so record them first. Then repeat 4 and 5. `ase task gate TASK` answers `RECORDED` when everything is recorded as PASS at the current commit, or accepted by the owner as BLOCKED, which its note names (this needs the hook that records the owner's messages); then `ase task finish TASK --base BRANCH --body-file FILE` checks and writes the pull request text, and `ase session finish` with `finish_reason` `completed` completes the task. `RECORDED` is never `APPROVED`: nothing was verified on this machine, so say that in the report. A `HIGH` risk task also needs `ase task approve-high-risk` for the recorded commit. `ase task run`, `verify` and `publish` do not apply.

After the approval, a changed file in the scope and changed code (in a language the comment check reads) anywhere in this workspace keep the gate BLOCKED, and so does a recorded commit that exists in this workspace's Git repository, in a declared clone or in a clone in the scope: such work needs evidence that runs here. When the changed files have nothing to do with the task, show the owner what the gate says about them and record the answer to it with `ase task evidence dispose TASK --id . --user-message-ref prompt:<id> --reason ...`; another change asks again. A file that a program keeps rewriting belongs in `.gitignore`, and out of the index (`git rm --cached`) if Git tracks it. In a workspace without Git, and in clones that Git ignores here, changed files are not looked for; the gate's note says so and names the declared clones, those in the scope and every file that could not be read.

Push, pull request and messages there need the owner's permission exactly as they do here.

## Passing text through a window

- Hand over the whole brief, unshortened, then read the start and the end back from the screen before you send it. `ascii: false` in the output means that some windows drop characters of the text: paste it, or write the request in plain Latin letters.
- After a lost connection look first whether the message arrived and whether the assistant there is still working. Never send a brief again while the first may be running.
- Read the report as text where the window allows copying. From a screenshot, zoom in and read commit ids, counts and the `VERDICT:` line twice; a value you could not read is asked for again, never filled in.
- Keep credentials, personal data and data of the other system out of briefs, logs and notes here.
