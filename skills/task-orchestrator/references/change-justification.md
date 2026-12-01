# Change justification

## Principle

Solve the confirmed problem the way the codebase's own authors would: with existing mechanisms,
at the place where the code already handles this condition, with the smallest change that fully
solves it. Add something new (a type, layer, parameter, flag, branch or endpoint) only when nothing
existing is sufficient, and say why it is not. Every line in the diff must be one the ticket author
would understand and accept from the ticket alone.

You have judgment and are held accountable for the result. You may:
- ask the ticket author when something is unclear;
- propose a larger or smaller solution as an open decision for the owner, never silently in the diff.

Risks and failure modes are considerations limited to what the change itself introduces, not
triggers to build handling. A new edge case the ticket did not mention goes to the owner as a
question. A defect outside the ticket is reported, never fixed without the owner's explicit permission. Reuse an existing query or
component; expose it to another area through a thin endpoint in the controller of the area that
owns the required role, never by widening another area's endpoint; give a reused view a generic
display option (read-only, active only), not one tied to a business rule.

The runtime holds the result to this: an intent contract before code, a change ledger during
implementation, and validators that do not see the implementer's reasoning. New CLI tasks turn it
on (`change_justification: {"version": 1}`); the quick lane takes `--intent FILE`.

## 1. Intent contract (planning, before code)

```json
"intent": {
  "problem": "Who is harmed, what happens, through which entry point (one line).",
  "requirements": [{"id": "R1", "text": "A behaviour change the ticket asks for."}],
  "unchanged": ["access", "visibility", "order", "messages", "signatures", "shared_files"]
}
```

- `requirements` hold only the behaviour changes the ticket asks for. A requirement that itself
  changes an unchanged category names it in `changes` (`"changes": ["messages"]` for "show this
  text instead"); the confirmed contract is then that category's approval for its own hunks.
- `unchanged` keeps the six default categories (access, roles and authorization; visibility; order
  of existing checks; user-visible messages and status codes; public signatures and parameters,
  including new exception types; shared or global files); add more as text.

## 2. Change ledger (implementation)

`ase task hunks TASK` lists each hunk with its stable id (`path#hash`, `.2` for a repeated edit)
and the categories it touches. Record `ase task ledger TASK --file ledger.json`, keeping the file
outside the repository or in an ignored folder (it is not part of the diff):

```json
{"version": 1, "entries": [
  {"hunk": "src/a.py#1a2b3c4d5e6f", "reason": "implements:R1", "why": "One sentence for the ticket author."},
  {"hunk": "tests/test_a.py#...", "reason": "required_by:src/a.py#1a2b3c4d5e6f", "why": "..."},
]}
```

- `implements:Rk`, or `required_by:<hunk>` with a chain that ends in `implements` within two
  links, through hunks of the current diff. Restructuring that a requirement's change needs is
  `required_by` the hunk it serves. A statement moved into a helper the diff extracts is not a
  reorder; a statement moved across unchanged code is.
- Refactoring is done only when the owner asks for it, recorded as a requirement. Otherwise do not
  refactor: name the places worth refactoring as suggestions in the report. A `refactor:` reason
  is refused.
- Rejected: "cleanup", "consistency", "while here", "improve", and anything that exists only to
  support another unrequested change.
- A hunk touching an unchanged category its requirement does not name needs `owner_approval`:
  `prompt:<id>` or `{"ref": "...", "quote": "the owner's exact words"}` (reported as not verified).
  A binary or otherwise unreadable whole-file change always needs one.
- `coverage_gap` names a requirement no automated check covers (see ablation).

## 3. Validators (independent of the implementer's reasoning)

1. **Deterministic gate** (`ase` script, part of the whole-task gate): every hunk has a valid
   entry; hunks in unchanged categories carry an approval. Heuristics: authorization attributes
   and role checks, visibility conditions, moved statements, signature and parameter changes,
   new exception types, shared-file globs. Tuned per project in `.devframework/config.toml`
   under `[change_justification]`; never skipped. Keys (regular expressions unless noted):
   `access`, `access_predicates`, `conditions`, `visibility`, `signatures`, `definitions`,
   `error_types`, `messages`, `statuses`; `shared_files` and `ablation_links` (globs and folders);
   `similar_line_ratio` (0.5-1; 1 means only exact moves count as reordering); and the complexity
   counters `new_types`, `new_flags`, `new_conditions`, `new_endpoints`, `new_extension_points`.
2. **Blind reader** (session): explains each hunk from the ticket alone. `cannot justify`
   (unrequested restructuring included) is a finding; so is a mismatch with the ledger.
3. **Ablation** (`ase task ablate TASK`): reverts each ledger chain, and each chain member alone,
   in a disposable copy and reruns the acceptance checks. A hunk the checks pass without is
   unnecessary. What no
   automated check covers is recorded as `coverage_gap` and reported. Ablation is relative to the
   task's own tests.
4. **Ticket-author view** (session): asks the most uncomfortable questions about the diff. Answer
   each with `ase task author-answers TASK --file answers.json` (`grounds`: the hunk's own `Rk`
   or an owner approval). An ungrounded question blocks; the questions and answers go
   into the final report.
5. **Complexity and workarounds**: a script counts what is new (types, exceptions, parameters,
   flags, conditions, endpoints, extension points); a session cites an existing mechanism that
   could replace each, and flags workarounds (a consumer compensating for a source fault, a flag
   that compensates for the change's own side effect, a symptom patched instead of its cause). A
   finding the owner decides otherwise is recorded as `owner_approval` on that hunk's entry and
   reported, not blocking.

Fix each finding yourself, or raise it openly to the owner, then validate again. A human sees the
PR only after every validator passes.

## Examples of hunks this catches

- a visibility, role or authorization change the ticket did not ask for, or a flag that hides what it exposed;
- checks reordered to make room for another change;
- a refactoring the owner did not ask for, however small or behaviour-preserving;
- a typed exception, status mapping or error code for a text-only ticket, where an existing guard takes a message;
- a parameter threaded through several layers for a server-side concern;
- an edit to a controller base, root component, shared guard or job infrastructure in a feature task;
- a role added to another area's endpoint instead of a thin endpoint in the owning area's controller;
- a new mechanism for an unclear message, built before locating where the exact string is produced;
- handling of an edge case (partial results, new UI states) the ticket did not name and the change did not introduce.
