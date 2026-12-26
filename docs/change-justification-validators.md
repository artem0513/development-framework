# How a change is checked against its justification

The records are described in `skills/task-orchestrator/references/change-justification.md`. This page is
for tuning the checks and for understanding a result.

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
   `signatures`, `definitions` (group 1 holds the name), `error_types`, `messages`, `statuses`, `registrations`,
   `global_handlers`, `new_values`, `member_conditions` (group 1 holds the members),
   `enum_definitions` (group 1 holds the enum type's name), `defensive`, `failure_contract`,
   `slash_comments`, `hash_comments`, `markup_comments`, `sql_comments`, `template_comments`, `test_markers`,
   `comment_directives`, `embedded_code`, `project_shapes` (an empty list turns a check off; for
   `test_markers` and `comment_directives` it removes the exemption);
   `shared_files`, `helper_files` and `ablation_links` (globs and folders);
   `similar_line_ratio` (0.5-1; 1 means only exact moves count as reordering); and the complexity
   counters `new_types`, `new_flags`, `new_conditions`, `new_endpoints`, `new_extension_points`.
2. **Blind reader** (session): explains each hunk from the ticket alone. `cannot justify`
   (unrequested restructuring included) is a finding; so is another requirement than the ledger
   names when the two allow different `changes` (a test of two requirements may name either). It also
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
5. **Complexity and workarounds**: a script counts what is new in production files (types, exceptions,
   functions, parameters, flags, conditions, endpoints, extension points) and searches the whole
   repository for places that repeat it or the other added lines; a session says of every found place
   why it does not fit (without that reason the place is a finding), names any other existing way that
   does the same or does it more simply, and flags workarounds (a consumer compensating for a source fault, a flag that compensates for the change's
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

   `ase task verify` with the same code, checks, plan and policy keeps the finished answers of these
   three and of the blind review, so the ticket-author questions already answered stay answered. Once
   the acceptance and code review sessions have ended for the same inputs, a pass whose own result
   still blocks is asked again, except for open questions: those need answers. Before that,
   `ase task check` makes the passes be asked again; a task with a lead review then needs one more
   lead critique before the verification.
6. **Evidence check** (the whole-task independent code review): gets the trace and the ledger as
   `_ase_context/change_evidence.json` after its own reading of the code. For each list it returns
   an `evidence_check` row: its own searches for what the list may miss (an interface or base
   method, a registration key, an event or message name, a configuration key), the places it saw
   the list leave out, and a verdict. The review cannot search the repository; the gate runs its
   searches there, and a place they find or the reviewer names that the list does not hold, or a
   list judged incomplete, blocks: the work returns. When the review judges a list complete, a place
   that only its searches find is reported under "Not verified" and does not block if the review's
   packet held that file whole (not only its diff or an excerpt), and for a trace list in any case. A place marked `unchanged` or `unrelated`
   whose behaviour does change is a P1 finding. The gate also blocks while the review judged other
   records than the current ones, so evidence edited after the review is reviewed again. A later
   review closes a finding about the trace or the ledger by citing
   `_ase_context/change_evidence.json`, and only after those records changed. In a task split into
   review parts, the whole-task review also follows up each finding it raised with those records in
   view, beside the part that reviews the file the finding names. Either review can close it; a
   part that still sees the defect reports it again, and the finding stays open.
