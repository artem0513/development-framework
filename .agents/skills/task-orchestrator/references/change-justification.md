# Change justification

## Principle

Solve the confirmed problem the way the codebase's own authors would: with existing mechanisms,
at the place where the code already handles this condition, with the smallest change that fully
solves it. Add something new (a type, layer, parameter, flag, branch or endpoint) only when nothing
existing is sufficient, and say why it is not. Every line in the diff must be one the ticket author
would understand and accept from the ticket alone.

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
  its siblings compare inline, with no constant or helper for it, is not such a value. A condition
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

You have judgment and are held accountable for the result. You may:
- ask the ticket author when something is unclear;
- propose a larger or smaller solution as an open decision for the owner, never silently in the diff.

Risks and failure modes are considerations limited to what the change itself introduces, not
triggers to build handling. A new edge case the ticket did not mention goes to the owner as a
question, unless neighbouring code in the same flow already answers it: follow that and report it. A defect outside the ticket is reported, never fixed without the owner's explicit permission. Reuse an existing query or
component; expose it to another area through a thin endpoint in the controller of the area that
owns the required role, never by widening another area's endpoint; give a reused view a generic
display option (read-only, active only), not one tied to a business rule.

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
    "entry_points": {"query": ["cancel_order("], "places": [
      {"at": "src/api/orders.py:41", "effect": "requested", "why": "The endpoint the ticket names."},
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
  repositories; stored data), or is empty. `ase task find TASK --query ...` prints the places as
  the gate finds them, with paths as citations use them (from the workspace root; a path with a
  space, or a file without an extension, is cited in backticks: `` `docs/Release Notes.md:4` ``);
  `--before` searches the base: the recorded baseline, else the contract's base ref, else the tree.
  A regular expression must not repeat a repeated group and reads the first 4000 characters of a
  line (literal text reads all of it); a trace search finding over 300 places is narrowed, it is
  not listed. `task propose` checks the trace against the
  base, and the gate again on the final diff: a found place left out, a cited line that does not
  exist, a search that finds nothing, or (at the gate) no cited file the diff changes blocks it.
  A contract from before this requirement is reported as unverified.

- `pattern` records the discovery in one line: `<class> -> <where the codebase handles it>`, with
  two or three references (`path:line`), or `none found` with where you looked. The validators do
  not see it; they find the pattern themselves.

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
  it on. `already_recorded` in that answer holds decisions recorded earlier about the same files. If
  a change at that place that touches neither shared files nor signatures meets the requirement, plan it and drop the
  category. A contract from
  before this requirement is reported as unverified.
- `unchanged` keeps the six default categories (access, roles and authorization; visibility; order
  of existing checks; user-visible messages and status codes; public signatures and parameters,
  including new exception types; shared or global files); add more as text.

## 2. Change ledger (implementation)

`ase task hunks TASK` lists each hunk with its stable id (`path#hash`, `.2` for a repeated edit),
the categories it touches and, in `existing_code`, the places anywhere in the repository that repeat
its new lines, literals or calls (`hits`; `similar_names` are only a hint). Record
`ase task ledger TASK --file ledger.json`, keeping the file outside the repository or in an ignored
folder (it is not part of the diff):

```json
{"version": 1, "entries": [
  {"hunk": "src/a.py#1a2b3c4d5e6f", "reason": "implements:R1", "why": "One sentence for the ticket author."},
  {"hunk": "tests/test_a.py#...", "reason": "required_by:src/a.py#1a2b3c4d5e6f", "why": "..."},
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
  `"callers": {"query": ["cancel_order("], "places": [{"at": "src/jobs/expiry.py:20", "effect": "unchanged", "why": "..."}], "unverified": "..."}`.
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

## 3. Validators (independent of the implementer's reasoning)

1. **Deterministic gate** (`ase` script, part of the whole-task gate): every hunk has a valid
   entry; hunks in unchanged categories carry an approval. Heuristics: authorization attributes
   and role checks, visibility conditions, moved statements, signature and parameter changes,
   new exception types, shared-file globs; a new file, registration, global handler or change to a
   project's shape (SDK, target framework, framework reference, internals exposed to a non-test
   assembly) without an implements chain is named as such; a new value, member condition, defensive
   clause, task-named shared helper member or block of another language in a string without a
   search record, and one new value or member condition repeated in several consumers, are blocked.
   A code comment the change adds, commented-out code included, is blocked by the gate's own
   no-new-comments check, for every software task and whatever the ledger says: comments are found
   by each language's syntax; generated code, tool directives such as build constraints and lint or
   type pragmas, a test's Arrange/Act/Assert markers and a comment that was kept, moved or edited in
   place are left out, and no `owner_approval` lifts it. So is a hunk that changes an existing function or a
   failure line without its `callers`, a callers list or trace that leaves out a place its own search
   finds, a `changed` place without `owner_approval`, and a citation (`path:line` in a trace, a
   search record, a held finding or an author answer) that names no existing line: the gate reruns
   each search on the version it describes. It cannot tell whether a search was the right one;
   the independent code review judges that (validator 6). Tuned per project
   in `.devframework/config.toml` under `[change_justification]`; never skipped. Keys (regular
   expressions unless noted): `access`, `access_predicates`, `conditions`, `visibility`,
   `signatures`, `definitions`, `error_types`, `messages`, `statuses`, `registrations`,
   `global_handlers`, `new_values`, `member_conditions` (group 1 holds the members),
   `enum_definitions` (group 1 holds the enum type's name), `defensive`, `failure_contract`,
   `slash_comments`, `hash_comments`, `markup_comments`, `sql_comments`, `template_comments`, `test_markers`,
   `comment_directives`, `embedded_code`, `project_shapes` (an empty list turns a check off; for
   `test_markers` and `comment_directives` it removes the exemption);
   `shared_files`, `helper_files` and `ablation_links` (globs and folders);
   `similar_line_ratio` (0.5-1; 1 means only exact moves count as reordering); and the complexity
   counters `new_types`, `new_flags`, `new_conditions`, `new_endpoints`, `new_extension_points`.
2. **Blind reader** (session): explains each hunk from the ticket alone. `cannot justify`
   (unrequested restructuring included) is a finding; so is a mismatch with the ledger. It also
   asks whether the codebase owner would expect the hunk's value or rule to live, or be enforced,
   elsewhere given the existing pattern for that class; a yes (`expected_elsewhere`) with a cited
   `path:line` in `elsewhere` is a finding, a yes without a citation or a cited no is not.
3. **Ablation** (`ase task ablate TASK`): reverts each ledger chain, and each chain member alone,
   in a disposable copy and reruns the acceptance checks. A hunk the checks pass without is
   unnecessary. What no
   automated check covers is recorded as `coverage_gap` and reported. Ablation is relative to the
   task's own tests.
4. **Ticket-author view** (session): asks the most uncomfortable questions about the diff,
   including "would the codebase owner expect this value or rule to live or be enforced elsewhere?"
   when it can cite the existing pattern as `path:line`. First try to prove each question right;
   then answer it with `ase task author-answers TASK --file answers.json` (`grounds`: the hunk's
   own `Rk` or an owner approval; `evidence`: the `path:line` lines that settle it). An answer
   without grounds or with no existing cited line blocks; the questions and answers go into the
   final report.
5. **Complexity and workarounds**: a script counts what is new (types, exceptions, functions,
   parameters, flags, conditions, endpoints, extension points) and searches the whole repository for
   places that repeat it; a session cites an existing mechanism that could replace each, says of every
   found place why it does not fit (without that reason "none found" is a finding), and flags
   workarounds (a consumer compensating for a source fault, a flag that compensates for the change's
   own side effect, a symptom patched instead of its cause). It also flags pattern gaps, each citing
   the existing pattern as `path:line`: a value hardcoded or repeated where the codebase has a
   configuration or settings pattern for its class, and a rule enforced on one tier where the
   pattern enforces it on the server too. A condition derived from
   an existing mapping or single source of truth is reuse, not a finding. A finding the owner
   decides otherwise is recorded as `owner_approval` on that hunk's entry and reported, not
   blocking.

   The blind reader, ticket-author view and complexity check never see the ledger, so what they
   list as unverified material is reported under "Not verified" before a push, not blocking; the
   fields each of them fills, as described above, still block.
6. **Evidence check** (the whole-task independent code review): gets the trace and the ledger as
   `_ase_context/change_evidence.json` after its own reading of the code. For each list it returns
   an `evidence_check` row: its own searches for what the list may miss (an interface or base
   method, a registration key, an event or message name, a configuration key), the places it saw
   the list leave out, and a verdict. The review cannot search the repository; the gate runs its
   searches there, and a place they find or the reviewer names that the list does not hold, or a
   list judged incomplete, blocks: the work returns. A place marked `unchanged` or `unrelated`
   whose behaviour does change is a P1 finding. The gate also blocks while the review judged other
   records than the current ones, so evidence edited after the review is reviewed again. A later
   review closes a finding about the trace or the ledger by citing
   `_ase_context/change_evidence.json`, and only after those records changed. In a task split into
   review parts, the whole-task review also follows up each finding it raised with those records in
   view, beside the part that reviews the file the finding names. Either review can close it; a
   part that still sees the defect reports it again, and the finding stays open.

Findings of the sessions 2, 4 and 5 end `ase task verify` before the acceptance, test adequacy and
code review sessions start (`change_justification.open_findings`); unanswered author questions do not.
Fix each finding yourself, or raise it openly to the owner, then validate again. A human sees the
PR only after every validator passes. What the records list as unverified reaches the owner in
`ase task finish` before a push.

## Examples of hunks this catches

- a visibility, role or authorization change the ticket did not ask for, or a flag that hides what it exposed;
- checks reordered to make room for another change;
- a refactoring the owner did not ask for, however small or behaviour-preserving;
- a typed exception, status mapping or error code for a text-only ticket, where an existing guard takes a message;
- a parameter threaded through several layers for a server-side concern;
- an edit to a controller base, root component, shared guard or job infrastructure in a feature task;
- a role added to another area's endpoint instead of a thin endpoint in the owning area's controller;
- a new mechanism for an unclear message, built before locating where the exact string is produced;
- a value repeated as a literal in each consumer where the codebase keeps values of its class in
  configuration exposed to other tiers, or a rule enforced on one tier where the codebase enforces
  such rules on the server;
- an inline exclusion of one member of a set added in several places where an existing mapping or
  list already defines that set;
- code that departs from the code it joins without a recorded reason: handling the callee path
  already provides, a shared helper's member named for one feature, or what callers see on failure
  changed without the owner's decision;
- handling of an edge case (partial results, new UI states) the ticket did not name and the change did not introduce.
