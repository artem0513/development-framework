# Proportionate solution design

Use before choosing how to implement a software or infrastructure change. Build the smallest
change that meets the ticket's acceptance criteria and fits the project's existing patterns, the
way a careful developer on this team would. Correct code with unrequested machinery is a failed
delivery: the team has to remove it. A workaround that avoids touching the right code is not
"small" either, nor is a client-only or hardcoded change where the codebase's pattern for that
concern uses configuration or server enforcement. Scale the steps below to the task: one line each for a trivial change. See the
[calibration examples](solution-calibration.md).

## 0. Understand the problem first; code comes after

The first deliverable is a short problem analysis, before any code:

- **What happens now**, reproduced or traced in the code: the actual flow and data, from every entry
  point to every consumer of the result, recorded as the intent `trace` ([change
  justification](change-justification.md)). A type, name or schema is a hint, not the path.
- **Where the system already meets the condition**: the existing point that detects or handles
  it (the place where using a token fails, the status transition, the query that selects items).
- **The smallest hook point** for the change.
- **The ticket class**: code change, investigation/clarification, or both.
- **For a defect**, its scope: every entry point with the same root cause and any earlier
  compensations for it.

For a bug, first check that the behaviour is really a defect. When it is a question of
expectations (rows that differ by version, data the reporter misread), the deliverable is a
finding for the owner and, when needed, a draft question for the reporter. Compare the original
example or attachment with the actual behavior before deciding. When ticket text and a later
clarification differ, identify the approving source, the scope of this delivery and who owns the
remaining obligation. Write no code until the analysis exists and matches the authorized scope.
When a host request includes `handoff.task_proposal.ancestor_proposals`, use each saved plan
for its named ancestor stage and apply its relevant decisions within the child task scope.

## 1. Understand the system before deciding

- **Business need.** Restate what the requester needs to happen, not only the wording.
- **Bug scenario.** Before editing, pin down the actor or caller, exact operation and trigger, the
  scope of the rule, what actually happens and what should happen. Check the original ticket,
  examples and approved clarifications. Two operations using the same integration can have
  different settings, permissions and events. If the expected result still depends on a product
  decision, present the smallest distinguishing example to the owner before implementing that
  behavior. A failing test, trace or concrete reproduction should cover the reported path.
  Record limitations when that evidence is unavailable.
- **Scoped system map** (C4, only the part the change touches): dependent apps/users;
  services/apps, how they exchange data and **who owns each contract**; components and the
  existing path for this kind of work; the files to change and their size. Use code, config,
  docs/ADRs, Git history and PR/issue discussion; mark what is unverified.
- **Discover the pattern for the concern's class.** Before designing, classify the concern (a
  tunable value or limit, a permission, a validation rule, a message, a data filter, a mapping)
  and read two or three places where the codebase already handles that class: where such values
  live (options class, configuration, constants), how they reach other tiers (settings endpoint or
  service), which tier enforces the rule and where defaults are set. Follow it: a value used in
  several places is defined once at that source, in one unit end to end; a rule a user can bypass
  by calling the server (limit, permission, validation) is enforced on the server too, unless the
  server already enforces it or the ticket limits the scope to the client; a new server check is
  named in the plan for the owner's approval. Where the pattern is an
  inline condition at the producer, follow that. Discovery is a few read-only searches; it never
  creates an abstraction by itself. Record it as the intent's `pattern` ([change
  justification](change-justification.md)). A limit the ticket did not state (a depth, count,
  size, truncation or time bound that changes what users get) is the owner's decision; never add
  one silently.
- **Reuse first.** Before adding any mechanism, search for the project's existing one
  (email/notification command, job, transaction pattern, validation, caching, auth check) and use
  it. Record what you searched and found. Adding a case at the project's existing extension point
  (an exception-to-response mapping, a registry, a switch over types) is reuse, not a shared-service
  change; a restriction on named shared components applies only to those components. When unsure,
  offer it to the owner as a plan option; never build a parallel copy. The norm is the project's own
  maintained code near the change: new code in an existing file follows its siblings' conventions,
  wraps an existing API in error handling only as its other callers do, and parses an external API
  the way the project already parses it. Extra defensive code needs a concrete trigger on the base
  branch; code whose only effect is in another, unmerged change does not belong here. Keep the base
  structure of a changed method: no pre-declared locals or re-indented unchanged code only to fit new
  control flow. Reuse covers views and endpoints, not only mechanisms:
  - *Views.* Before adding a screen, card, dialog or other view, search for an existing component
    that already renders the same model or data. If one exists, reuse it and add the smallest generic
    input, display or filter option it needs (for example read-only, active only, or which entity to
    load), not a per-caller special case. Do not hand-write a parallel view. Shared helpers
    extracted from it do not count as reuse when the view itself is copied.
  - *Endpoints.* Before adding an endpoint, search for an existing query that returns the same model,
    possibly for a narrower scope (the current user's organization, project or account), and reuse
    it. Where a sibling query already widens its scope with an optional parameter and an in-query
    check (for example "own organization, or any organization for an admin"), follow it. Keep
    authorization where the project keeps it: where it is a controller-level role, a caller from
    another area gets a thin endpoint in the controller of the area that owns the required role, dispatching the existing
    query; never add a role to, or otherwise widen the authorization of, another area's endpoint. A
    new query or a copied handler needs a stated reason in the plan. Reuse a query that answers the same
    question, not one that returns more for the new code to filter, unless siblings that ask the same
    question do that or the set is already loaded in this flow.
  - *Templates.* One wrapper with branches inside it, not the same wrapper copied into each branch.
- **Before and while coding.**
  - *Ask before working around.* If the simplest correct change touches code a rule or instruction
    seems to protect, stop and ask the owner with both options; never build a parallel mechanism to
    avoid the question.
  - *Shared files in a task set.* When several branches or PRs of one task set change the same file,
    detect it early (for example `git merge-tree` between the open branches), name one branch as the
    owner of that file's change and ask the owner for the merge order before both are finished.
  - *Readable classifications.* Write a classification as an explicit named set with one case per line;
    never introduce a constant to bound an impossible value. Keep exception and model types plain
    unless the project's own precedent puts logic there.
  - *No new code comments.* Never add a comment of any kind to code: no `//` or `/* */` lines, no
    XML doc (`///`), JSDoc or docstrings, no template comments, no commented-out code. Arrange/Act/Assert
    markers in tests, where the project's tests use them, are its test layout. Edit an existing comment
    only when the code it describes changes, or remove it when it becomes wrong. This overrides any earlier
    guidance that asks for explanatory comments or doc comments on new members.
  - *Existing tooling first.* When the project configures analyzers, linters or formatters, run them
    on the changed files and declare that run as an evidence check so its output reaches the
    reviewers. Never install or configure new tools.
- **Precedent.** Follow the team's established way unless evidence shows it no longer fits. An
  explicit example-search opt-out skips deliberate example search while preserving inspection of
  actual callers and dependencies. On a
  codebase new to you or the team, match the existing code style and change size over general best
  practice, and apply this guide strictly.
- **Code placement.** For nontrivial logic, inspect the existing owner of the rule and one nearby
  caller or maintained equivalent. Compare reusing the existing method, extending its owner and
  keeping the change local. Extend a class when the behavior belongs to its responsibility and its
  callers can share the same contract. Similar code alone is insufficient reason to create a shared
  helper or dependency. Follow applicable project conventions and nearby maintained code. Choose
  clear names and control flow the team can read without chasing unnecessary wrappers or branches.
  Refactor only when the owner asks; name places worth refactoring as suggestions in the report.
- **Types of a recognisable kind.** Before creating a new exception, DTO or model, enum,
  constants holder, extension or helper class, mapper, validator or interface, search where the
  project keeps existing types of that kind (same base type, suffix or role) and follow the
  majority folder and namespace. When several homes exist, follow the closest siblings: same
  layer and same role (for example exceptions the web layer maps to HTTP responses). The new
  type's first consumer does not decide its home; an example of the behavior is not an example
  of where that kind lives. A different placement needs a one-line reason in the technical plan.
- **Code in another language.** SQL, markup or styles the change adds go where the project keeps
  code in that language (procedures, migrations, query files, style sheets, view templates), found
  from siblings, not into a string of the host code unless its siblings write it so. Where that
  form needs access you lack (a database you cannot deploy to), the fallback is the owner's
  decision with the constraint recorded; a recorded fallback is not the project's pattern.
- **Current dependencies.** A system, service or library the change connects to for the first time
  is the one the codebase uses now: follow the newest sibling services and the owner's records of
  what is current; that an older application used it is no evidence. Record that evidence; an
  unknown or retired dependency is the owner's decision.
- **Review evidence.** In the technical plan name the existing path, the chosen class or method,
  the relevant precedent and why the change belongs there. If the search finds no suitable
  precedent, record where you looked. Include the few unchanged source files decisive to the review
  as read-only discovery dependencies. Examples include the existing owner of the behavior, an
  affected caller, or the applicable project rule. Keep the mutation scope limited to the task.
  Include the relevant test locations in the edit scope when the task needs new regression proof.
  For a shared contract, name the callers and the behavior they rely on.
- **Root cause.** For wrong or missing data, trace caller -> boundary -> callee to the first place
  the value becomes wrong. Read the callee's implementation and its sibling paths over the same
  data; an existing handling of the same condition there (fallback to the primary store,
  consistency check) is the first candidate fix. Record what you searched in the callee.

## 2. Failure modes are considerations, not triggers

Consider only failure modes the change itself introduces. A risk becomes code and a test (category
(a)) only when the ticket or an acceptance criterion asks for it, or a concrete counterexample shows
that this change breaks an existing invariant or contract, loses data or duplicates an external
effect. Everything else stays out of code: note it under "Not handled", or ask the owner when the
ticket's outcome depends on it. "More robust" is not a requirement, and a risk found later follows
the same rule. Handling for anything else is an unjustified hunk ([change justification](change-justification.md)).

**Hold edits that depend on an unresolved decision.** For a failure this change introduces, follow
the proposed failure path through the caller response and any committed write or external effect. A failure after a write can be a
new regression even when the same pattern is used elsewhere. If the known contract settles the
failure behavior, use it. If the acceptable result after failure needs an owner decision, show
what is saved, what is missing and what a replay can do, then present conditional options.
Keep independently approved edits moving. An open owner question about the behavior is never
approval of a patch that already chooses it.

## 3. Hook into existing flows; mechanisms need a reason

Prefer the place where the system already encounters the condition. Add no new scheduled job,
trigger, pipeline, polling, or global/root UI component (app shell, root component, global
layout) unless the ticket explicitly requires it.
For proposed background work, separate the schedule from delivery guarantees. Check the actual
platform contract and deployment configuration for relevant replica count, retries and overlap.
If those facts are unavailable, state them as conditions on the recommendation. A time trigger
alone establishes no guarantee that a job will complete exactly once.
For changed handler registration, invocation or result handling, run a check through the actual
dispatcher and observe the durable state or consumer result. Check the arguments passed to the
handler and what consumes its output. A local fixture may replace external infrastructure while
keeping the application dispatch path intact.

Locks (local or distributed), new or conditional transactions, atomic claims, retries, timeouts or
waits, queues, caches, polling, version/incident IDs, new columns/tables/migrations, and optional or nullable DI
dependencies are added only when:

- a category (a) risk needs them,
- a documented contract prescribes them for that flow (for example a published transient-error
  retry policy for idempotent calls; use the shared implementation), or
- the project already uses that exact mechanism for that exact flow.

This applies to recommended options and interim "quick fixes" as well as code.

Otherwise leave the risk documented and unhandled, or ask the owner. Do not wrap new code in
defensive re-checks of state the existing code already guarantees.

## 4. Fix at the source, for every consumer

For a persisted key or wire-format correction, verify existing records and old callers as well
as new writes. For affected response fields, cover omission, null, false and zero where the
contract gives them distinct meanings.
When reusing shared logic that requires new fields or values, exercise older valid inputs at the
changed entry point, including supported records with missing fields or retired values.

- Before changing a service boundary format, check the current producer and consumer contract.
  Compare maintained neighbors using that contract when example search is allowed. Preserve
  established wire values, units, casing and absence semantics. If there is a material
  conflict, cite the evidence and ask the contract owner. Include the decisive contract or
  unchanged caller in review.
- When removing an integration, search for the service and provider names, registration symbols,
  configuration and environment keys, and endpoint aliases. Check code, settings for each
  environment, deployment files and docs. Remove obsolete references owned by the removal and
  explain any live shared references that remain. Give review the searched locations and results.
  Record key names and paths while keeping secret values out of evidence.

- Fix the component that produces the wrong value. Compare the real output at the boundary to the
  agreed contract and check callers, existing compensations and downstream effects. A compatible
  repair in approved scope can proceed at the source, including in shared code once the owner
  approved that shared-file edit. Declare a shared
  change and its affected consumers. When the correction has broad downstream impact, consumers
  may rely on the bad output, or you cannot establish a safe boundary, show the owner what can
  change and ask them to decide how to proceed before editing the affected flow.
- Code in another repository (another team's service) is changed through its own managed task or
  child task, with its own baseline, gate, review and publication authorization. Prepare that
  change; the other team's code review is not an owner approval and does not hold your work.
  Their ownership alone does not justify a consumer-side workaround.
- A consumer-side workaround (mapper, fallback, re-computation, retry, wait, cache) needs a
  documented requirement or contract, or the owner's explicit approval when the source cannot
  be changed. Put temporary workarounds at the integration boundary and record the upstream
  reference and removal condition. Data the source accepted but does not yet return (replica
  lag, stale read) is a source fault unless the source's documented contract allows that lag.
- When valid and invalid responses overlap, try the same observed input under both
  interpretations. Show the different outcomes if the data cannot distinguish them. A
  plausible number is insufficient evidence for a workaround
  affecting a charge, permission, or persisted record. If the contract gives no reliable
  signal or authorized fallback, present the ambiguous example and choices, then wait for
  the owner's decision before implementing a rule that changes outcomes.
- Fix or remove existing compensations only when the approved repair needs that change. Record
  the remaining consumer impact for the owner.
- When the same fault of the ticket's defect exists at several entry points, fix every one in this change. Use a shared
  handler/mapping when one already exists for that purpose; otherwise apply the same small fix at
  each entry point and offer the shared version as a separate ticket. These hunks belong to the
  defect, not to "unrelated changes".

## 5. Choose a proportionate form

State the chosen form, why not simpler and why not more complex.

| Situation | Proportionate form | Wrong in either direction |
|---|---|---|
| A few lines in a large file | Edit those lines; name a worthwhile tidy-up as a suggestion | Restructuring the file "while here" |
| Substantial new logic for a large file | New classes/files (folder, or a project in the solution when large), called from the existing code | Growing the large file further |
| The task changes most of a component's logic | Restructure that part, tests first, risk stated | Patching around it |
| The ticket says how to do it ("do not refactor") | Follow it; note any risk | Overriding the instruction |
| Data available through one simple join/navigation | Read it there | A duplicate column |
| Data required by the ticket and not stored anywhere | A new column, approved by the owner (see 6) | Heuristics, log parsing, heavy procedures |
| A new entity with its own lifecycle | A new table (infrastructure, see 6) | Overloading unrelated tables |
| A monolith needs a capability | A module/project in the solution, reusing existing services | A new service, function or queue |
| Several services need a capability none provides | A dedicated component/service (infrastructure, see 6) | Copying it into each service |
| A policy value changes | Change the value and its test | Config systems, date switches, flags |

## 6. Who decides

- **You decide** (justify in the proposal): code in any number of services in this workspace, new
  files/folders/projects inside a solution, additions that follow a pattern the service already uses,
  root-cause fixes in shared code once the owner approved that shared-file edit, `kind: "schema"` changes - an index or constraint migration a
  requirement needs. Identify affected consumers of shared code and preserve behavior their
  contracts require. Routine decisions remain within the approved change.
- **In the implementation plan for the owner** (task-orchestrator, Plan and approval): HIGH -
  every item in the list below, including a new table or column and replacing a technology;
  MEDIUM - a new direct third-party dependency or direct dependency on a shared library in the
  affected service, a change to an existing project's shape (its SDK or target framework, a framework
  reference, a reference across layers, internals exposed to a non-test assembly), a material
  architecture change (for example the first Unit of Work), or a
  material change to shared behavior or a cross-service contract. An externally consumed message
  type on an existing queue is a contract decision. LOW is risky or
  complex refactoring required by the task. A pattern used only in a sibling service can be a
  precedent and still be a material change in the target. Give the reason, the simplest existing
  alternative, the concrete gap it leaves, the affected consumers and your recommendation.
  A general go-ahead covers routine choices. For HIGH or MEDIUM changes, present the rationale
  before editing. The owner's reply to a plan they saw can cover the named change. Prior
  authorization must name the change or a bounded delegated choice in the owner's own words.
  Recording a self-authored plan under general pre-approval does not supply that authority.
- **Incidental shared-code changes** - hardening, claim logic or other edits to job runners,
  schedulers, publishers, DB context, DI setup or middleware that the root cause does not need -
  stay out of a feature ticket. Paths listed in `.devframework/protected-paths.txt` additionally
  block the gate until `ase authorize-protected` records the owner's permission; ask for it in the
  approval format below and build no workaround meanwhile.
- **The owner approves before you build** any added or removed infrastructure (`kind:
  "infrastructure"`):
  - a service or application;
  - a column, and replacing a technology (message broker, database engine);
  - a database or a table;
  - an Azure Function or other serverless unit;
  - any timer, scheduler or background job, including an in-process hosted service;
  - a queue, topic or subscription;
  - an external platform or provider;
  - a new cloud resource.

  DB functions, procedures and triggers count as infrastructure unless the project already uses
  them for that kind of logic. Declare each with basis `ASSUMPTION` on a blocking unknown; only the
  owner's answer resolves it, never a retrievable fact (`DECISION` once answered). A source ref
  counts only when the owner's own text names that infrastructure and covers the intended action.
  The CLI checks the binding and reviewers check what the owner actually authorized.
  Under pre-approval the owner can authorize preparing infrastructure files in the pull request
  and explicitly allow a dev environment for application. Record the message as the
  `resolution`, marked pre-approved, with the environment and authorized action.
- **The approval request** (in the implementation plan it is the HIGH item, not a separate message) gives:
  - the business need and the evidence;
  - the options from simplest up (for example lazy expiry on access, an existing job, sending from
    each service), and why each is or is not enough;
  - the recommendation and its impact on other services, operations and cost;
  - one decision to make.

  Change a recommendation you gave only on a new fact, and name that fact.
- **Do not ask** about what code, docs or history answer, internal design choices, which team
  reviews code, or release timing for a change you can prepare now. When the ticket implies a date
  ("from next month"), state the date you read and proceed; put it in the release note instead of
  holding the change.

## 7. Developer ownership and human-led mode

- Give the developer a short walkthrough of the original behavior, why this location is the
  right hook, the observed result of the relevant check and any material remaining obligation.
  The PR description should let a teammate understand the decision and its verification.
- **Human-led mode** is on only when the task explicitly asks for it, or when AGENTS.md contains the
  exact line `DevelopmentFramework mode: human-led` (then for the whole project). Nothing else
  enables it. In this mode the developer writes the production code. DF:
  - gives the analysis, hook point, step plan and test proposals;
  - writes tests only on request;
  - independently reviews the developer's diff and polishes text.

  The task runs under the research/review profile, without an implementation gate.

## 8. One ticket, proportionate tests, plain PR

- One ticket per PR. A defect outside the ticket found on the way is reported in one line ("Found
  separate defect X (evidence); outside this ticket, left untouched. Open a separate task?"), with no
  fix, branch or PR, current or separate ([out-of-scope discovery](../SKILL.md#out-of-scope-discovery)).
- Tests cover the acceptance criteria and category (a) risks, written, not promised; prove the
  original failure through the real consumer path where practical.
- Where tests go follows what the project already has. When an existing test project covers the
  changed layer, add the tests there and publish them with the change. When the project has no
  tests, or none for the changed layer, still write and run the tests the task needs, but keep them
  local: never stage, commit, push or put them in a PR, and say so in one report line ("tests run
  locally, not added: the project has no tests for this layer"). Adding a test project or test
  infrastructure is the owner's decision; where the project has tests elsewhere, ask in one line
  whether to add them. Local tests remain the task's executed evidence and adequacy proof.
  No tests for invented races, and no test volume several times larger than the change.
- PR description: short and plain - what the ticket asked, what changed, what was deliberately not
  handled, how it was verified. No showcase of mechanisms.
- For a nonobvious public signature change, add one sentence on why the caller needs the new
  contract and check affected callers. Put the reason in the proposal summary so it reaches
  pre-publication review, and retain it in the PR description. Example reason given to reviewers
  would be that the caller needs the assigned identifier without a second read.

Independent review checks proportionality as a blocking criterion: unrequired mechanisms,
incidental shared-code edits, bundled unrelated changes, avoidable workarounds and unapproved
infrastructure are findings. A diff far larger than the minimal sketch triggers that scrutiny; the
finding names the specific unrequired hunks.
