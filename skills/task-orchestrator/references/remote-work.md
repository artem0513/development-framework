# Work in a repository on another machine

Where the repository is decides the mode.

| The repository is | Who writes and runs the code | Where the plan, approval and log are |
| --- | --- | --- |
| On this machine | You, by the normal workflow; no brief is needed | Here |
| On another machine you reach only through a window or chat (a virtual desktop, a remote session) with its own assistant (Copilot, Claude or another) | That assistant, from the brief you hand it | Here: you stay the lead |

## Who does what

| | |
| --- | --- |
| **You, the lead** | Agree the plan with the owner, hand over each brief, answer the assistant's questions, keep the records, go through every page or end-to-end scenario yourself with mouse and keyboard, and answer to the owner for the result |
| **The assistant there** | Explains the project, writes the code, the unit and the integration tests, runs them, commits, prepares the program for your look, and works in the console there whenever you need something from it |
| **A new chat there** | Judges the acceptance; another one reviews the code. The chat that wrote the code never does |

- **Trust its reports, let the program check them.** `ase task evidence report` reads each answer and its diff for what the hooks stop on this machine: an added comment, a missing, deleted or switched off test, a key. Send back what it finds; beyond that do not redo the work and do not ask for proof of each step. Ask when an answer is missing (also one that points to a text you never got), contradicts another answer or contradicts what you see on the screen. That holds for its judging chats too: a verdict is taken as given once it answers what the brief asked.
- **Ask it anything, at any time.** How the project works, where something is, why it did it so: a plain question in its chat, without a brief. It knows the code and you do not, so ask before you plan around a guess. The chat that investigated may write the code.
- **It is your console there.** You do not type in a terminal of that machine: ask the assistant for Git, a log, a database row or a command line tool of a service, also while you go through a page. Give the command or the goal and ask for the output as printed. Commands that only read need nobody's consent; one that changes data, a service or settings outside the task, or sends something out, needs the owner's permission as it would here.
- **It learns the rules only from you.** It does not know this workflow, so the brief carries all of them. Hand it over whole and add what only this project needs (commands, addresses, test data); do not shorten or replace the steps for judging.

## Set up once

Use a folder on this machine as the workspace of that project; it needs no Git and no copy of the code. Install the framework into it like into any project. Install nothing on the other machine, and change no settings there, unless the owner asks for it.

## The contract

A software task whose code is elsewhere has only recorded evidence, all naming that repository: the checks to run there, at least one of them a test, and two separate verdicts. Creating the task without them fails, and the gate checks it again. Neither its name nor the scope may be a clone on this machine: a clone here is declared and worked on here. A parent task accepts only `APPROVED` children, so give this work a task of its own, not a required child.

```json
{"id": "sort-orders", "schema_version": 2, "profile": "software", "request": "Sort the order list by date, newest first",
 "scope": {"resources": ["notes"], "effects": ["file_write"]},
 "acceptance": [{"id": "AC1", "expected": "The newest order is the first row", "evidence_ids": ["unit", "integration", "page", "ac", "review"]}],
 "evidence": [
  {"id": "unit", "kind": "test", "recorded": true, "repository": "orders-app", "parser": "dotnet"},
  {"id": "integration", "kind": "test", "recorded": true, "repository": "orders-app", "parser": "dotnet"},
  {"id": "page", "kind": "e2e", "recorded": true, "repository": "orders-app", "clauses": [
   {"id": "first", "scenario": "Open the order list", "expected": "The newest order is the first row"}]},
  {"id": "ac", "kind": "verdict", "role": "ac", "repository": "orders-app"},
  {"id": "review", "kind": "verdict", "role": "review", "repository": "orders-app"}],
 "stages": [{"id": "code", "acceptance_ids": ["AC1"], "depends_on": []}]}
```

- `request` is printed word for word in every brief, so it holds only what the product must do. The owner's words about how you work belong in `sources`.
- Leave `page` out when nobody sees the change, and `integration` when the project has no such tests and the owner does not ask for them; say so in the plan ([recorded evidence](recorded-evidence.md)).
- `parser` is the test runner there (`dotnet`, `node`, `pytest` or `unittest`; leave it out for Bun).
- The normal fields (`intent`, `change_justification`, `unknowns`) apply. `task create` asks for the `intent` when change justification is on: give its problem, requirements and unchanged parts first and add `pattern` and `trace` with `ase task revise` after step 1. The change ledger, the lead passes and the test-adequacy plan of a task on this machine do not apply here, although the contract and `lead-review status` still name them.
- With two or more repositories elsewhere, each has its own test and its own two verdicts, and a criterion lists the evidence of the repository where it is met: a brief holds only the criteria of its repository.

## The cycle

1. **Investigate.** Look at the page as it is now, when there is one, and save what it shows: the record of step 6 needs it. `ase task brief TASK --role investigate` prints a read-only question for the assistant there: path, callers, similar places, the smallest local change, the commands. Fill the intent, its `trace` and `in_place` from the answer; ask again about a place without `file:line`.
2. **Plan and approval.** Put the exact commands for the tests and the files to change into the proposal's `technical`, which the brief prints. Its `steps` hold only the assistant's work; mark each one with `ase task step` when it is done. Agree the plan with the owner here, as for any task. `--role implement` works only after the approval of every stage in it.
3. **Implement.** Hand over the text of `ase task brief TASK --role implement`. One chat writes at a time. Answer its questions from the contract or ask the owner; never let the assistant there decide scope, access or a public contract.
4. **Look, and check the report.** Open the page at once: a wrong page needs no further reading. Save the answer as a text file on this machine, outside the workspace, as it came: never retype or complete it. `ase task evidence report TASK --repository R --sha <full commit> --log FILE` checks it. `SEND_BACK` prints the text for the same chat; add what you saw on the page and what is missing of the plan (`named_in_the_plan_but_not_changed` is a hint: a file may be named only as an example), and send it as one message. A small correction needs no new brief. Repeat until it answers `ACCEPTED`. The program compares the diff with the total Git prints for the whole change, so a line lost in the window is noticed; a report that did not arrive whole changes nothing here. A long diff comes in several messages: save them one below the other in the same file. A diff the window cannot carry at all stays out with `--without-diff REASON`, and a problem that is right as it is stays with `--accept NUMBER=REASON`; the owner is told both.
5. **Second look.** When the change has new code, the answer names the next brief: `--role recheck`, for the same chat. Check what comes back with the same command and `--look`.
6. **Go through the scenarios.** When nothing about the code is open any more, have the assistant quote `git rev-parse HEAD` and `git status`, go through every `e2e` clause in the window at that commit and compare with the look before the change. Where you cannot reach the screen, the assistant does it and shows you the result; the record says who saw it. Its log holds what the page showed before and after, with the commit id. What you see wins over a report: record a wrong page as FAIL and hand over a new `--role implement` brief, which then names it. Then let the assistant stop the program it started and delete what it created outside the repository; what it is not allowed to stop or delete goes into your report to the owner.
7. **Record.** One `ase task evidence record` per check, with the saved answer as its log; `problem` in the output means that the gate will not take it. A test log holds only clean runs at that commit: copy the part above the diff unchanged into a file of its own. One such file may serve several checks; when the answer has none, ask for one. A commit that is not pushed counts too. A new commit makes earlier records stale: check its report, look and record again.
8. **Judge.** Open a new chat there for each of `--role ac` and `--role review`; both only read, so they may run at the same time. Pick another model for the review where the window offers one. When a separate reviewer can read the code from here (for example the pull request), it may give the verdict instead. Before you record a verdict, see that it has a line for every step of the brief, the acceptance also for every criterion; when something is missing or two verdicts contradict each other, ask that chat for a complete new answer and record that one alone. Record each under its own evidence id: it has the line `VERDICT: PASS`, `FAIL` or `BLOCKED` with nothing after it, then the commit id. Another verdict anywhere in the text, another commit first, or a criterion marked `FAIL` or `BLOCKED` under `VERDICT: PASS` is not accepted. A verdict belongs to the requirements it judged: after a revision both are given again, also at the same commit.
9. **Finish.** Fix findings by a new `--role implement` brief: it contains the `FAIL` and `BLOCKED` results recorded at the current commit, so record them first. Then repeat from 4. `ase task gate TASK` answers `RECORDED` when everything is recorded as PASS at the current commit, or accepted by the owner as BLOCKED, which its note names (this needs the hook that records the owner's messages); then `ase task finish TASK --base BRANCH --body-file FILE` checks and writes the pull request text, and `ase session finish` with `finish_reason` `completed` completes the task ([the command](finish-and-reports.md); `--expected-revision` is the revision of the last checkpoint and `--expected-context-revision` that of the project context, 0 without one; leave the session id out in the chat that created the task, unless that chat already closed a session of it: then give one of your own). A commit after that needs a task of its own. `RECORDED` is never `APPROVED`: nothing ran on this machine, so say in the report who checked what. A `HIGH` risk task also needs `ase task approve-high-risk` for the recorded commit. `ase task run`, `verify` and `publish` do not apply.

After the approval, a changed file in the scope and changed code (in a language the comment check reads) anywhere in this workspace keep the gate BLOCKED, and so does a recorded commit that exists in this workspace's Git repository, in a declared clone or in a clone in the scope: such work needs evidence that runs here. When the changed files have nothing to do with the task, show the owner what the gate says about them and record the answer to it with `ase task evidence dispose TASK --id . --user-message-ref prompt:<id> --reason ...`; another change asks again. A file that a program keeps rewriting belongs in `.gitignore`, and out of the index (`git rm --cached`) if Git tracks it. In a workspace without Git, and in clones that Git ignores here, changed files are not looked for; the gate's note says so and names the declared clones, those in the scope and every file that could not be read.

Push, pull request and messages there need the owner's permission exactly as they do here. No hook runs on that machine: a forbidden command there is only ruled out by the brief, and the hooks here (`done` with open items, the state at the start of a session) read what you recorded.

## Passing text through a window

- Hand over the whole brief, unshortened, then read the start and the end back from the screen before you send it. `ascii: false` in the output means that some windows drop characters of the text: paste it, or write the request in plain Latin letters.
- After a lost connection look first whether the message arrived and whether the assistant there is still working. Never send a brief again while the first may be running.
- Read the report as text where the window allows copying. From a screenshot, zoom in and read commit ids, counts and the `VERDICT:` line twice; a value you could not read is asked for again, never filled in.
- Keep credentials, personal data and data of the other system out of briefs, logs and notes here.
