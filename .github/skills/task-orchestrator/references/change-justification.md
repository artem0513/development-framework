# Change justification

## Principle

The rules for the solution itself are in the [orchestrator skill](../SKILL.md#solution-rules); this page
says how to record it.

Discover how the codebase handles the concern before designing. Classify it (a tunable value or
limit, a permission, a validation rule, a message, a data filter, a mapping) and read two or three
places where the codebase already handles the same class. Follow that pattern: where such values
live (an options class, app configuration, constants), how they reach other tiers (a settings
endpoint or service), which tier enforces the rule (server, client or both) and where defaults are
set (a shared component, an options default).
- Cross-tier: when the ticket concerns a rule a user can bypass by calling the server directly (a
  limit, a permission, a validation), check how the server enforces the same condition today. A
  client-only change is incomplete unless the server already enforces the rule or the ticket
  explicitly limits the scope to the client. Where the server has no such check yet, the plan names
  the new server check, so the owner approves that new refusal with the plan.
- Single source: a value used in several places is defined once, at the source the pattern
  dictates, with one unit end to end; never repeated per consumer. A plain internal status or kind
  its siblings compare inline, with no constant or helper for it, is not such a value; where the
  other values of its set are constants, add the missing one beside them and use it. A condition
  over enum members that several places repeat is derived from the definition the project keeps for
  that set; where it keeps none, adding one is the owner's decision and the condition stays inline.
- "Fully solves" includes the tiers and configuration the pattern requires: small does not mean
  client-only or hardcoded. When the pattern for the class is an inline condition at the producer,
  the change is that inline condition, with the plain internal status or kind literal its sibling
  checks already compare inline (no constant or helper exists for it; never a conversion or an
  external-system code or number).
- A condition derived from an existing mapping or other single source of truth fits the codebase;
  it is not over-engineering. Changing the observable contract (null versus throw, the errors it
  throws, its side effects) of an existing method that callers outside the ticket's flow rely on is
  an owner decision unless the ticket asks for that method's contract to change (a ticket asking
  for one flow's behaviour does not): name the affected callers, give the options with their
  trade-offs, the fix at the source among them, and hold the dependent code until the owner
  chooses (the hunk touches `signatures`).
- Discovery is read-only and short: a few searches and the two or three references. It adopts
  what exists and never by itself justifies a new abstraction.

The runtime holds the result to this: an intent contract with its traced path before code, a change
ledger with the callers of every changed function during implementation, and validators that do not
see the implementer's reasoning. A claim about code is a hypothesis until these records show it:
each cites `path:line` lines that exist, each "every caller" or "no other use" is the complete list
a search returns, and what was not checked is listed as unverified. New CLI tasks turn it
on (`change_justification: {"version": 1}`); the quick lane takes `--intent FILE`.

## 1. Intent contract (planning, before code)

```json
"intent": {
  "problem": "Who is harmed, what happens, through which entry point (one line).",
  "pattern": "upload limit -> options class + settings endpoint, server check: src/a.cs:12, src/b.cs:40, src/c.ts:8",
  "requirements": [{"id": "R1", "text": "A behaviour change the ticket asks for."}],
  "unchanged": ["access", "visibility", "order", "messages", "signatures", "shared_files"],
  "trace": {
    "path": ["src/api/orders.py:41 the endpoint passes the order id", "src/orders/service.py:88 cancel lets only open orders through"],
    "entry_points": {"query": ["cancel_order"], "places": [
      {"at": "src/api/orders.py:41", "effect": "requested", "why": "The endpoint the ticket names."},
      {"at": "src/orders/service.py:86", "effect": "requested", "why": "The definition."},
      {"at": "src/jobs/expiry.py:20", "effect": "unchanged", "why": "Expiry passes only open orders, which still cancel."}]},
    "consumers": {"query": ["OrderCancelled"], "places": [
      {"at": "src/billing/refunds.py:12", "effect": "requested", "why": "Refunds the newly cancellable held orders."}]},
    "unverified": ["Clients of the public endpoint outside this repository."]
  }
}
```

- `trace` is the analysis walked before code; `task propose` refuses a plan without it. `path` lists
  the steps from the entry point to the consumer, each `path:line` and what happens to the data
  there. `entry_points` and `consumers` each give the searches you ran (`query`: literal text, or
  `re:` and a regular expression) and every place they find in the base version, each with its
  `effect`: `requested` (the ticket's flow), `unchanged` (behaviour here stays the same: why),
  `changed` (behaviour changes here outside the ticket's flow: put it to the owner in the plan) or
  `unrelated` (the match is not a use of the traced code). `unverified` names what no search here
  reaches (calls through an interface, a registration, reflection or configuration; other
  repositories; stored data), or is empty. Search for the bare name (`cancel_order`, not
  `cancel_order(`): it also finds imports and references without a call. A value that travels whole
  (an order returned, stored or serialized) is consumed by every place that hands it on, not only by
  those that read the changed field. `ase task find TASK --query ...` prints the places as
  the gate finds them, with paths as citations use them (from the workspace root; a path with a
  space, or a file without an extension, is cited in backticks: `` `docs/Release Notes.md:4` ``);
  `--before` searches the base: the recorded baseline, else the contract's base ref, else the tree.
  A regular expression must not repeat a repeated group and reads the first 4000 characters of a
  line (literal text reads all of it); a trace search finding over 300 places is narrowed, it is
  not listed. `task propose` checks the trace against the
  base, and the gate again on the final diff: a found place left out, a cited line that does not
  exist, a search that finds nothing, or (at the gate) no cited file the diff changes blocks it.
  Only `consumers` may find nothing, when the list's own `unverified` says why nothing uses the
  result yet.
  A contract from before this requirement is reported as unverified.

- `pattern` records the discovery in one line: `<class> -> <the nearest existing code that handles
  it>`, with two or three references (`path:line`, also in another clone of the workspace), or `none found: ` and where you looked.
  `task propose` and `task quick` refuse a plan without it or with a cited line that does not
  exist, and return it in `tell_owner_in_plan` as "Nearest existing code"; show it with the plan.
  The validators do not see it; they find the pattern themselves.

- `requirements` hold only the behaviour changes the ticket asks for. A requirement that itself
  changes an unchanged category names it in `changes` (`"changes": ["messages"]` for "show this
  text instead"); the confirmed contract is then that category's approval for its own hunks.
  With `shared_files` or `signatures` it also records `in_place`, citing `path:line`: the smallest
  change at the place the ticket names and what it leaves unmet (having to copy what the shared code
  does counts), or, when the shared code itself gives a wrong result, that fault; it is fixed there
  also when only this place runs into it today. When the requirement is itself this change of a signature or of shared
  code, because the ticket demands that result and does not only suggest where to write it, say so and cite that code.
  `task propose` refuses the plan without it and returns it in
  `tell_owner_in_plan`, because the plan the owner reads names the shared change and this reason. The
  same list holds open questions, places the trace marks `changed` and what was not checked; pass all of
  it on. `already_recorded` in that answer holds decisions recorded earlier about the same files and
  answers given in earlier tasks on them; do not ask those again. If
  a change at that place that touches neither shared files nor signatures meets the requirement, plan it and drop the
  category. A contract from
  before this requirement is reported as unverified.
- `unchanged` keeps the six default categories (access, roles and authorization; visibility; order
  of existing checks; user-visible messages and status codes; public signatures and contracts: what
  existing code or an endpoint takes, returns (a new field included) and throws, its side effects,
  and any new exception type; shared or global files); add more as text. The reviewers judge the
  diff by this list, so name every category the requirement itself changes, and every place it
  reaches, in the plan the owner approves: a category or a `changed` place found later needs a
  second yes; other places are added with `ase task revise` and the approval stays.

## 2. Change ledger (implementation)

After your own edits and before `ase task run` starts paid sessions, reread the whole diff, reuse what
`existing_code` names and delete what nothing needs; when the run makes the edits, do it right after, then run `ase task run TASK` again: it verifies the cleaned source before the first lead critique.
`ase task hunks TASK` lists each hunk with its stable id (`path#hash`, `.2` for a repeated edit),
the categories it touches and, in `existing_code`, the places anywhere in the repository that repeat
its new lines, literals or calls (`hits`; `similar_names` are only a hint). Added lines that belong to
no new function, type or condition are listed as `lines` when three or more of them repeat one place.
Style files and project files (`.csproj`, `.props`, `.targets`) are not searched. Record
`ase task ledger TASK --file ledger.json`, keeping the file outside the repository or in an ignored
folder (it is not part of the diff):

```json
{"version": 1, "entries": [
  {"hunk": "src/a.py#1a2b3c4d5e6f", "reason": "implements:R1", "why": "One sentence for the ticket author."},
  {"hunk": "tests/test_a.py#...", "reason": "required_by:src/a.py#1a2b3c4d5e6f", "why": "..."}
]}
```

- A hunk that introduces a value (a named constant, or a setting, property or configuration key
  bound to a number; `task hunks` lists them as `new_values`) records where you looked for the
  value's existing source before adding it:
  `"search": {"checked": ["src/Options/UploadOptions.cs:12 options class", "..."], "found": "...", "decision": "..."}`.
  `checked` names the options or configuration classes, settings endpoints and services, and shared
  components or helpers you read (each `path:line`); `found` says what holds such values today;
  `decision` says why that source is reused or why there is none (a settings channel or options
  class that already carries values of this kind is a source; only without one is a named
  constant fine).
- The same record is required for a hunk that adds or extends a condition selecting members of an
  enum or a fixed set: `== X` / `!= X` chains, `in` or `Contains` over literal members, new switch
  arms, a new list of members (`task hunks` lists them as `member_conditions`). `checked` names
  where that set is already defined or mapped (an existing mapping, switch, list or helper);
  `decision` says whether the new condition is derived from that source or why it cannot be.
  Extending an existing inline chain in its existing style is fine when the search shows no source
  of that set, as is comparing a plain string status inline where its siblings do.
- New code follows the code it joins: for a new identifier, new defensive code (try/catch,
  cancellation check, retry, null or validity guard, fallback) or a new member, the record names two
  or three siblings in the same file, class or module that it follows, and for defensive code the
  callee path (each `path:line`); `found` says what they do; `decision` says the change follows
  them or why it departs (the callee path does not handle the condition and a requirement needs
  it; a condition the callee path already handles needs no handling of its own).
  The gate requires it for a hunk that adds a `catch` or `except` clause, an error-catching
  operator or a cancellation check (`defensive`), and for a new member of a shared helper file (an
  extension class, a helper, utility or common module, a base type) whose name uses a word of the
  task that the file and its path do not (`helper_names`): name it for what it does to its type,
  not for the feature.
- A change to an existing function: a hunk that changes or removes lines of a function or method the
  base version already has (`task hunks` lists them as `changed_units`), or where a throw or raise of
  an error, or a null-like return, appears in or disappears from an existing code file
  (`failure_lines`), lists in `callers` every place a search for that code finds in the current
  version, in the same form as the trace's lists:
  `"callers": {"query": ["cancel_order"], "places": [{"at": "src/jobs/expiry.py:20", "effect": "unchanged", "why": "..."}, ...], "unverified": "..."}`.
  The query names the changed function or text of its changed lines; `ase task find TASK --query
  ...` prints what the gate will find. A search that finds nothing in either version proves
  nothing; finding a function only in the base proves no use is left, and is accepted only when the
  change removes that function. One that finds only the changed code itself (its own lines and
  declaration) names no caller: `unverified` then says what calls it (a framework route or
  registration, reflection, another repository). A place where behaviour
  changes outside the ticket's flow (`changed`) is the owner's decision unless the ticket asks for
  that contract to change (§1): hold the dependent code and record the reply as the entry's
  `owner_approval`. A search that finds more than 300 places is broad impact: the owner decides it,
  and with their reply as the list's own `owner_approval` and an `unverified` note the places need
  not be listed one by one; the gate reports that approval with the place count and whether a
  captured prompt backs it, and the reviewer sees that the list claims it. Test files and new files are exempt. Configuration has no detected
  functions: who reads a changed key is the reviewer's check.
- Code in another language held in a string: two or more added lines of SQL, CSS declarations or
  HTML elements in a file of another language (`embedded_code`). The record names where the project
  keeps code in that language (procedures, migrations, query files, style sheets, view templates)
  and whether the change follows it; a fallback forced by missing access is the owner's decision.
- One new value set in each consumer of a shared component or helper (`duplicated_values`) is
  blocked: keep it once in the shared component, helper, mapping or list, or get `owner_approval`.
- The same exclusion, membership list or `||` chain over members of a type the project defines as
  an enum, added in two or more code files of one language (`duplicated_values`), is blocked:
  derive it from the mapping, list or helper the project already keeps for that set. Where the
  project keeps none, it stays inline in each place in its siblings' style and needs
  `owner_approval`: adding a shared definition is the owner's decision. A single equality or a
  switch arm selects one case and is not a repeat.
- `implements:Rk`, or `required_by:<hunk>` with a chain that ends in `implements` within two
  links, through hunks of the current diff. Restructuring that a requirement's change needs is
  `required_by` the hunk it serves. A statement moved into a helper the diff extracts is not a
  reorder; a statement moved across unchanged code is.
- Refactoring is done only when the owner asks for it, recorded as a requirement. Otherwise do not
  refactor: name the places worth refactoring as suggestions in the report. A `refactor:` reason
  is refused.
- Rejected: "cleanup", "consistency", "while here", "improve", and anything that exists only to
  support another unrequested change.
- A finding the ticket did not name (a new edge case that no neighbouring code in the same flow
  answers, a defect, a broader mechanism) is held, not
  implemented: a `finding:` reason is refused, the hunk is reverted and the finding goes into the
  ledger's `"held"` list as `{"finding", "evidence" (path:line), "question", "recommendation"}`.
  `ase task finish` puts it to the owner; record their reply as `owner_answer`, and a yes returns
  as a requirement. A defect the change introduces, an edge case the ticket names and tests of the
  ticket's behaviour (`required_by` the hunk they test) stay in scope. Carrying a value the ticket
  changes through the existing configuration or settings channel (options class, settings endpoint
  and service, shared default) is ordinary in-ticket work, not a finding. Where such a channel or
  options class already carries values of this kind, adding this value to it reuses that source,
  even before it carries this one: it is neither a new mechanism nor "no source". Enforcement the
  ticket did not name and the code did not have stays an owner question.
- A hunk touching an unchanged category its requirement does not name needs `owner_approval`:
  `prompt:<id>` or `{"ref": "...", "quote": "the owner's exact words"}` (reported as not verified).
  A binary or otherwise unreadable whole-file change always needs one.
- `coverage_gap` names a requirement no automated check covers (see ablation).

## 3. Independent checks

The gate reruns your searches and checks the records. Closed sessions that never see your reasoning
explain each hunk from the ticket alone, ask the ticket author's hardest questions, look for an existing
mechanism that could replace what is new, and check whether a list leaves something out. Each message
names what to do. How every check works, what it may miss and the configuration keys:
`.devframework/autonomous-se/runtime/docs/change-justification-validators.md` (in the framework's own
repository under `docs/`); read it only to tune a check.

- Answer the questions with `ase task author-answers TASK --file answers.json` after first trying to prove each one right
  (`grounds`: the hunk's own `Rk` or an owner approval; `evidence`: the `path:line` lines that settle it).
  It returns what still blocks; for answers alone do not run `ase task verify` again.
- Run `ase task ablate TASK`: a hunk the checks pass without is unnecessary; what no automated check covers is recorded as
  `coverage_gap`.

Findings of the blind reader, the ticket-author view and the complexity check end `ase task verify` before
the acceptance, test adequacy and code review sessions start (`change_justification.open_findings`);
unanswered author questions do not.
Fix each finding yourself, or raise it openly to the owner, then validate again. A human sees the
PR only after every validator passes. What the records list as unverified reaches the owner in
`ase task finish` before a push.
